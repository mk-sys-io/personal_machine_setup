// Typecheck-only ambient declarations for OpenCode V2 server plugins.
// Runtime module (@opencode/plugin) comes from the OpenCode server process;
// these declarations exist only so `tsc -p dev/opencode` passes without
// installing OpenCode's packages into the repo. This file is NOT deployed.
// Keep in sync with https://opencode.ai/docs/build/plugins/server and the
// Provider.Info / Model.Info schemas in the OpenAPI document
// (https://opencode.ai/docs/openapi.json).

declare module "@opencode/plugin" {
	export interface ModelCapabilities {
		tools: boolean;
		input: string[];
		output: string[];
		temperature?: boolean;
	}

	export interface ModelVariant {
		id: string;
		settings?: Record<string, unknown>;
		headers?: Record<string, string>;
		body?: Record<string, unknown>;
	}

	export interface ModelCostTier {
		input: number;
		output: number;
		cache: { read: number; write: number };
	}

	export interface ModelLimit {
		context: number;
		input?: number;
		output: number;
	}

	export interface ModelInfo {
		readonly id: string;
		// ID sent to the provider's API; Model.Info.default sets it to `id`.
		// Plugins may overwrite it to alias a friendlier catalog ID.
		modelID?: string;
		readonly providerID: string;
		name: string;
		enabled: boolean;
		capabilities: ModelCapabilities;
		variants?: ModelVariant[];
		cost: ModelCostTier[];
		limit: ModelLimit;
		// Remaining runtime fields (time, status, ...) are populated by
		// Model.Info.default at runtime; plugins may overwrite `variants`.
		[key: string]: unknown;
	}

	export interface ProviderInfo {
		readonly id: string;
		name: string;
		activation: "auto" | "enabled" | "disabled";
		package: string;
		settings?: Record<string, unknown>;
		[key: string]: unknown;
	}

	export const Model: {
		readonly ID: { make(id: string): string };
		readonly Info: { default(providerID: string, id: string): ModelInfo };
	};

	export const Provider: {
		readonly ID: { make(id: string): string };
		readonly Info: { empty(id: string): ProviderInfo };
	};

	export interface ProviderEditor {
		add(input: { info: ProviderInfo; models: readonly ModelInfo[] }): void;
	}

	export interface PluginContext {
		provider: {
			transform(callback: (editor: ProviderEditor) => void): Promise<unknown>;
			reload(): Promise<void>;
		};
	}

	export const Plugin: {
		define(input: {
			id: string;
			setup(
				ctx: PluginContext,
			): Promise<(() => void) | void> | (() => void) | void;
		}): unknown;
	};
}

declare module "node:fs" {
	export function existsSync(path: string): boolean;
	export function readFileSync(path: string, encoding: "utf8"): string;
}

declare module "node:os" {
	export function homedir(): string;
}
