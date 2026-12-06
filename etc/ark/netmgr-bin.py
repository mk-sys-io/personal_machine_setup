#!/usr/bin/env python3
"""netmgr — network management CLI for the ark system (sys.path launcher).

/usr/local/bin/netmgr points here so the deployed netmgr package (under
$ARK_DATA_PATH/scripts) is importable regardless of the invoking user's
environment — a plain copy of ark/scripts/netmgr.py would fail `from netmgr
import main` because /usr/local/bin is not on the package search path.

Exit-code contract: run_cmd uses exec semantics, so a successfully launched
app's exit code passes through verbatim. A launch failure prints the
traceback and exits 1. There is no synthetic exit-code mapping for launch
failures and no shim re-run fallback; every subcommand shares this behavior.
"""

import sys
import traceback

sys.path.insert(0, "{{ .Env.ARK_DATA_PATH }}/scripts")

_RUN_CMD = sys.argv[1:3] == ["namespace", "run"]

try:
    from netmgr import main
except Exception:  # noqa: BLE001 — any import failure (incl. perms) -> traceback + 1
    traceback.print_exc()
    sys.exit(1)

try:
    main()
except SystemExit:
    raise
except Exception:  # noqa: BLE001
    if _RUN_CMD:
        traceback.print_exc()
        sys.exit(1)
    raise
