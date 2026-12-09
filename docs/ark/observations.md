# Ark observations — 2026-10-26

Status: open · OBS-01/02/05/07/08 resolved (`a7bdf17`; Gate 0) · OBS-03/04/06/10/11 open · OBS-09 partial · Scope: allowlist, thin shims, `inet`, `netmgr namespace exec`, PATH.
Method: code inspection + live checks (2026-10-26: `unrestricted`, service
active, no grants). Correction: shell `"$@"` is correct; `netmgr`'s Typer/Click
parser consumes app flags first.

## Summary

| ID | Severity | Area | Finding |
|---|---|---|---|
| OBS-01 | High | CLI | Typer consumes app flags; `opencode stats --days …` fails |
| OBS-02 | High | Exit codes | Nonzero app exits become 127, triggering raw fallback and double execution |
| OBS-03 | High | Resolution | Bare names are not resolved via PATH; `inet opencode …` is denied |
| OBS-04 | Medium | Policy | Revoking a grant removes the shim but not the raw binary's PATH access |
| OBS-05 | Low | Shim | First arg `--ark-logs` is hijacked by every shim |
| OBS-06 | Medium | Deploy | Missing or non-executable grants still deploy shims |
| OBS-07 | Medium | Security | Extra allowlist tokens are ignored; `/usr/bin/podman pull` grants all `podman` |
| OBS-08 | Medium | Environment | Two `sudo` layers reset XDG, Wayland, D-Bus, and API-key env |
| OBS-09 | Medium | Docs | Docs and comments disagree with code on several interfaces |
| OBS-10 | Medium | UX | `remove-grant` lacks the “sync to source” hint that `add-grant` prints |
| OBS-11 | Low | Hardening | Basename collisions, non-atomic shim writes, external `sed` per run |

## OBS-01 — App flags are parsed as netmgr options (High) — RESOLVED (`a7bdf17`; Gate 0)

- **Evidence (historical, pre-`a7bdf17`; stale line numbers):** `netmgr namespace run …/opencode stats --days 2 --models 5` and
  `netmgr namespace exec /bin/echo stats --days 2` both returned
  `Error: No such option: --days` (exit 2). `render_thin` forwards `"$@"`, but
  `INET_SHIM` calls `run "$@"` and `run_cmd` called `exec` without `--`; Typer
  parsed the first layer and the inner `exec` rejected it; the granted shim
  failed on any app flag, exiting 2 before the 126/127 fallback.
- **Resolution (fixed in `a7bdf17`; Gate 0):** `namespace run` + `exec` set `ignore_unknown_options`, `allow_extra_args`, `allow_interspersed_args=False`; app argv is `ctx.args`, passed `list(ctx.args)`, then `"$@"`. App flags are verbatim; no reserved argv; `--` after the binary passes through; leading `--list`/`--status` are netmgr options. Gate 0 app-argv `namespace run /bin/echo --help`. `--ark-logs` reservation removed — see OBS-05.

## OBS-02 — Nonzero exits become 127 and double-run the app (High) — RESOLVED (`a7bdf17`; Gate 0)

- **Evidence (historical, pre-`a7bdf17`; stale line numbers):** `exec_cmd` and `run_cmd`
  used `subprocess.run(..., check=True)`; `/usr/local/bin/netmgr` mapped any
  `namespace run` exception to 127; `render_thin` treated 127/126 in
  non-locked mode as launch failure and execed the raw binary. A launched app
  that exited nonzero raised `CalledProcessError`, became 127, and re-ran
  outside the namespace; policy or `sudo` failures also triggered raw fallback;
  exit codes were not passed through. (`subprocess.run(..., check=True)` retained above as historical evidence only.)
- **Resolution (fixed in `a7bdf17`; Gate 0):** app exit codes pass through verbatim; no `CalledProcessError`→127; no 126/127 launch re-run fallback; raw re-run fallback removed; app never runs twice. `namespace.exec_cmd`/`run_cmd` use `subprocess.run(..., check=False).returncode`; `raise typer.Exit(rc)`. `netmgr-bin` (`etc/ark/netmgr-bin.py`) maps no launch exception to a synthetic 127; `wrappers.render_thin` has no `raw fallback`. Launch failure → traceback + exit 1; app did not run. Gate 0 `namespace run /usr/bin/sh -c 'exit 7'` → `7`.

## OBS-03 — Bare names are not resolved via PATH (High)

- **Evidence:** `_validate_command` realpaths `cmd[0]` only when it exists
  (`namespace.py:506-514`); bare `opencode` never matches the full-path grant.
  `resolve_binary` already resolves via `shutil.which` (`wrappers.py:78-99`)
  but is unused here.
- **Impact:** `inet opencode stats …` is denied even when
  `/home/mike/.opencode/bin/opencode` is granted, contradicting “Prefer
  `inet`”. Generated shims pass a realpath, so they are unaffected.
- **Direction:** resolve `cmd[0]` with `shutil.which`/`resolve_binary`, or
  require full paths in the interface and docs.

