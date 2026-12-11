# SKILL.md format rules

Reference only. Read when creating or reviewing a skill, or before committing a change to one.

## Frontmatter

- Portable minimum: `name` and `description`. Other fields are ignored or hard-error elsewhere; leave them out.
- `name`: 1–64 chars, `a-z0-9-` only, no leading/trailing/consecutive hyphen, must equal the directory name. Never `anthropic` or `claude`.
- `description`: non-empty, ≤1024 chars, no XML tags, no first or second person.
- Optional: `metadata: {opencode/autoinvoke: false}` or `disable-model-invocation: true` hides a skill from the model's list while keeping it loadable by ID.

## Where skills live in this repo

- In this repo, source: `dev/harness/skills/<name>/SKILL.md`.
- In this repo, deploy: `make dev` copies to `~/.agents/skills/` (read by OpenCode; Pi/Codex support unverified — see below).
- OpenCode also scans `~/.config/opencode/skills`, `~/.claude/skills`, and project `.opencode/skills` / `.claude/skills` / `.agents/skills`.
- The directory name is the ID. OpenCode treats frontmatter `name` as a display label only.

### Repo-scoped skills

- Project sources are scanned from the current directory to the filesystem root, so repo-root skills load from subdirectories. Project `.opencode` is registered after global sources, so it wins on an ID collision.
- In this repo, repo-scoped skills are committed in the repo; `make dev` does not deploy them and `git add` is required. They travel with clones/worktrees and do not load in other repos.
- Keep supporting files beside `SKILL.md`; paths are relative to the skill directory. An external tracked doc is allowed only as a one-hop exception with a stable path; never chain through a reference file.
- Anti-patterns: absolute paths, `../../..` chains, duplicate IDs, assuming a project skill loads outside its repo. `.opencode` is OpenCode-only; `.agents` is the shared project path, but Pi/Codex support is unverified.

### Portability (global vs repo-scoped)

- User/global skill: cross-repo judgment only. Genericize or condition every local path, contract, and tool/skill name (“in this repo: …”, “if present”).
- Repo-scoped skill (project-level): may name its repo’s paths, contracts, and tools freely.
- Self-check grep for global skills: `install\.py|lib/README|docs/|tools/|dev/harness|make dev|/home/|/opt/` — every hit genericized, conditioned, or moved.

## What the model sees

- Every model step: ID, name, description. Never the body, never reference files.
- On trigger: the body, plus the skill directory and up to ten supporting file paths.
- Consequence: the description is the only thing that makes a skill fire; the body is the only thing that acts.

## Limits

- House: body ≤40 lines, whole skill ≤140 lines. These override the upstream numbers below.
- Anthropic: body <500 lines / <5k tokens (performance guidance, not a hard limit); references one level deep; a TOC for reference files longer than 100 lines (skill-creator says 300). The 100 is a tripwire for adding navigation, not a size limit — reference files have no stated ceiling.
- No validator exists in this repo and OpenCode V2 does not enforce these rules. You are the check.
- Treat the 40-line body cap as a smoke alarm, not a measured optimum: 40 dense lines can exceed 500 short ones. For precision, estimate body tokens (≈1,500) and record it; do not gate on it.

## Self-check before you finish

- Body ≤ 40 lines (`sed -n '/^# /,$p' SKILL.md | wc -l`); whole skill ≤ 140 (`cat SKILL.md references/*.md | wc -l`).
- Description names a trigger (and an exclusion only where an adjacent task would otherwise match), with no "I can help" / "you can use".
- No derived counts, dates or version numbers in the body.
- Every reference file is linked from the body and sits one level deep.
- Cite only paths tracked by git; ignored/untracked paths break for every clone.

## Sources

- <https://platform.claude.com/docs/en/agents-and-tools/agent-skills/best-practices>
- <https://agentskills.io/specification>
- <https://opencode.ai/docs/skills>
- Anthropic's `skill-creator` (485 lines, ~75% eval/Claude-product specific) is a reference, not a template. Do not vendor it.
