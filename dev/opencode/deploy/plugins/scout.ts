import { existsSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { Model, type ModelInfo, Plugin, Provider, type ProviderInfo } from "@opencode/plugin";

const PROVIDER_ID = "scout";
const BASE_URL = "http://127.0.0.1:4000/v1";
const DISPLAY_PATH = join(homedir(), ".local", "state", "scout", "catalog.display.json");
const ENV_PATH = join(homedir(), ".config", "scout", "scout.env");
const POLL_INTERVAL_MS = 30_000;

interface ScoutEntry {
  readonly id: string;
  readonly badge: string;
  readonly contextWindow?: number;
  readonly maxTokens?: number;
}

interface ScoutState {
  readonly fingerprint: string;
  readonly info: ProviderInfo;
  readonly models: readonly ModelInfo[];
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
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
    entries.push({
      id,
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

  const model = Model.Info.default(providerID, Model.ID.make(entry.id));
  // OpenCode's picker is name-forward, so keep the full catalog id (incl.
  // upstream provider) here; stripped labels would make kilo/ and
  // openrouter/ variants of the same base model indistinguishable.
  model.name = `${entry.id}${badgeLabel}${ctxLabel}`;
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

function loadState(providerID: string): ScoutState {
  const apiKey = readLitellmKey();
  const raw = readCatalogRaw();
  let entries: ScoutEntry[] = [];
  if (raw.length > 0) {
    try {
      entries = parseScoutEntries(raw);
    } catch {
      entries = [];
    }
  }

  const info: ProviderInfo = {
    ...Provider.Info.empty(providerID),
    name: "Scout (free models)",
    activation: "enabled",
    package: "@opencode/ai/providers/openai-compatible",
    settings: {
      baseURL: BASE_URL,
      ...(apiKey === undefined ? {} : { apiKey }),
    },
  };

  return {
    fingerprint: `${apiKey ?? ""}\n${raw}`,
    info,
    models: entries.map((entry) => toModel(entry, providerID)),
  };
}

export default Plugin.define({
  id: "scout",
  async setup(ctx) {
    const providerID = Provider.ID.make(PROVIDER_ID);
    let state = loadState(providerID);

    // Initial catalog: registering during setup makes the models available
    // to the model picker immediately. The transform replays on every
    // reload, so it reads the captured `state` instead of re-reading files
    // inside the synchronous callback.
    await ctx.provider.transform((editor) => {
      editor.add({ info: state.info, models: state.models });
    });

    const refresh = async (): Promise<void> => {
      const next = loadState(providerID);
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