## OBS-04 — Revoking a grant does not disable the tool (Medium)

- **Evidence:** `dotfiles/bashrc:42-44` keeps `~/.opencode/bin` on PATH;
  revocation deletes the shim (`wrappers.py:168-177`) but not the raw binary.
  With the service down and mode not `locked`, `run_cmd` runs any command
  without allowlist validation (`namespace.py:145-153`); `locked` offers an
  interactive bypass (`namespace.py:157-168`).
- **Impact:** with a grant, `/usr/local/bin` wins; without one, the raw binary
  runs outside the netns. Revocation removes namespace access, not execution.
  In `unrestricted` that means normal internet; in `focused` only host
  controls remain. The allowlist is an entrance gate, not an execution control.
- **Direction:** document shim-vs-raw semantics; to disable on revoke, use a
  deny stub or remove the binary.

## OBS-05 — `--ark-logs` is a reserved first argument (Low) — RESOLVED (`a7bdf17`; Gate 0)

- **Evidence (historical, pre-`a7bdf17`; stale line numbers):** `render_thin` intercepted `$1 == --ark-logs`; `INET_SHIM` did the same. An app whose first argument was `--ark-logs` printed the netmgr log path and exited 0 instead of running. Historical evidence retained.
- **Resolution (fixed in `a7bdf17`; Gate 0):** `--ark-logs` removed; no reserved first arg / no `--ark-logs`; any app flag may be passed. Fixed log path `~/.local/logs/netmgr.log`.

## OBS-06 — Invalid grants still deploy shims (Medium)

- **Evidence:** `read_grants` marks missing paths (`wrappers.py:64-71`), but
  `deploy` never checks `g.missing`; it adds the name to `current` and writes
  the shim (`wrappers.py:151-158`). `list_grants` shows `MISSING`
  (`namespace.py:187`).
- **Impact:** uninstalling a granted binary leaves a dead shim on PATH; the
  name is in `current`, so stale-shim sweeping does not remove it.
- **Direction:** skip or fail missing/non-executable grants and remove shims.

## OBS-07 — Extra allowlist tokens silently broaden a grant (Medium) — RESOLVED (`a7bdf17`; Gate 0)

- **Evidence (historical, pre-`a7bdf17`; stale line numbers):** both readers took only `line.split()[0]`; `docs/ark/ark-user-guide.md` still advertised `[arg]`. A stale `/usr/bin/podman pull` line granted all `podman` subcommands, not just `pull` — silent security broadening. Historical evidence retained; `[arg]` doc removed in Phase 13.
- **Resolution (grammar half closed in `a7bdf17`; Gate 0):** single-token allowlist lines; `line.split()`; `len(parts)!=1` → hard error naming file/line; trailing tokens hard error; `_fmt_grant` path-only; `_validate_command` also strict; `exec-grant add` no `[arg]`; `[arg]` removed in Phase 13. Bare-binary grants still intentionally allow all subcommands (not subcommand-limited grants; see `Corrected assumptions`). Gate 0 `awk 'NF>2'` allowlist empty + docs fixed = resolved.

## OBS-08 — Environment is reset across two sudo layers (Medium) — RESOLVED (`a7bdf17`; Gate 0)

- **Evidence (historical, pre-`a7bdf17`; stale line numbers):** `exec_cmd` runs `ip netns exec … sudo -u user …`. `etc/ark/sudoers.d/40-netmgr` had only NOPASSWD; `etc/ark/sudoers.d/00-base` defined no `env_keep`/`Defaults`. `XDG_RUNTIME_DIR`, `WAYLAND_DISPLAY`, `DBUS_SESSION_BUS_ADDRESS`, `SSH_AUTH_SOCK`, and API keys were dropped across two `sudo` layers. `docs/restriction-policy.md` already names GUI env vars (`Grant evaluation checklist`). Historical evidence retained.
- **Resolution (fixed in `a7bdf17`; Gate 0):** `ENV_ALLOW=XDG_RUNTIME_DIR,WAYLAND_DISPLAY,DBUS_SESSION_BUS_ADDRESS,SSH_AUTH_SOCK`; each passed only if set, as `env K=V` at `ip netns exec … sudo -u …`; `Defaults env_keep += …` in `etc/ark/sudoers.d/00-base`. API keys not carried; no `SETENV`; no `LD_PRELOAD`. `docs/restriction-policy.md` names GUI env vars.

## OBS-09 — Docs and comments disagree with code (Medium) — PARTIAL (Phase-13 docs half fixed; `enable.py` deploy comment fixed; other code comments open)

