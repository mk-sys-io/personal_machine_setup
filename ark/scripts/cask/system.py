#!/usr/bin/python3
"""System cask operations — credential lifecycle, decryption, prereq checks.

Non-interactive infrastructure for ``ark enable``/``ark disable``. Calls the
shared core recipe (``cask_lib.cask_credentials_file``) with a preparation
hook that generates and sets the root password and, when the caller supplies
one, records the already-applied Headwind admin password. The plaintext file
is written before encryption and shredded by the recipe.

``decrypt_credentials`` is the read side: ``ark disable`` decrypts the cask
after the TLE gate and uses ``mdm_admin_password`` as a verification oracle
before it resets the admin row (decision 11).

This module is a library, not a CLI entrypoint — it has no ``__main__`` block
and no argument parsing. The caller supplies the tle binary and duration and
runs ``netmgr.guards.check_prereqs()`` once at the boundary; this module
creates the credential file itself.
"""

from __future__ import annotations

import os
import secrets
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from functools import partial

import opslog
from netmgr import guards

from cask import CaskError, lib

# ── Root password lifecycle ─────────────────────────────────────────────────


def generate_root_password() -> str:
    r = subprocess.run(
        ["openssl", "rand", "-base64", "48"],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    password = r.stdout.strip()
    if not password:
        raise CaskError("Failed to generate random password (openssl failed)")
    return password


def generate_admin_password() -> str:
    """32 chars from [A-Za-z0-9_-]; matches headwind's password validator."""
    return secrets.token_urlsafe(24)


def set_root_password(password: str) -> None:
    r = subprocess.run(
        ["chpasswd"],
        input=f"root:{password}",
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if r.returncode != 0:
        raise CaskError(f"Failed to change root password: {r.stderr.strip()}")


def verify_root_password(_password: str) -> None:
    with open("/etc/shadow") as f:
        for line in f:
            if line.startswith("root:"):
                pw_hash = line.strip().split(":")[1]
                break
        else:
            raise CaskError(
                "Root account not found in /etc/shadow.\n"
                + "       This should never happen — system may be corrupt."
            )
    if not pw_hash or pw_hash in ("!", "*", "!*"):
        raise CaskError(
            "Root account is locked or has no password hash.\n"
            + "       Run 'passwd root' immediately to set a working password."
        )


def update_cred_file(path: str, values: Mapping[str, str]) -> None:
    """Merge key/value credentials into the plaintext file atomically."""
    if not values:
        raise CaskError("Refusing to write an empty credential set")
    for key, value in values.items():
        if not key or "=" in key or "\n" in key:
            raise CaskError(f"Refusing invalid credential key {key!r}")
        if not value or "\n" in value:
            raise CaskError(f"Refusing to write an empty or multi-line {key}")
    lines: list[str] = []
    if os.path.isfile(path):
        with open(path) as f:
            lines = f.readlines()
    prefixes = tuple(f"{key}=" for key in values)
    lines = [line for line in lines if not line.startswith(prefixes)]
    lines.extend(f"{key}={value}\n" for key, value in values.items())
    # mkstemp: a unique name (no stale ".tmp" collision) created 0600.
    fd, tmp = tempfile.mkstemp(prefix=".system.credentials.", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w") as f:
            f.writelines(lines)
        os.rename(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    os.chown(path, lib.MIKE_UID, lib.MIKE_GID)


def _credential_lifecycle(admin_password: str | None) -> None:
    """Generate, set, and verify the root password, then persist both values.

    `admin_password` was already applied to the database by the caller; it is
    written beside the root password only so disable has a verification
    oracle. None keeps the pre-Phase-8 root-only cask.
    """
    password = generate_root_password()
    opslog.register_secret(password)
    set_root_password(password)
    verify_root_password(password)
    values = {"root_password": password}
    if admin_password is not None:
        opslog.register_secret(admin_password)
        values["mdm_admin_password"] = admin_password
    cred_path = os.path.join(lib.CASK_WORK_DIR, "system.credentials")
    update_cred_file(cred_path, values)


# ── Decryption ──────────────────────────────────────────────────────────────


def decrypt_credentials(cask_path: str) -> dict[str, str]:
    """Decrypt `cask_path` and return its key/value credential map.

    The plaintext lives in a 0700 directory under the root-only cask dir and
    is shredded before returning, on success and on failure. Used by
    ``ark disable`` after ``_tle_gate`` has already proven the timer elapsed.
    """
    if not os.path.isfile(cask_path):
        raise CaskError(f"cask file not found: {cask_path}")
    tle_bin = guards.find_tle()
    tmpdir = tempfile.mkdtemp(prefix="decrypt_", dir=lib.CASK_DIR)
    tmp_out = os.path.join(tmpdir, "credentials")
    try:
        os.chmod(tmpdir, 0o700)
        try:
            r = subprocess.run(
                [tle_bin, "-d", "-o", tmp_out, cask_path],
                capture_output=True,
                text=True,
                timeout=int("{{ .Env.TLE_TIMEOUT }}"),
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise CaskError(
                "Decryption timed out after {{ .Env.TLE_TIMEOUT }} seconds"
            ) from None
        if r.returncode != 0:
            stderr_msg = r.stderr.strip() if r.stderr.strip() else "(no stderr)"
            raise CaskError(f"Decryption failed (exit {r.returncode}): {stderr_msg}")
        if not os.path.isfile(tmp_out) or os.path.getsize(tmp_out) == 0:
            raise CaskError("Decryption produced empty output — file may be corrupt")
        os.chmod(tmp_out, 0o600)
        values: dict[str, str] = {}
        with open(tmp_out) as f:
            for lineno, raw in enumerate(f, 1):
                line = raw.strip()
                if not line:
                    continue
                key, sep, value = line.partition("=")
                if not sep or not key or not value:
                    raise CaskError(f"{cask_path}: malformed credential line {lineno}")
                if key in values:
                    raise CaskError(f"{cask_path}: duplicate key {key!r}")
                values[key] = value
        return values
    finally:
        # Never leave plaintext behind; a shred failure must not mask the
        # original error.
        try:
            lib.shred_file(tmp_out)
        except CaskError as e:
            opslog.warn(f"could not shred decrypted credentials: {e}")
        shutil.rmtree(tmpdir, ignore_errors=True)


# ── System cask wrapper ─────────────────────────────────────────────────────


def cask_credentials(
    tle_bin: str, duration: str, *, admin_password: str | None = None
) -> None:
    """Cask system credentials with the root-password lifecycle.

    Non-interactive thin wrapper over cask_lib.cask_credentials_file.
    No gates or prompts inside — the caller supplies tle_bin and duration
    after running netmgr.guards.check_prereqs once at the boundary.
    `admin_password`, when given, was already applied to the database and is
    added to the plaintext for disable's verification oracle.
    """
    cred_path = os.path.join(lib.CASK_WORK_DIR, "system.credentials")
    cask_path = os.path.join(lib.CASK_DIR, "system.cask")
    lib.cask_credentials_file(
        tle_bin,
        cred_path,
        cask_path,
        duration,
        before_encrypt=partial(_credential_lifecycle, admin_password),
    )
