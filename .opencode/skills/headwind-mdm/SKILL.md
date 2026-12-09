---
name: headwind-mdm
description: Load before editing, debugging, or reviewing this repo's Headwind MDM integration — server install/TLS, policy application, ADB enrollment/channel, admin credentials, and Ark lockdown gates — and whenever a change touches lib/63/64/66/67, etc/mdm/policy, or mdm-channel. Not for upstream Headwind tutorials, and not for running operator-only install, enrollment, or debloat on a physical device.
---

# headwind-mdm

Architecture and phone/server model: `../../../docs/mdm/architecture.md`.
Lookup map: `references/map.md`.

## Rules

- **Edition gate.** Free Community, self-hosted on-premise. Do not recommend Enterprise/Cloud, licence keys,
  hosted demo, or paid plugins. An edition matrix is licensing guidance, not proof of WAR capability; verify
  the deployed server before declaring a feature unavailable.
- **Read order.** Classify the question, then read the architecture doc or the cited module docstring/symbol.
  Do not grep the tree to be safe. Fetch upstream docs last, only for a missing upstream-behaviour claim.
- **Channel.** Agent reaches the laptop over USB `adb reverse` loopback only: no LAN, DNS, tethering, or HTTPS
  in the agent path. ADB is permanent; never propose `adb_enabled=0`, `no_debugging_features`, QR-primary
  enrollment, or a phone-side debugging toggle.
- **Policy.** `etc/mdm/policy/policy.json` is applied by `67 --enroll`; `66` validates only. Panel edits are
  drift. `blocked` is a repo-side deny list; Headwind has no blacklist.
- **Secrets.** DB password's persistent store is `ROOT.xml`; keep it out of `secrets.env`. Admin password is
  Ark-owned; kiosk/DuckDNS secrets stay in `secrets.env`. Rotate `authtoken` with every password change.
- **Verification.** Require fail-closed readback before mutation, serial-only correlation, and the REST
  envelope contract. `adb shell` can return rc=0 on remote errors. Install, enrollment, and physical-device
  checks are operator hand-offs: report unassessed.
- **Version/flag claims.** `--help` is the source for flags; do not quote versions, ports, or hashes from
  memory. Cite the module or doc.

## Gotchas

- `no_debugging_features` is one-way: it kills the channel and recovery needs a factory reset that destroys
  enrolment.
- Stale `ROOT.xml~` and `ROOT.xml.bak-domainswap` are valid DB passwords; converge must delete them.
- Transsion/XOS enforcement is UNVERIFIED; silence is not clearance. No reinstall-proof blocking claim.
