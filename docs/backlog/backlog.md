# Backlog — parked future tasks

Portable future-task list. One `## NNN-slug` section per task; numbers never reused.
Append new tasks at the end. Status changes edit only the `status:` line.
Tombstones stay one line. If a drop reason trips the ADR gate
(`docs/adr/README.md`), file an ADR and link it; this file points, never duplicates.

## 001 shell-theme-zsh-catppuccin

- status: parked
- created: 2026-09-17 · review-by: 2027-03-17
- urgency: someday · effort: L
- problem: Login shell is a bash monolith (`dotfiles/bashrc`); no zsh features; no cohesive terminal palette.
- task: Migrate login shell to plain zsh + starship; theme kitty/fzf/starship in Catppuccin Mocha; bash stays as fallback.
- trigger: resume when active plans queue is clear; un-parks independently.
- notes: P10k rejected (archived 2024); scope terminal only; prompt = rainbow pills via zsh function (starship can't color per-segment).
- reverify: dead repo-rework/system/README.md Files-table row → enhancement index; Makefile hook per Stream A4.

## 002 nix-home-manager-only

- status: parked
- created: 2026-09-17 · review-by: 2027-03-17
- urgency: someday · effort: L
- problem: 13 install methods across 13 `packages/*.txt` files; no single update path in focused/locked mode.
- task: Replace fragmented installs with Nix + home-manager as the only user-app package manager on Debian base.
- trigger: resume when package-update pain exceeds migration cost; un-parks independently.
- notes: Open proposal (2026-09-03), not locked; single Nix update path replaces the 13-method update idea.
- reverify: install.py bootstrap wording; absolute active/… link paths.

## 003 scheduled-backup-timers

- status: parked
- created: 2026-09-27 · review-by: 2027-03-27
- urgency: soon · effort: M
- problem: Backups are manual-only (40-E); a suspended laptop silently skips runs.
- task: Add user systemd timers — daily backup, weekly `forget --prune`, monthly `check` — with 80% quota alert / 90% fail-loud.
- trigger: resume when manual cloud flow (40-E) is stable for 4 weeks.
- notes: Systemd timers over cron (`Persistent=true` catches suspend-missed runs); prune locks repo so weekly, not daily; retention keep-daily 7 / keep-weekly 4 / keep-monthly 6.
- reverify: restic flags against installed version; B2 usage API vs `restic stats` for quota wrapper.

## 004 opencode-v2-migration-eval

- status: parked
- created: 2026-10-02 · review-by: 2027-04-02
- urgency: someday · effort: M
- problem: V1 (1.18.34) was current when this was filed; new engine work landed in V2, so migration was deliberate rather than in-place.
- task: Evaluate migrating to OpenCode V2 (separate install, replaces V1 binary); re-check compaction-model pin and subagent resume/steer gaps first.
- trigger: resume when V1 EOL is announced, or a V2-only feature (shared server, steer/queue) outweighs the compaction-model loss.
- notes: Superseded 2026-11-23 — V2.4.0 is installed and in use. V1 config was normalized in memory (no rewrite needed for behavior); the V1 plugin was already deleted and the inert `lsp` block was deleted. Native V2 conversion landed the same day in `dev/opencode/deploy/opencode.jsonc`: `permission`/`agent`/`provider` → `permissions`/`agents`/`providers`, MCP servers under `mcp.servers`, `npm` → `package`, `options` → `settings`, both ignored `whitelist` keys removed, and agent `temperature` dropped (V2 keeps it in `request.body` but does not send it).
- resolution: 2026-11-23 — V2 adopted; config converted and checked for parity with `opencode debug config`. No migration work remains.

## 005 opencode-grep-result-permissions

- status: parked
- created: 2026-10-02 · review-by: 2026-11-02
- urgency: soon · effort: S
- problem: `grep`/`glob` permissions match the search *pattern*, not the matched file, so the `read` denylist never filters their output — `grep` in `~/.aws` printed credential lines verbatim (reproduced 2026-10-02). `glob` is repo-scoped and did not leak.
- task: Close content-search exfiltration — either a `tool.execute.before` plugin vetoing `grep`/`glob` whose path resolves into a secret dir, or `"grep": "deny"` outright.
- trigger: resume when #17073 merges a fix; the V2 migration (004, resolved 2026-11-23) did NOT close it.
- notes: Upstream #17073 open since 2026-03-11 (assignee rekram1-node), but fix PRs #35682/#35696 closed *unmerged* — treat as unfixed, not queued (status as filed, not re-verified 2026-11-23). V2 `grep.ts` was verified identical (`resources: [input.pattern]`); V2 `policies.tool.use` now exists but matches the same `grep` regex resource, so it does not help either. Caveat: unverified whether plugin hooks intercept *subagent* tool calls (#5894) — decisive, since subagents are the roaming case.
- reverify: #17073 state; #5894 hook-vs-subagent; whether any grep path-shaped rule can match at all.

## 006 opencode-symlink-permission-bypass

- status: parked
- created: 2026-10-02 · review-by: 2026-11-02
- urgency: soon · effort: M
- problem: Permission patterns match the literal path string and never the real path, so a symlink inside `/tmp/opencode` pointing at `~/.ssh` read the real file (reproduced 2026-10-02). Hard links / bind mounts likely equivalent.
- task: Decide between a `tool.execute.before` plugin calling `realpathSync` on the path arg, dropping the `/tmp/opencode` external allow, moving secrets outside `$HOME`, or an OS sandbox (bwrap/Landlock).
- trigger: resume with 004, or when #51347 lands a realpath fix.
- notes: #51347 open, assignee kitlangton, **no linked PR or branch** as of 2026-10-02; POSIX-only (Windows already realpaths). #40160 open covers the external_directory variant; #43346 closed not_planned. Only an OS sandbox survives `bash`, which bypasses every in-app control (#18396) — so this is mitigation, not a boundary. Plugin TOCTOU remains: realpath-then-open still races.
- reverify: #51347 + #40160 state; #5894 (do plugin hooks intercept subagent tool calls?).

## 007 opencode-p10-batch-bypass

- status: parked
- created: 2026-10-05 · review-by: 2027-04-05
- urgency: someday · effort: M
- problem: P10's bash best-effort regex layer admits false negatives (heredoc bodies, `echo…|python3`, `awk system()`) — batch writes through these paths bypass the branch guard.
- task: Close batch-write bypass — either tighten the regex layer, add an OS sandbox (bwrap/Landlock), or document the limitation as accepted risk.
- trigger: resume when P10 main-branch guard is otherwise ready to ship, or when a bypass is observed in the wild.
- notes: P10 box (opencode-reorder.md:185-188) lists the false negatives in-code; only an OS sandbox survives `bash`, which bypasses every in-app control (#18396). Precedent: 005/006 in this backlog.
- reverify: grep for heredoc/echo-pipe/awk-system patterns in agent output; confirm sandbox feasibility on Debian trixie.

## 008 opencode-p10-toctou

- status: parked
- created: 2026-10-05 · review-by: 2027-04-05
- urgency: someday · effort: S
- problem: Branch-guard plugin's realpath-then-open check is a TOCTOU race — path can change between the check and the actual write.
- task: Close TOCTOU — either accept the race as bounded risk (repo-root scoping limits blast radius), move to an OS-level sandbox, or add a post-write verify-and-revert.
- trigger: resume with 011 (main-guard) or when #51347 lands a realpath fix that eliminates the race.
- notes: #51347 open, assignee kitlangton, no linked PR or branch as of 2026-10-02; POSIX-only. Plugin TOCTOU remains even if upstream fixes path resolution.
- reverify: #51347 state; whether any post-write verify can run without itself being racy.

## 009 opencode-init-override

- status: parked
- created: 2026-10-05 · review-by: 2027-04-05
- urgency: someday · effort: M
- problem: Stock `/init` writes a generic prose-dump AGENTS.md that knows nothing about this repo's router conventions — every new repo starts unrouted.
- task: Create `dev/opencode/deploy/commands/init.md` (same-name override of built-in `/init`): stock `initialize.txt` copied verbatim + preamble (load `agents-md-router` Author mode incl. sibling cookbook read, prefer repo docs broadly over global defaults, reconcile never duplicate, end with `git diff --stat`); `agent: build` mandatory (deliverable is file writes, `plan` agent denies them).
- trigger: resume when repo-onboarding pain exceeds build cost, or when P5 is explicitly re-authorized.
- notes: Build-time gate: diff upstream `sst/opencode` vs `anomalyco/opencode` dev-fork `initialize.txt`, copy verbatim, stop on disagreement. `/init` on a foreign repo must yield a router (drill run from `plan`-mode session to prove `agent: build` escalation fires).
- reverify: `/init` on foreign repo produces router; re-run on good file → minimal diff.

## 010 opencode-git-gates

- status: parked
- created: 2026-10-05 · review-by: 2027-04-05
- urgency: soon · effort: M
- problem: The model can run destructive git ops unchallenged — force-push, `reset --hard`, amend/rebase on pushed commits, blind `git add .`.
- task: Add 5-line style card to global `dev/harness/AGENTS.md` (high placement, right after the P8 golden block): conventional `type(scope):` subject ≤50; body why-not-what; atomic commits, never blind `git add .`; no AI attribution trailers; revert-only-on-clean-tree (dirty → stop + report). Add deny/ask patterns in `opencode.jsonc` (last-match-wins ordering: catch-all first, specifics last): DENY force-push ×4 spellings, `reset --hard`, `filter-branch`/`filter-repo`, `clean -fd`, blanket `checkout --`, `stash drop/clear`, `branch -D`, amend/rebase on pushed; ASK plain push (DENY `main`), commit-unless-asked, unpushed-own amend/rebase, pull; explicit ALLOW `fetch`, `revert`.
- trigger: resume when P9 is explicitly re-authorized, or after a near-miss destructive op.
- notes: Deny/ask patterns in `opencode.jsonc` are runtime-loaded, same vehicle as P8's hook. Style card placement is high (after golden block) so it survives compaction.
- reverify: `reset --hard`/`push --force` blocked, plain `push` asks, `revert` passes, style spot-check on a phase-close commit.

## 011 opencode-main-guard

- status: parked
- created: 2026-10-05 · review-by: 2027-04-05
- urgency: someday · effort: L
- problem: The agent writes directly on main — production branch with no guard.
- task: Branch-guard plugin (first-party, ~50 lines, same `make dev` vehicle as P9): scratch-first carve-out (`/tmp/opencode` always allowed, checked before branch); live `git -C <worktree>` branch check per call, never cached; `realpath` targets incl. `apply_patch.patchText` paths; repo-root scoping (outside root → existing chains untouched). STOP text verbatim: stop + report, user decides — names neither branch creation nor the toggle, forecloses bash/python/sed/heredoc/tee routing. Bash best-effort regex layer (`sed -i`, `perl -i`, `awk -i inplace`, `>`/`>>`, `tee`, `python…open(…"w"`, `cat…>`) + deterministic git denylist underneath; documented false-negatives (heredoc bodies, `echo…|python3`, `awk system()`) admitted in-code comments, not prose. `/allow-main` session toggle (`command.execute.before` → in-memory session-keyed Map; restart/config-change resets to guarded) + spawn gate (`task` with writer `subagent_type` on main throws with why; `explore`/`plan` pass; per-tool re-check inside child covers propagation).
- trigger: resume when P10 is explicitly re-authorized, or after an accidental main write.
- notes: 007/008 cover known gaps (batch-bypass + TOCTOU). Experimental hooks may break without notice; remove-don't-degrade on breakage (researcher-subagent precedent).
- reverify: cold session on main — Write denied with STOP text verbatim; `python -c` bypass denied; `/tmp/opencode` write passes; human branch-switch in terminal → agent continues; builder spawn on main throws with why; new session guarded again; `--auto` still blocked; subagent propagation tested + documented.

## 012 cargo-uad-package-id — dropped 2026-10-19: uad removed; cargo source-build path deleted (only crates.io installs remain)

## 013 vault-restore-unverified — retired 2026-10-21: vault stream deleted with the gopass/GPG removal (see docs/postmortem/gopass-removal-postmortem.md; the livedata prompt chain is the replacement and was exercised)

## 014 restore-overwrite-flag-dead

- status: parked
- created: 2026-10-19 · review-by: 2027-04-19
- urgency: someday · effort: S
- problem: `lib/40-restore.py` parses `--overwrite` (`choices=["if-changed"]`) but never reads it; it is a no-op.
- task: Decide remove vs implement — do not silently remove it.
- trigger: next touch of the restore flag surface.
- notes: `backup.md`'s flag table still documents the row; leave it until the decision lands.
- reverify: grep `--overwrite` in `lib/40-restore.py`; confirm the chosen outcome.

## 015 package-management-stack

- status: parked · Phase 1 (apt-over-dpkg) landed 2026-10-22
- created: 2026-10-22 · review-by: 2027-04-22
- urgency: soon · effort: M
- problem: `lib/20-packages.py` is 1,342 LOC over a dozen install methods; most GitHub artifacts lack checksum/lock coverage, and one workstation does not justify Ansible while Ark blocks Nix/Flatpak/Snap.
- task: Phase 1 landed 2026-10-22: `apt-get install ./file.deb` in `lib/20-packages.py` and `lib/35-nvidia.sh`, `gpg` in stage-0, a read-only apt resolve filter, and dpkg self-repair. Remaining: SHA256 pins for GitHub artifacts, and review deb822/pins. Then, if still worthwhile, migrate GitHub binaries and Go tools to `mise` `[tools]` with `mise.lock` + `--locked`; keep npm on ADR-014, keep curl scripts until assets are verified, split pip CLIs (`uv tool`) from libraries (dedicated `uv` venv), and defer full `mise bootstrap`.
- trigger: resume for the SHA256/deb822 work or Phase 2, or when package-update pain exceeds migration cost; start with a clean-VM spike.
- notes: Community evidence is mostly anecdotal but consistent: single host does not justify Ansible; Debian prefers apt over `dpkg`, deb822 + pins; Nix is strongest but Ark-blocked (`docs/restriction-policy.md:159-179`, `ark/scripts/netmgr/guards.py:119-127`); `mise` `[tools]` is credible, full bootstrap is sequence-not-transaction. Rejected: Ansible (fleet tool, added deps, rc=2→SKIP), pyinfra (thin modules), deb-get (GitHub PAT), topgrade (updater only); aqua/cargo-binstall are backends/complements only. Moving npm to mise would reopen ADR-014 (`docs/adr/014-user-npm-prefix.md:22`), so Phase 2 excludes npm unless that ADR is amended. ADR owed before Phase 2 (gate: alternatives rejected + user-space boundary + cross-module impact). 002 stays parked unless Ark lifts the Nix ban.
- reverify: clean-VM `./install.py` twice (idempotent); `mise install --locked`; `ruff check --fix`, `basedpyright`, `bash -n`, `shellcheck`; confirm failures map to FAIL, not SKIP (`lib/helpers/opslog.py:437-445`).

## 006 ventoy-iso-selection

- status: parked
- created: 2026-10-29 · review-by: 2027-04-29
- urgency: someday · effort: S
- problem: `tools/make-ventoy-stick.sh` carries installer/launcher at the stick root; whether both Windows ISOs are also carried is undecided.
- task: Decide whether both Windows ISOs are carried on the Ventoy stick alongside the scripts.
- trigger: resume when Phase 1 verification on `/dev/nvme0n1p4` is complete.
- notes: Moved out of `docs/windows/README.md` per plan §7.4; scripts already copy `windows-setup.ps1` and `run-windows-setup.cmd` to the stick root.

## 016 windows-setup-revision

- status: parked
- created: 2026-10-30 · review-by: 2027-04-30
- urgency: soon · effort: M
- problem: Windows setup system (`windows/windows-setup.ps1`) is provisioned and was tested on a new system, but needs revision for: failure to install winget on LTSC IoT Enterprise, exit-code contract inconsistencies, logging system robustness, and user-facing output clarity.
- task: Revise the Windows setup installer — harden winget bootstrap and its failure path (MANUAL INSTALL guidance), align exit codes with documented contract (activation-only failure → 3, warnings → 2), improve logging (structured step results, per-layer internet diagnostics), and clarify user-facing output (preflight summary, manual follow-ups). Re-run full target verification on `/dev/nvme0n1p4` (§8.2) before flipping WP statuses.
- trigger: resume after Phase 1 runtime verification; un-parks independently.
- notes: Static gates currently green; runtime gates (full run, idempotency, crash recovery, failure modes, transfer test) pending. NVIDIA App dropped in favor of direct DCH driver install (see setup-script.md). qBittorrent remains Debian-only (`packages/apt.txt`).
- reverify: PS parse, `bash -n`/`shellcheck` on launcher, `git diff --check`, `--check-apt`; target run on `/dev/nvme0n1p4` with exit code 0.

## 017 uv-tools-list-type

- status: parked
- created: 2026-10-31 · review-by: 2027-04-30
- urgency: soon · effort: S
- problem: `packages/` has no list type for uv-installed CLI tools (e.g. `litellm`), so the `uv tool install 'litellm[proxy,extra_proxy]==1.106.6'` step in Phase 6 is a manual, undocumented operator action. `packages/pip_packages.txt` covers libraries only; the existing anchor text ("split pip CLIs (`uv tool`) from libraries (dedicated `uv` venv)") was never turned into a list.
- task: Add a dedicated `packages/uv_tools.txt` list type to `lib/20-packages.py` (one spec per line, like `apt.txt`), plus a `uv tool install` stage that reads it, with `--locked`-style pinning and a re-run-safe upgrade path. First consumer: `litellm[proxy,extra_proxy]==1.106.6`.
- trigger: resume on the next litellm-class CLI-tool churn, or when a second uv-tool CLI is needed.
- notes: Phase 6 install stays manual (`uv tool install ...`) until this lands; do not block the scout pipeline on it. Anchored on the package-management-stack entry (015) for the uv-tool split wording.

## 018 scout-manual-deploy

- status: parked
- created: 2026-11-01 · review-by: 2027-05-01
- urgency: soon · effort: M
- problem: Scout infra is not in install.py's step table and is not part of
  `make all`; a new machine needs `make scout` run by hand after the operator
  convergence block (salt paste, linger, uv tool install, prisma priming, live
  smoke). The salt-paste guard in scout-secrets.sh makes unattended install
  impossible without a secrets facility.
- task: Either (a) keep manual and document the convergence block as the
  supported path, or (b) adopt a secrets facility (Bitwarden CLI or SOPS+age —
  both GO but deferred in docs/postmortem/gopass-removal-postmortem.md) to
  inject LITELLM_SALT_KEY, then add a `user_scout` StepDef (make_target="scout",
  prerequisite user_tools) to install.py and `scout` to `make all`.
- trigger: resume when prompt friction from the salt paste bites, or when a
  second machine needs scout without operator attendance.
- notes: Scout's own creds (pg password, master key) are generated locally
  and need no custody; only LITELLM_SALT_KEY is operator-held. Upstream
  provider keys belong to LiteLLM, not scout.

## 019 notification-unified-interface

- status: parked
- created: 2026-11-03 · review-by: 2027-05-03
- urgency: soon · effort: L
- problem: 11 notification producers integrate with swaync/notify-send via arbitrary per-producer idioms (three helper-resolution idioms ×7+2+2 copies, four "don't show" spellings, mixed monotonic/wall clock models, hardcoded uid/env lines); every observed failure since 2026-11-03 was a notification-layer miss while the underlying action succeeded. Daemon-side logging does not exist (no OSS provides it either), and the sway session PATH lacks `~/.local/bin` so most producers silently fall back to raw notify-send.
- task: Re-base the notification system on the assessment in `docs/backlog/notification-reassessment.md`: swaync catch-all `scripts` hook as daemon-side logger, thin `tools/notify` producer wrapper, adopt wob/SwayOSD + batsignal + gammastep-or-systemd-timer, collapse 4 niche producers onto the wrapper, then execute the `docs/notification-debugging.md` dismantling runbook.
- trigger: resume per the assessment doc's precedence list (catch-all logger first); un-parks independently.
- notes: Assessment is a context doc, deliberately not a plan — open decisions (PATH strategy A/B, gammastep-vs-timer, keep-or-drop D-Bus observer) must be taken before work starts; caveats and unverified claims live there.
- reverify: catch-all hook smoke on installed swaync 0.11.0; given sway-session/manager PATH facts as of 2026-11-03; OSS activity dates pinned at 2026-11-03 fetches.

## 020 markdown-validation-gap

- status: done · 2026-11-24: global hook + shared policy (see docs/markdown-tooling.md)
- created: 2026-11-15 · review-by: 2027-05-15
- urgency: someday · effort: S
- problem: Markdown has a formatter and no validator. Zed runs Prettier on save, but `prettier --check` passes structurally broken documents — measured 2026-11-15: a table whose delimiter row has one column too many, an H1→H3 jump, an unclosed `[link](url`, and a document with two H1s all exit 0. Biome can parse, format and lint `.md`, but ships 6 markdown rules (5 nursery, 1 suspicious, none recommended — `useConsistentHeadingLevel`, `useConsistentUnicodeBom`, `useFencedCodeLanguage`, `useSingleTopLevelHeading`, `useTopLevelHeading`, `noEmptySource`), none covering tables or lists, and the only broadly useful one (`useFencedCodeLanguage`) has no fixer. Markdown is also outside the commit hook and the typescript-lint skill by policy, so nothing gates a `.md` change.
- task: Evaluate `markdownlint-cli2` against the `rumdl` Zed extension (table/list/heading/fence coverage, fixer quality, speed, Zed integration), then decide whether `.md` joins the hook and whether Biome's force-ignore on `*.md` gets relaxed.
- trigger: markdown breakage recurs in a shipped doc, or a Biome release promotes the markdown rules out of nursery into `recommended`.
- notes: Ownership today is Prettier only (`docs/typescript-tooling.md`); Biome force-ignores `*.md` via the shared policy in `dev/biome/shared.json`. Measured noise baseline: 103 untagged fences across 19 tracked md files, nearly all command output — `useFencedCodeLanguage` alone would be pure churn, which is why the decision is a linter choice, not a rule flip.

## 021 netns-dns-incident-probe

- status: resolved
- created: 2026-12-13 · review-by: 2027-06-13
- urgency: soon · effort: S
- problem: Wrapped apps (only `opencode` granted so far) intermittently fail with `getaddrinfo EAI_AGAIN opencode.ai` after long idle/suspend. Relaunch does not help; reboot does. Capturing the network-stack state at episode time required manual commands at exactly the wrong moment, so the stale state (veth carrier? route/neigh? NAT/conntrack? WiFi?) was never observed.
- task: `ark-netns-probe` systemd timer (1 min, `Persistent=true` so suspend-missed runs fire on resume) runs `netmgr namespace probe`: each tick samples `opencode.ai` five times across ~25s plus one `github.com` control; edge-triggered, confirmed-failure-only evidence bundles in `/opt/ark/logs/incidents/` plus journal summaries. Log-only — no auto-repair until a bundle identifies the stale state. Runbook: `docs/recovery/netns-dns-eai-again.md`.
- trigger: review at `review-by` **or** at the first captured incident, whichever is sooner. Review decides: extend another cycle, promote to permanent health monitoring, add a repair stage, or retire.
- notes: The timer/prober/bundles are temporary instrumentation; the `dns=` check inside `ark status` may stay permanently as ordinary health reporting. **No-hit rule:** zero confirmed incidents by `review-by` (with the hardened per-netns resolv.conf deployed throughout) makes retirement the default candidate — absence of evidence over a full cycle is itself the finding. If an incident is captured and its cause fixed, retire after one confirmation cycle. The probe self-warns in the journal once per boot after `review-by` so a long quiet period cannot silently extend this forever. Retirement procedure lives in the runbook.
- evidence 2026-12-14: detector v1 missed that day's episode — on the previous boot the `EAI_AGAIN` cluster ran 14:01:54–14:08:01 local, probe ticks at 14:00:32 (pre-cluster) and 14:05:52 (mid-cluster, `github.com` OK in <1s) bracketed it, and the operator reboot (new boot 14:09:13) preempted the next tick; the error text was pasted to the agent at 14:55, post-reboot. Failures are intermittent bursts, so v2 samples repeatedly per 1-min tick and logs suspect bursts that clear on confirm. Also fixed in v2: `RuntimeDirectoryPreserve=yes` — without it systemd deleted `/run/ark-netns-probe/state` after every oneshot run, breaking edge-triggering.
- root cause 2026-12-14 (later same day): the episodes followed `./install.py --only 60,61` — reproduced twice, plus a `--only 60`-only wedge at 15:17Z that day. 60's `deploy_file` copied raw gomplate templates in place (`cp` truncate) over rendered deployments: the per-netns `resolv.conf` inode bind-mounted by running wrapped apps was overwritten with literal `nameserver {{ .Env... }}` lines, permanently wedging their DNS (fresh processes healthy; full app restart including the `serve` daemon resets, as does reboot), and systemd units sat raw until 61 rendered them (probe ticks crashed with `can't open file '//{{'` during installs). Individual steps (`restart nftables`, `sysctl --system`) were exonerated with background-fetch witnesses; interactive chat masks DNS wedges via pooled connections, so only scheduled background fetches are valid witnesses. Fixed by atomic staging in `ark_common.deploy_file` (changed bytes are installed via a temp in the destination directory + rename, never truncated in place, so pinned inodes keep valid content) plus rendering staged templates inside 60 before daemon-reload (60 now invokes the existing `render_templates.py`; `--only 60` alone ends fully rendered, and 61 substitution no-ops for those files). The fresh-process probe cannot detect this class (ticks healthy while apps wedged) — its remaining value is timing/negative evidence only.
- resolution: 2026-12-14 — cause fixed in `deploy_file` atomic staging + render-before-reload in 60 (see above); live regression passed the same day (`--only 60` with a session running: no bug, dues clean). Temporary logger retired ahead of its review-by date: timer/service/probe.py/CLI/deploy wiring removed; the `dns=` check in `namespace status` and the resolv.conf hardening stay as permanent health/resilience measures. No incident bundle was ever captured (the directory was never created).

## 022 netns-systemd-service-path

- status: parked
- created: 2026-12-16 · review-by: 2027-06-16
- urgency: someday · effort: S
- problem: All namespace grants so far are wrapper-launched foreground apps (`opencode`, qBittorrent GUI). A future always-on daemon needing namespace internet has no documented path and might be force-fit into the allowlist.
- task: When such an app appears, add it service-hosted per `docs/restriction-policy.md` "Background daemons: the systemd service path" + `docs/ark/ark-user-guide.md` "Background services in the namespace" (system unit with `NetworkNamespacePath=/run/netns/internet-netns`, `BindsTo=internet-netns.service`; never dual-grant).
- trigger: a daemon-shaped app needs open internet in focused/locked mode.
- notes: Docs landed 2026-12-16 (branch `feat/qbittorrent-wrapper-dnat`); no unit exists yet by design. The IPv4-only room limitation is recorded in `restriction-policy.md` — revisit IPv6 only per its trigger.
