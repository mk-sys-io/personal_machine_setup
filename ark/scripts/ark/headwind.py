"""Headwind MDM admin credential (decisions 2, 11, 14).

`ark enable` randomizes the panel admin password, writes the salted hash into
`users.password`, rotates `authToken` (a SQL-only password change leaves live
JWTs valid), and casks the plaintext under the same TLE as the root password.
`ark disable` uses the casked plaintext as a verification oracle before it
resets the row to `4587`: `hash(plaintext) == users.password` is checked first
and a mismatch fails closed.

The hash must be byte-identical to Headwind's
`PasswordUtil.getHashFromMd5` -> `CryptoUtil.getSHA1String`:

    SHA1( uppercase(MD5(password)) + "5YdSYHyg2U" )

uppercased, 40 hex chars. The salt is a global constant upstream (there is no
`users.salt` column); `lib/63-mdm-server.py:95-96` carries the same pair and is
the reference this module copies. `users.password` is `varchar(40)` and stores
the digest only.

Everything here is root-only: the database is reached over the local unix
socket as the `postgres` superuser, and `ark` elevates externally.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import subprocess

from ark import ArkError

# ── Headwind integration constants ────────────────────────────────────────────

ADMIN_LOGIN = "admin"
DATABASE = "hmdm"

# Rendered from config.txt at deploy (ARK_RENDER_PATHS includes /opt/ark); the
# native cluster listens on PG_NATIVE_PORT, not the client default 5432.
PG_PORT = int("{{ .Env.PG_NATIVE_PORT }}")

# Copied from lib/63-mdm-server.py:95-96. Upstream keeps the salt in
# PasswordUtil as a constant, so it is not stored per row.
PASS_SALT = "5YdSYHyg2U"
SEED_MD5 = "21232F297A57A5A743894A0E4A801FC3"  # md5("admin"), uppercased

PASSWORD_RE = re.compile(r"^[A-Za-z0-9_-]{16,}$")
# Recovery values such as `4587`; looser than PASSWORD_RE for generated
# credentials, still restricted to the charset the password field accepts.
RESET_PASSWORD_RE = re.compile(r"^[A-Za-z0-9_-]{4,}$")
HASH_RE = re.compile(r"^[0-9A-F]{40}$")
TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")
# The seed row stores the raw 32-char MD5; a rotated row stores the 40-char
# salted SHA-1. Anything else is corrupt state, not a credential.
STORED_RE = re.compile(r"^[0-9A-Fa-f]{32,40}$")


class HeadwindError(ArkError):
    """Fatal Headwind credential failure with a user-facing message."""


# ── Hashing and token ─────────────────────────────────────────────────────────


def hash_password(password: str) -> str:
    """The stored form of `password` (40 uppercase hex chars)."""
    md5 = hashlib.md5(password.encode("utf-8")).hexdigest().upper()
    return hashlib.sha1((md5 + PASS_SALT).encode("utf-8")).hexdigest().upper()


def rotate_authtoken() -> str:
    """A fresh 32-hex bearer token (the column is varchar(40))."""
    return secrets.token_hex(16)


# ── Database access ───────────────────────────────────────────────────────────


def _psql(sql: str = "", timeout: int = 15, stdin: str | None = None) -> str:
    """Run one statement as postgres over the local socket; return stdout.

    When `stdin` is given, the SQL is fed via stdin (`psql -f -`) so
    secret-bearing statements (password hashes, auth tokens) never appear
    in argv; `ON_ERROR_STOP=1` preserves fail-on-error behaviour for the
    script path. Otherwise `sql` is passed via `-c` as before.
    """
    base_argv = [
        "sudo",
        "-n",
        "-u",
        "postgres",
        "psql",
        "-X",
        "-p",
        str(PG_PORT),
        "-d",
        DATABASE,
    ]
    if stdin is not None:
        argv = [*base_argv, "-q", "-tA", "-v", "ON_ERROR_STOP=1", "-f", "-"]
        input_data: str | None = stdin
    else:
        argv = [*base_argv, "-tAc", sql]
        input_data = None
    try:
        p = subprocess.run(
            argv,
            input=input_data,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except OSError as e:
        raise HeadwindError(f"cannot run psql: {e}") from None
    except subprocess.TimeoutExpired:
        raise HeadwindError(f"psql timed out after {timeout}s") from None
    if p.returncode != 0:
        detail = (p.stderr or p.stdout).strip() or f"rc={p.returncode}"
        raise HeadwindError(f"psql failed: {detail}")
    return p.stdout.strip()


def psql_rows(sql: str = "", stdin: str | None = None) -> list[str]:
    return [line for line in _psql(sql, stdin=stdin).splitlines() if line.strip()]


def admin_schema_findings() -> list[str]:
    """Missing `users` columns the credential write needs, in write order.

    Read-only: queries `information_schema.columns` for the `users` table
    and returns the column names among `password`/`authToken` (the names
    `set_admin_password` writes) that are absent. Empty = schema ready.
    The comparison is case-insensitive: Postgres stores unquoted
    identifiers lowercase, so Headwind's column is `authtoken`.
    """
    present = {
        name.lower()
        for name in psql_rows(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name='users'"
        )
    }
    return [
        column for column in ("password", "authToken") if column.lower() not in present
    ]


def _stored_hash() -> str:
    stored = _psql(f"SELECT password FROM users WHERE login='{ADMIN_LOGIN}'")
    if not stored:
        raise HeadwindError(
            f"no '{ADMIN_LOGIN}' row in users — the Headwind database is not "
            "initialized (run the installer, then converge)"
        )
    if not STORED_RE.fullmatch(stored):
        raise HeadwindError(
            f"unexpected users.password format for '{ADMIN_LOGIN}' "
            f"(length {len(stored)}) — refusing to compare"
        )
    return stored


# ── Credential lifecycle ──────────────────────────────────────────────────────


def _write_password(password: str, *, rotate: bool = True) -> None:
    """Hash `password` and UPDATE the admin row (no input validation).

    `passwordReset`/`passwordResetToken` are cleared in the same statement:
    the seed script sets the flag true (`install/sql/hmdm_init.en.sql:6`), and
    a forced reset at the next login would desync the panel password from the
    cask, making `ark disable`'s verification oracle fail closed.
    """
    new_hash = hash_password(password)
    if not HASH_RE.fullmatch(new_hash):
        raise HeadwindError(f"internal: computed hash {new_hash!r} is not 40 hex")

    fields = [
        f"password='{new_hash}'",
        "passwordReset=false",
        "passwordResetToken=NULL",
    ]
    if rotate:
        token = rotate_authtoken()
        if not TOKEN_RE.fullmatch(token):
            raise HeadwindError(f"internal: authtoken {token!r} is not 32 hex")
        fields.insert(1, f"authToken='{token}'")

    sql = (
        f"UPDATE users SET {', '.join(fields)} "
        f"WHERE login='{ADMIN_LOGIN}' RETURNING login;"
    )
    rows = psql_rows(stdin=sql)
    # Tolerate a trailing psql command tag (`UPDATE 1`) if a non-quiet psql
    # emits it after the RETURNING row; the row set itself must still be
    # exactly the one admin login.
    if rows and re.fullmatch(r"UPDATE \d+", rows[-1]):
        rows.pop()
    if rows != [ADMIN_LOGIN]:
        raise HeadwindError(
            f"admin row not updated (psql returned {rows!r}) — expected exactly "
            f"one row with login='{ADMIN_LOGIN}'"
        )


def set_admin_password(password: str, *, rotate: bool = True) -> None:
    """Write the salted hash (and a fresh bearer token) for the admin row.

    `passwordReset`/`passwordResetToken` are cleared in the same statement:
    the seed script sets the flag true (`install/sql/hmdm_init.en.sql:6`), and
    a forced reset at the next login would desync the panel password from the
    cask, making `ark disable`'s verification oracle fail closed.
    """
    if not PASSWORD_RE.fullmatch(password):
        raise HeadwindError(
            "admin password must be at least 16 characters from [A-Za-z0-9_-]"
        )
    _write_password(password, rotate=rotate)


def reset_admin_password(password: str, *, rotate: bool = True) -> None:
    """Reset the admin row to `password`, allowing recovery values.

    Same write as `set_admin_password` but validated against
    `RESET_PASSWORD_RE`, so short recovery values such as `4587` are accepted;
    `PASSWORD_RE` stays reserved for generated credentials.
    """
    if not RESET_PASSWORD_RE.fullmatch(password):
        raise HeadwindError(
            "admin password must be at least 4 characters from [A-Za-z0-9_-]"
        )
    _write_password(password, rotate=rotate)


def is_admin_password(password: str) -> bool:
    """True when `password` hashes to the stored `users.password`.

    `HeadwindError` (DB failure, corrupt hash) propagates; only a real
    mismatch returns False.
    """
    stored = _stored_hash()
    return hmac.compare_digest(stored.upper(), hash_password(password))


def verify_admin_password(password: str) -> None:
    """Raise unless `password` hashes to the stored `users.password`."""
    if not is_admin_password(password):
        raise HeadwindError(
            "admin password verification failed (users.password mismatch)"
        )


def admin_is_default() -> bool:
    """True while the row still carries the seeded 'admin' credential."""
    stored = _stored_hash().upper()
    return stored in (hash_password("admin"), SEED_MD5)
