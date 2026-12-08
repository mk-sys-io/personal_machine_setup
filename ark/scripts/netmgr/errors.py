"""Leaf exceptions, importable without the heavy blocklist subpackage.

Kept out of ``blocklist._config`` so ``netmgr --help`` and ``netmgr namespace
run`` never pay for the polars import that ``blocklist/__init__.py`` pulls in.
"""

from __future__ import annotations


class BlocklistError(Exception):
    """Raised when a blocklist operation fails."""