- **Evidence (historical, pre-Phase-13; stale line numbers not re-verified):** `docs/ark/ark-user-guide.md` and code comments contradicted code on app-argv passthrough (OBS-01); extra allowlist token grammar (OBS-07); `ark abort --now`; `--ark-logs`; `netmgr` NOPASSWD; `exec-grant deploy`; a historical `__init__.py:432` “deploy/list any mode” claim (stale line number; not claimed absent); `enable.py` called deploy “ungated”; `dotfiles/bashrc` carried `uncomment only if the shim is unavailable` on an already-active `export PATH`. Historical evidence retained; users followed interfaces that fail; future changes inherit false assumptions.
- **Resolution — docs half fixed in Phase 13 (docs only; code comments remain):** `docs/ark/ark-user-guide.md` `ark abort --now` removal + `exec-grant deploy` correction + `netmgr` NOPASSWD + app-argv grammar (`[arg]`, `--bashrc`, `--ark-logs`) removals are docs fixes; prior stale guide line-number refs in OBS-09 removed/updated to “fixed in Phase 13; refer to headings”; `__init__.py:432` stale ref not claimed absent. `docs/ark/ark-user-guide.md` concurrently edited in Phase 13; refer to headings/symbols, not line numbers. OBS-09 NOT fully resolved.
- **Fixed — `enable.py` deploy comment:** `ark/scripts/ark/enable.py` `netmgr.wrappers.deploy()` call-site comment now reads `Rebuild shims + inet while mode is still unrestricted (deploy requires it)`; was `plan §5 — deploy is ungated`, while `wrappers.deploy()` calls `require_unrestricted()`.
- **Remaining — code comments disagree with code (symbol + string; no fabricated line numbers; Phase-13 docs fixes do not fix code comments):**
  - `ark/scripts/netmgr/__init__.py`, `exec-grant` subcommands section header comment `edit unrestricted; deploy/list any mode`, while `wrappers.deploy()` calls `require_unrestricted()` (exec-grant `deploy` unrestricted + root; `list` reads any mode; `add`/`remove` unrestricted + root).
  - `dotfiles/bashrc`, `opencode` block comment `uncomment only if the shim is unavailable`, though `export PATH="$HOME/.opencode/bin:$PATH"` is already uncommented (`/usr/local/bin` guard-prepended last).
  - `etc/ark/timeshift/99-ark-abort-log`, header comment `ark abort --now`, but `ark abort` has no `--now`.
  - possibly `ark/scripts/netmgr/guards.py`, `require_unrestricted` docstring `ark enable` / `lock` / `disable`, and `ark/scripts/ark/disable.py` `When ark lock is re-added`, but `ark lock` is absent; minimum required remainder is the list above.
- **Direction:** reconcile remaining code comments with code; add a parity check.

## OBS-10 — `remove-grant` does not remind you to sync (Medium)

- **Evidence:** `add_grant` prints the sync line (`namespace.py:282`);
  `remove_grant` only logs “Revoked” (`namespace.py:313-319`).
- **Impact:** a live removal silently reverts on the next deploy that
  re-renders the source allowlist.
- **Direction:** print the same sync hint on remove.

## OBS-11 — Shim deployment edge cases (Low)

- **Evidence:** shims are keyed by basename (`wrappers.py:154-156`), so
  duplicate basenames overwrite. `_write_shim` uses `write_text` then
  `chmod`/`chown` (`wrappers.py:161-165`), which is not atomic. Every shim
  calls external `sed` to read mode (`wrappers.py:127`).
- **Impact:** duplicate basenames route to one binary; an interrupted write
  can leave a partial shim; missing `sed` or unusual PATH leaves mode empty
  and disables fallback.
- **Direction:** detect duplicate basenames, write via temp + rename, read
  mode with a bash builtin.

## Corrected assumptions

- Shell `"$@"` plus `exec` is correct; OBS-01 was a CLI-parser failure above it, now fixed in `a7bdf17` (`ignore_unknown_options`, `allow_extra_args`, `allow_interspersed_args=False`, `ctx.args`, `list(ctx.args)`, `"$@"`); no reserved argv. (OBS-01.)
- Bare-binary grants intentionally allow all subcommands; not subcommand-limited grants. OBS-07 grammar half closed in `a7bdf17`: single-token lines; `line.split()`; `len(parts)!=1` hard error naming file/line; trailing tokens hard error; `_fmt_grant` path-only; `_validate_command` strict; `exec-grant add` no `[arg]`; `[arg]` removed in Phase 13; resolved per Gate 0. (OBS-07.)
- `sudo` env reset is partly documented; OBS-08 fixed in `a7bdf17`: `ENV_ALLOW=XDG_RUNTIME_DIR,WAYLAND_DISPLAY,DBUS_SESSION_BUS_ADDRESS,SSH_AUTH_SOCK` re-injected when set via `env K=V` at `ip netns exec … sudo -u …`; `Defaults env_keep += …` in `etc/ark/sudoers.d/00-base`; API keys not carried; no `SETENV`; no `LD_PRELOAD`; `docs/restriction-policy.md` names GUI env vars. (OBS-08.)

## Cross-references

- `docs/ark/ark-user-guide.md` — user-facing behavior and command examples.
- `docs/restriction-policy.md` — policy, threat model, env checklist.
- `docs/ark/ark-enhancement.md` — design context.
- `docs/adr/README.md` — file an ADR only if a fix crosses the gate.
- `docs/backlog/backlog.md` — park individual fixes after triage; do not duplicate.
