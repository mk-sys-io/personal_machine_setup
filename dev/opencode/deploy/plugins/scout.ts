import { existsSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { Model, type ModelInfo, Plugin, Provider, type ProviderInfo } from "@opencode/plugin";

const PROVIDER_ID = "scout";
const LOOPBACK_URL = "http://127.0.0.1:4000";
const LITELLM_PORT = 4000;
// Ark internet-namespace veth name (config.txt: NETNS_VETH_NS). OpenCode is
// the only netns grant, so it normally runs inside that namespace.
const NETNS_VETH = "veth-inet-ns";
const DISPLAY_PATH = join(homedir(), ".local", "state", "scout", "catalog.display.json");
const ENV_PATH = join(homedir(), ".config", "scout", "scout.env");
const POLL_INTERVAL_MS = 30_000;

interface ScoutEntry {
  readonly id: string;
  readonly upstream: string;
  readonly rid: string;
  readonly badge: string;
  readonly contextWindow?: number;
  readonly maxTokens?: number;
}

interface ScoutProvider {
  readonly info: ProviderInfo;
  readonly models: readonly ModelInfo[];
}

interface ScoutState {
  readonly fingerprint: string;
  readonly providers: readonly ScoutProvider[];
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

const UPSTREAM_DISPLAY_NAMES: Readonly<Record<string, string>> = {
  kilo: "Kilo",
  openrouter: "OpenRouter",
};

function upstreamDisplayName(upstream: string): string {
  const known = UPSTREAM_DISPLAY_NAMES[upstream];
  if (known !== undefined) return known;
  return upstream.charAt(0).toUpperCase() + upstream.slice(1);
}

function isUpstreamSlug(value: string): boolean {
  return /^[a-z0-9][a-z0-9_-]*$/i.test(value);
}

// Catalog ids are `<upstream>/<rid>` (scout.py registers `name/rid` in
// LiteLLM); the rid itself may contain slashes, so split at the first one.
// A missing or non-slug upstream segment yields "" (ungrouped fallback).
function splitCatalogID(id: string): { readonly upstream: string; readonly rid: string } {
  const slash = id.indexOf("/");
  if (slash <= 0 || slash === id.length - 1) return { upstream: "", rid: id };
  const upstream = id.slice(0, slash);
  return { upstream: isUpstreamSlug(upstream) ? upstream : "", rid: id.slice(slash + 1) };
}

function parseScoutEntries(raw: string): ScoutEntry[] {
  const parsed: unknown = JSON.parse(raw);
  if (!Array.isArray(parsed)) return [];

  const entries: ScoutEntry[] = [];
  for (const item of parsed) {
    if (!isRecord(item)) continue;
    const id = item.id;
    if (typeof id !== "string") continue;
    const badge = item.badge;
    const contextWindow = item.contextWindow;
    const maxTokens = item.maxTokens;
    const { upstream, rid } = splitCatalogID(id);
    entries.push({
      id,
      upstream,
      rid,
      badge: typeof badge === "string" ? badge : "",
      ...(typeof contextWindow === "number" && Number.isFinite(contextWindow) && contextWindow > 0
        ? { contextWindow }
        : {}),
      ...(typeof maxTokens === "number" && Number.isFinite(maxTokens) && maxTokens > 0
        ? { maxTokens }
        : {}),
    });
  }
  return entries;
}

function formatTokenCount(count: number): string {
  if (count >= 1_000_000) {
    const millions = count / 1_000_000;
    const remainder = count % 1_000_000;
    if (remainder < 100_000) {
      return `${Math.floor(millions)}M`;
    }
    const formatted = millions.toFixed(1);
    return `${formatted.endsWith(".0") ? formatted.slice(0, -2) : formatted}M`;
  }
  if (count >= 1_000) {
    const thousands = count / 1_000;
    return thousands % 1 === 0 ? `${thousands}K` : `${thousands.toFixed(1)}K`;
  }
  return count.toString();
}

function toModel(entry: ScoutEntry, providerID: string): ModelInfo {
  const badgeLabel = entry.badge.length > 0 ? ` [${entry.badge}]` : "";
  const contextWindow =
    typeof entry.contextWindow === "number" && entry.contextWindow > 0
      ? entry.contextWindow
      : 128_000;
  const maxTokens =
    typeof entry.maxTokens === "number" && entry.maxTokens > 0 ? entry.maxTokens : 32_768;
  const ctxLabel =
    typeof entry.contextWindow === "number" && entry.contextWindow > 0
      ? ` [${formatTokenCount(entry.contextWindow)}]`
      : "";

  // The picker groups models under their provider's name, so grouped
  // entries carry the upstream in the banner instead of the name: the
  // catalog ID and display name drop the prefix (kilo/ and openrouter/
  // variants of the same base model stay distinguishable by banner),
  // while modelID keeps the full catalog id LiteLLM registered.
  // Ungrouped entries (no upstream segment) keep the full id everywhere.
  // A leading "~" (upstream latest-alias marker) is stripped from the
  // display name only; catalog ID and modelID keep it verbatim.
  const grouped = entry.upstream.length > 0;
  const catalogID = grouped ? entry.rid : entry.id;
  const displayID =
    catalogID.startsWith("~") && catalogID.length > 1 ? catalogID.slice(1) : catalogID;
  const model = Model.Info.default(providerID, Model.ID.make(catalogID));
  if (grouped) model.modelID = entry.id;
  model.name = `${displayID}${badgeLabel}${ctxLabel}`;
  model.enabled = true;
  model.capabilities = { tools: true, input: ["text"], output: ["text"] };
  model.cost = [{ input: 0, output: 0, cache: { read: 0, write: 0 } }];
  model.limit = { context: contextWindow, output: maxTokens };
  return model;
}

function readCatalogRaw(): string {
  if (!existsSync(DISPLAY_PATH)) return "";
  try {
    return readFileSync(DISPLAY_PATH, "utf8");
  } catch {
    return "";
  }
}

function readLitellmKey(): string | undefined {
  let raw: string;
  try {
    raw = readFileSync(ENV_PATH, "utf8");
  } catch {
    return undefined;
  }
  for (const line of raw.split("\n")) {
    if (!line.startsWith("LITELLM_MASTER_KEY=")) continue;
    const value = line.slice("LITELLM_MASTER_KEY=".length).trim();
    return value.length > 0 ? value : undefined;
  }
  return undefined;
}

// OpenCode may run inside the Ark internet namespace (netmgr grant), where
// 127.0.0.1 is the namespace loopback and the host's LiteLLM is reachable
// only via the veth peer (config.txt: NETNS_HOST). Detect the zone from the
// default route: inside the namespace it always leaves via the veth, and its
// gateway is the host end of the pair. /proc/net/route is world-readable
// (unlike /proc/1/ns/net, which returns EACCES under ptrace protection).
function namespaceGateway(raw: string): string | undefined {
  for (const line of raw.split("\n").slice(1)) {
    const [iface, destination, gateway] = line.trim().split(/\s+/);
    if (iface !== NETNS_VETH || destination !== "00000000" || gateway === undefined) continue;
    if (!/^[0-9a-fA-F]{8}$/.test(gateway)) continue;
    const value = Number.parseInt(gateway, 16);
    const octets = [
      value & 0xff,
      (value >>> 8) & 0xff,
      (value >>> 16) & 0xff,
      (value >>> 24) & 0xff,
    ];
    return octets.join(".");
  }
  return undefined;
}

function readRouteRaw(): string {
  try {
    return readFileSync("/proc/net/route", "utf8");
  } catch {
    return "";
  }
}

// SCOUT_LITELLM_URL overrides; otherwise address LiteLLM by zone so the same
// plugin works host-side (loopback) and in-namespace (veth gateway). The
// override is an origin like scout.py's (no /v1 suffix), so normalize both.
function withV1(base: string): string {
  const trimmed = base.replace(/\/+$/, "");
  return trimmed.endsWith("/v1") ? trimmed : `${trimmed}/v1`;
}

function resolveBaseUrl(): string {
  const override = process.env.SCOUT_LITELLM_URL;
  if (override !== undefined && override.length > 0) return withV1(override);
  const gateway = namespaceGateway(readRouteRaw());
  const origin = gateway === undefined ? LOOPBACK_URL : `http://${gateway}:${LITELLM_PORT}`;
  return withV1(origin);
}

function loadState(): ScoutState {
  const apiKey = readLitellmKey();
  const baseURL = resolveBaseUrl();
  const raw = readCatalogRaw();
  let entries: ScoutEntry[] = [];
  if (raw.length > 0) {
    try {
      entries = parseScoutEntries(raw);
    } catch {
      entries = [];
    }
  }

  // One OpenCode provider per upstream segment, so the picker banners
  // models by upstream; entries without a usable segment share the
  // legacy `scout` provider. First-seen group order is preserved.
  const grouped = new Map<string, ScoutEntry[]>();
  for (const entry of entries) {
    const group = grouped.get(entry.upstream);
    if (group === undefined) grouped.set(entry.upstream, [entry]);
    else group.push(entry);
  }

  const providers: ScoutProvider[] = [];
  for (const [upstream, groupEntries] of grouped) {
    const groupedProvider = upstream.length > 0;
    const groupProviderID = groupedProvider ? `${PROVIDER_ID}-${upstream}` : PROVIDER_ID;
    const info: ProviderInfo = {
      ...Provider.Info.empty(groupProviderID),
      name: groupedProvider ? `Scout · ${upstreamDisplayName(upstream)}` : "Scout (free models)",
      activation: "enabled",
      package: "@opencode/ai/providers/openai-compatible",
      settings: {
        baseURL,
        ...(apiKey === undefined ? {} : { apiKey }),
      },
    };
    providers.push({
      info,
      models: groupEntries.map((entry) => toModel(entry, groupProviderID)),
    });
  }

  return {
    fingerprint: `${apiKey ?? ""}\n${raw}`,
    providers,
  };
}

export default Plugin.define({
  id: "scout",
  async setup(ctx) {
    let state = loadState();

    // Initial catalog: registering during setup makes the models available
    // to the model picker immediately. The transform replays on every
    // reload, so it reads the captured `state` instead of re-reading files
    // inside the synchronous callback.
    await ctx.provider.transform((editor) => {
      for (const provider of state.providers) editor.add(provider);
    });

    const refresh = async (): Promise<void> => {
      const next = loadState();
      if (next.fingerprint === state.fingerprint) return;
      state = next;
      await ctx.provider.reload();
    };

    // Scout owns the catalog; its systemd timer remains the only updater of
    // provider catalogs and LiteLLM. Poll the artifact scout already writes
    // and reload only when it (or the LiteLLM key) changes.
    const timer = setInterval(() => {
      refresh().catch((error: unknown) => {
        console.error("[scout] provider refresh failed:", error);
      });
    }, POLL_INTERVAL_MS);

    return () => clearInterval(timer);
  },
});
