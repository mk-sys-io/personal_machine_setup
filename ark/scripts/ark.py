#!/usr/bin/env python3
"""Ark — network-mode and credential CLI (entry point shim)."""

from __future__ import annotations

import sys

sys.path.insert(0, "{{ .Env.ARK_DATA_PATH }}/scripts")
from ark.main import main

sys.exit(main())
