---
name: typescript-lint
description: Load before editing or reviewing .ts/.tsx/.mts/.cts/.js/.jsx/.mjs/.cjs files, and whenever a lint, type, or format error appears.
---

# TypeScript lint / format / typecheck ladder

House ladder — if the repo standardizes on other TypeScript tooling, follow the repo’s instead.

1. Format: `biome check --write <paths>`.
2. Typecheck: `tsc --noEmit -p <tsconfig dir>` (if the repo hook already typechecks, this is the on-demand equivalent).
3. Typed lint (on demand): `oxlint --type-aware --deny typescript/no-unsafe-assignment --deny typescript/no-unsafe-call --deny typescript/no-unsafe-member-access --deny typescript/no-unsafe-return --deny typescript/no-unsafe-argument --deny typescript/no-unsafe-type-assertion --deny typescript/no-floating-promises --deny typescript/no-misused-promises <paths>`
   Requires a repo `tsconfig.json` (auto-discovered; `--tsconfig` to override). Check this repo’s save/hook behaviour — do not assume either runs typed lint.
   Keep the deny list in sync with the repo’s lint-policy doc, if one exists (§Tier policy, Typed).

## Gotchas

- No automatic type gate unless you commit — and only if the repo hook typechecks: hooks commonly run `tsc` only with a root `tsconfig.json` and installed deps (`node_modules`/`.pnp.cjs`, or no `package.json`), otherwise they may silently skip. Check the hook’s conditions.
- Save behaviour varies (often format-only); do not assume lint or typecheck runs until you run this ladder.

## How to read diagnostics

- Errors block; warnings are advisory (cognitive complexity, `!` assertions). Fix errors; leave warnings unless they hide a defect.
- `biome` diagnostics name the rule; look up the rule before suppressing.
- `tsc` errors are authoritative for types — never silence with `any` or `@ts-ignore`.

## Non-negotiables

- No `any`, no `as unknown as` laundering, no `void` to silence floating promises (use `await` or `.catch`).
- No `@ts-ignore` / `@ts-expect-error` without a reason comment and only for third-party bugs.
- House rule: never disable a rule, edit a lint config, or lower a threshold to make a check pass.
- Never delete or skip tests to make a check pass.
- If a fix changes runtime behaviour, stop and explain instead of committing.
