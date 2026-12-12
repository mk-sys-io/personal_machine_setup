# ADB lock accepts clean 660 root for a non-root-group user

- Status: Accepted (2026-12-12) · Supersedes: none · Source: live enables 2026-12-11/12

## Decision

`ark/scripts/ark/android_lock.py` counts a node locked at owner/group `root` with mode `600` — or clean `660` for a user verified outside the `root` group — with no extended ACL entries, no `uaccess` in `CURRENT_TAGS`, and no adb server for the user. Rule aims at `MODE="0600"`; `<nn>-ark-android-lock.rules` untag defeats `70-uaccess.rules` re-tagging, and stale ACLs stripped, not chmodded over.

## Why

The packaged rule leaves `group::rw-`; `setfacl -b` removes the mask hiding it, so stripped nodes settle at `660 root`, never `600`.

Rejected: phone-side `no_debugging_features` — hourly release window, manual recovery, unverified XOS enforcement; USBGuard/kernel deauthorize — daemon complexity; direct `chmod` — second source of truth; exact-`600`-only — unachievable from packaged residue.

Revisit only if: replug/reboot re-grants, or premises change — second login users, root-group and sudo-equivalent accounts are now preflight FAILs; setgid-root/file-cap binaries remain unscreened residual.

## Consequences

Good: live enables pass; no new daemon or package; `660` auto-rejected if premises break.

Bad (accepted cost): `600` is stronger abstractly; acceptance bets on frozen memberships and a casked random root password. Permission-bits locking stays brittle across udev/systemd/logind.
