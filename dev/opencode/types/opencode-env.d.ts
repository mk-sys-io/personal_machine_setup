// Typecheck-only ambient declarations for opencode custom tools.
// Runtime globals (Bun, import.meta) come from opencode's embedded Bun
// runtime — these declarations exist only so `tsc -p` passes.
// This file is NOT deployed (excluded in `make dev`).

declare module "path" {
	export function join(...parts: string[]): string;
	const _default: { join(...parts: string[]): string };
	export default _default;
}

declare module "node:path" {
	export function join(...parts: string[]): string;
	const _default: { join(...parts: string[]): string };
	export default _default;
}

declare const Bun: {
	$: (
		strings: TemplateStringsArray,
		...expr: unknown[]
	) => { text(): Promise<string> };
};

// Bun provides `process.env` at runtime — declared here so `tsc -p` passes.
declare const process: {
	env: Record<string, string | undefined>;
};

// Bun provides timers and console at runtime — declared here so `tsc -p`
// passes without DOM or Node type packages. The timer handle is opaque.
declare function setInterval(callback: () => void, ms: number): unknown;
declare function clearInterval(timer: unknown): void;
declare const console: { error(...args: unknown[]): void };

interface ImportMeta {
	dir: string;
}
