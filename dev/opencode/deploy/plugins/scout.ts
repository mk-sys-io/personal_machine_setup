import { existsSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import {
  Model,
  type ModelInfo,
  type ModelVariant,
  Plugin,
  Provider,
  type ProviderInfo,
} from "@opencode/plugin";

const PROVIDER_ID = "scout";
const LOOPBACK_URL = "http://127.0.0.1:4000";
const LITELLM_PORT = 4000;
// Ark internet-namespace veth name (config.txt: NETNS_VETH_NS). OpenCode is
// the only netns grant, so it normally runs inside that namespace.
const NETNS_VETH = "veth-inet-ns";
const DISPLAY_PATH = join(homedir(), ".local", "state", "scout", "catalog.display.json");
const ENV_PATH = join(homedir(), ".config", "scout", "scout.env");
const POLL_INTERVAL_MS = 30_000;

interface ScoutReasoning {
  readonly efforts?: readonly string[];
  readonly toggle?: boolean;
  readonly mandatory?: boolean;
}

interface ScoutEntry {
  readonly id: string;
  readonly upstream: string;
  readonly rid: string;
  readonly badge: string;
  readonly contextWindow?: number;
  readonly maxTokens?: number;
  readonly reasoning?: ScoutReasoning;
  readonly inputModalities?: readonly string[];
  readonly tools?: boolean;
  readonly temperature?: boolean;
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

function parseStringList(value: unknown): string[] | undefined {
  if (!Array.isArray(value)) return undefined;
  const out = value.filter((item): item is string => typeof item === "string" && item.length > 0);
  return out.length > 0 ? out : undefined;
}

function parseReasoning(value: unknown): ScoutReasoning | undefined {
  if (!isRecord(value)) return undefined;
  const efforts = parseStringList(value.efforts);
  const toggle = value.toggle === true ? true : undefined;
  const mandatory = value.mandatory === true ? true : undefined;
  if (efforts === undefined && toggle === undefined && mandatory === undefined) return undefined;
  return {
    ...(efforts === undefined ? {} : { efforts }),
    ...(toggle === undefined ? {} : { toggle }),
    ...(mandatory === undefined ? {} : { mandatory }),
  };
}

function parseEntry(item: Record<string, unknown>): ScoutEntry | undefined {
  const id = item.id;
  if (typeof id !== "string") return undefined;
  const contextWindow = item.contextWindow;
  const maxTokens = item.maxTokens;
  const reasoning = parseReasoning(item.reasoning);
  const inputModalities = parseStringList(item.inputModalities);
  const { upstream, rid } = splitCatalogID(id);
  return {
    id,
    upstream,
    rid,
    badge: typeof item.badge === "string" ? item.badge : "",
    ...(typeof contextWindow === "number" && Number.isFinite(contextWindow) && contextWindow > 0
      ? { contextWindow }
      : {}),
    ...(typeof maxTokens === "number" && Number.isFinite(maxTokens) && maxTokens > 0
      ? { maxTokens }
      : {}),
    ...(reasoning === undefined ? {} : { reasoning }),
    ...(inputModalities === undefined ? {} : { inputModalities }),
    ...(typeof item.tools === "boolean" ? { tools: item.tools } : {}),
    ...(typeof item.temperature === "boolean" ? { temperature: item.temperature } : {}),
  };
}

function parseScoutEntries(raw: string): ScoutEntry[] {
  const parsed: unknown = JSON.parse(raw);
  if (!Array.isArray(parsed)) return [];

  const entries: ScoutEntry[] = [];
  for (const item of parsed) {
    if (!isRecord(item)) continue;
    const entry = parseEntry(item);
    if (entry !== undefined) entries.push(entry);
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

// Canonical effort ordering for the variant selector (upstream lists are
// variously ascending/descending; "none" is the off switch, shown first).
const EFFORT_ORDER: Readonly<Record<string, number>> = {
  none: 0,
  minimal: 1,
  low: 2,
  medium: 3,
  high: 4,
  xhigh: 5,
  max: 6,
};

// Reasoning variant names restate the catalog facts via the
// openai-compatible package's reasoningEffort setting, which the package
// sends as `reasoning_effort` (verified end-to-end through LiteLLM for
// both upstreams, including "none" on toggle-only models). Toggle models
// use Kilo's published names: instant (off) / thinking (on, high effort).
// Mandatory reasoning never offers an off variant.
function buildVariants(entry: ScoutEntry): ModelVariant[] {
  const reasoning = entry.reasoning;
  if (reasoning === undefined) return [];
  const efforts = reasoning.efforts;
  if (efforts !== undefined && efforts.length > 0) {
    const ordered = [...efforts]
      .filter((effort) => !(reasoning.mandatory === true && effort === "none"))
      .sort(
        (a, b) =>
          (EFFORT_ORDER[a] ?? Number.MAX_SAFE_INTEGER) -
            (EFFORT_ORDER[b] ?? Number.MAX_SAFE_INTEGER) || a.localeCompare(b),
      );
    return ordered.map((effort) => ({ id: effort, settings: { reasoningEffort: effort } }));
  }
  if (reasoning.toggle === true && reasoning.mandatory !== true) {
    return [
      { id: "instant", settings: { reasoningEffort: "none" } },
      { id: "thinking", settings: { reasoningEffort: "high" } },
    ];
  }
  return [];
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
  // Image is the only non-text input advertised: it is a standard chat
  // content part both gateways accept. Audio/video/file/pdf modalities
  // scout reports are not advertised — their acceptance through LiteLLM
  // is unverified, and OpenCode would try to send them.
  const inputModalities = ["text"];
  if (entry.inputModalities?.includes("image") === true) inputModalities.push("image");
  model.capabilities = {
    tools: entry.tools ?? true,
    input: inputModalities,
    output: ["text"],
    ...(entry.temperature === undefined ? {} : { temperature: entry.temperature }),
  };
  model.variants = buildVariants(entry);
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
