"""Accounts and sign-in: administrator-managed accounts, Argon2id passwords, sessions, throttling.

Security decisions (see README "Accounts and security"):
* Passwords are hashed with Argon2id through argon2-cffi (library defaults, RFC 9106 profile) and rehashed
  on sign-in when those parameters change. Plaintext passwords are never stored or logged.
* A session is a random 256-bit token (``secrets``). The browser keeps the token; the database keeps only its
  SHA-256 digest, so a copy of the database can't be used to sign in. Sessions expire after
  ``TRACKER_SESSION_DAYS`` (default 14) and after ``TRACKER_SESSION_IDLE_DAYS`` without use (default 7),
  end on sign-out, and all other sessions end when the password changes.
* Repeated failures are throttled per username and per client address. Unknown usernames take as long to
  reject as wrong passwords, and both get the same message.
* There is no registration. The single administrator creates every account (``create_user``, which needs an
  administrator connection and always makes a regular user), edits, resets passwords and disables accounts.
  Nothing in the app grants the administrator role; the database allows at most one administrator.
* The administrator account itself is set up on the server with ``python manage.py init-admin`` (``init_admin``):
  it takes over the data recorded before accounts existed, or updates the existing administrator. App launches
  never touch credentials.
* Disabled accounts can't sign in and their sessions end; their records are kept.
* ``TRACKER_AUTH=off`` (environment or Streamlit secrets) turns sign-in off: everyone who opens the app is the
  administrator (``open_access_admin``). For a private, single-person setup only - see README.

Times here are UTC ISO strings so expiry comparisons are exact. All SQL is parameterized.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from utils import database as db

HASHER = PasswordHasher()  # Argon2id
SESSION_DAYS = int(os.environ.get("TRACKER_SESSION_DAYS", "14"))
IDLE_DAYS = int(os.environ.get("TRACKER_SESSION_IDLE_DAYS", "7"))
LOCKOUT_MINUTES = 15
MAX_FAILURES_PER_USER = 5
MAX_FAILURES_PER_IP = 20
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
PASSWORD_LENGTH = (10, 128)
GENERIC_FAILURE = "Invalid username or password."
DEFAULT_ADMIN = ("andressoto", "Andres")  # username and display name init-admin uses unless told otherwise
_dummy_hash: Optional[str] = None


class AuthError(Exception):
    """A sign-in, account or password problem with a message safe to show the user."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def digest(secret: str) -> str:
    """SHA-256 of a high-entropy random session token (what the database stores)."""
    return hashlib.sha256(secret.encode()).hexdigest()


# --- validation ---------------------------------------------------------------------------------------------------

def check_username(username: str) -> str:
    username = (username or "").strip()
    if not USERNAME_RE.fullmatch(username):
        raise AuthError("Usernames are 3–32 characters: letters, digits, '.', '_' or '-'.")
    return username


def check_display_name(name: str) -> str:
    name = " ".join((name or "").split())
    if not 1 <= len(name) <= 40 or any(ord(c) < 32 for c in name):
        raise AuthError("Display names are 1–40 characters.")
    return name


def check_password(password: str, username: str = "") -> str:
    lo, hi = PASSWORD_LENGTH
    if not isinstance(password, str) or not lo <= len(password) <= hi:
        raise AuthError(f"Passwords are {lo}–{hi} characters.")
    if username and password.lower() == username.lower():
        raise AuthError("Choose a password that isn't your username.")
    return password


def hash_password(password: str) -> str:
    return HASHER.hash(password)


def _verify(stored: Optional[str], password: str) -> bool:
    """Check a password; with no stored hash, still spend the same work so timing reveals nothing."""
    global _dummy_hash
    if stored is None:
        _dummy_hash = _dummy_hash or HASHER.hash(secrets.token_hex(16))
        stored = _dummy_hash
        password = password + "\0"  # never matches
    try:
        return HASHER.verify(stored, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


# --- accounts -----------------------------------------------------------------------------------------------------

def public_user(row) -> dict:
    return {"id": row["id"], "username": row["username"], "display_name": row["display_name"],
            "is_admin": bool(row["is_admin"])}


def _check_new_account(conn, username: str, display_name: str, password: str, user_id: Optional[int] = None):
    username = check_username(username)
    display_name = check_display_name(display_name)
    check_password(password, username)
    if conn.execute("SELECT 1 FROM users WHERE username = ? AND id IS NOT ?", (username, user_id)).fetchone():
        raise AuthError("That username is taken.")
    return username, display_name


def _insert_user(conn, username: str, display_name: str, password_hash: str, is_admin: bool) -> int:
    """Insert an active account with its own starting data (the caller holds the transaction)."""
    user_id = conn.execute(
        "INSERT INTO users(username, display_name, password_hash, is_admin, status, created_at, password_changed_at) "
        "VALUES (?, ?, ?, ?, 'active', ?, ?)",
        (username, display_name, password_hash, int(is_admin), db.now_iso(), db.now_iso())).lastrowid
    db.initialize_account(conn, user_id)
    return user_id


def create_user(conn, username: str, display_name: str, password: str) -> int:
    """Administrator only: create a regular user with independent preferences, equipment settings, a copy of
    the default routines, and no history. Usernames are unique regardless of case."""
    db.require_admin(conn)
    username, display_name = _check_new_account(conn, username, display_name, password)
    password_hash = hash_password(password)  # slow work outside the write lock
    with conn:
        return _insert_user(conn, username, display_name, password_hash, is_admin=False)


def list_users(conn) -> list[dict]:
    """Administrator only: every account (never password hashes)."""
    db.require_admin(conn)
    rows = conn.execute("""SELECT id, username, display_name, is_admin, status, created_at, last_login_at
                           FROM users WHERE status != 'unclaimed' ORDER BY is_admin DESC, username COLLATE NOCASE""")
    return [dict(r) for r in rows]


def _managed_user(conn, user_id: int):
    db.require_admin(conn)
    row = conn.execute("SELECT * FROM users WHERE id = ? AND status != 'unclaimed'", (user_id,)).fetchone()
    if row is None:
        raise AuthError("No such account.")
    return row


def update_user(conn, user_id: int, username: str, display_name: str) -> None:
    """Administrator only: change an account's username and display name (never its role)."""
    row = _managed_user(conn, user_id)
    username = check_username(username)
    display_name = check_display_name(display_name)
    if conn.execute("SELECT 1 FROM users WHERE username = ? AND id != ?", (username, row["id"])).fetchone():
        raise AuthError("That username is taken.")
    with conn:
        conn.execute("UPDATE users SET username = ?, display_name = ? WHERE id = ?", (username, display_name, user_id))


def reset_password(conn, user_id: int, password: str) -> None:
    """Administrator only: set a new password (passwords are never shown or retrieved). Ends the account's
    sessions."""
    _managed_user(conn, user_id)
    set_password(conn, user_id, password)


def set_account_active(conn, user_id: int, active: bool) -> None:
    """Administrator only: disable (no sign-in, sessions ended, records kept) or reactivate an account. The
    administrator account can't be disabled."""
    row = _managed_user(conn, user_id)
    if row["is_admin"] and not active:
        raise AuthError("The administrator account can't be disabled.")
    with conn:
        conn.execute("UPDATE users SET status = ? WHERE id = ?", ("active" if active else "disabled", user_id))
        if not active:
            conn.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user_id,))


def get_user(conn, user_id: int) -> Optional[dict]:
    row = conn.execute("SELECT * FROM users WHERE id = ? AND status = 'active'", (user_id,)).fetchone()
    return public_user(row) if row else None


def user_count(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM users WHERE status = 'active'").fetchone()[0]


def unclaimed_owner(conn) -> Optional[int]:
    row = conn.execute("SELECT id FROM users WHERE status = 'unclaimed' ORDER BY id LIMIT 1").fetchone()
    return row["id"] if row else None


def init_admin(conn, username: str, display_name: str, password: str) -> tuple[int, str]:
    """Set up the administrator account (server-side, ``manage.py init-admin``). Returns (user ID, what happened).

    * An account with this username exists: it is updated (display name, password, active administrator).
    * Otherwise the data recorded before accounts existed (the unclaimed owner) becomes this account, or the
      existing administrator is renamed to it, so there is still exactly one administrator.
    * Otherwise (a new installation) the administrator is created, with the default routines.
    Running it again updates the same account; it never creates a second one or touches anyone's records.
    """
    username, display_name = check_username(username), check_display_name(display_name)
    check_password(password, username)
    password_hash = hash_password(password)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        named = conn.execute("SELECT id, is_admin FROM users WHERE username = ?", (username,)).fetchone()
        admin = conn.execute("SELECT id FROM users WHERE is_admin = 1 ORDER BY status = 'unclaimed', id").fetchone()
        owner = unclaimed_owner(conn)
        if named:
            target, action = named["id"], "updated"
            if not named["is_admin"] and admin is not None:
                raise AuthError("Another account is the administrator; there can be only one.")
        elif owner is not None:
            target, action = owner, "took over the existing data"
        elif admin is not None:
            target, action = admin["id"], "renamed the existing administrator"
        else:
            return _insert_user(conn, username, display_name, password_hash, is_admin=True), "created"
        conn.execute("UPDATE users SET username = ?, display_name = ?, password_hash = ?, is_admin = 1, "
                     "status = 'active', password_changed_at = ? WHERE id = ?",
                     (username, display_name, password_hash, db.now_iso(), target))
        conn.execute("DELETE FROM auth_sessions WHERE user_id = ?", (target,))
    return target, action


def open_access_admin(conn) -> dict:
    """The administrator everyone is signed in as while sign-in is off (TRACKER_AUTH=off). Reuses the existing
    administrator, password untouched. A database without one (e.g. a fresh deployment) gets one, taking over
    data recorded before accounts if there is any, with a random password nobody knows - so turning sign-in
    back on never leaves a guessable account (set a real one with manage.py reset-password)."""
    row = conn.execute("SELECT * FROM users WHERE is_admin = 1 AND status = 'active'").fetchone()
    if row:
        return public_user(row)
    user_id, _ = init_admin(conn, *DEFAULT_ADMIN, secrets.token_urlsafe(32))
    return get_user(conn, user_id)


def set_password(conn, user_id: int, password: str) -> None:
    """Set a new password and end the account's sessions (``reset_password`` from the app, or manage.py)."""
    row = conn.execute("SELECT username FROM users WHERE id = ? AND status != 'unclaimed'", (user_id,)).fetchone()
    if row is None:
        raise AuthError("No such account.")
    check_password(password, row["username"])
    with conn:
        conn.execute("UPDATE users SET password_hash = ?, password_changed_at = ? WHERE id = ?",
                     (hash_password(password), db.now_iso(), user_id))
        conn.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user_id,))


def update_display_name(conn, user_id: int, display_name: str) -> str:
    display_name = check_display_name(display_name)
    with conn:
        conn.execute("UPDATE users SET display_name = ? WHERE id = ? AND status = 'active'", (display_name, user_id))
    return display_name


def change_password(conn, user_id: int, current: str, new: str, keep_token: Optional[str] = None) -> None:
    """Change your own password after checking the current one; every other session of the account is ended."""
    row = conn.execute("SELECT * FROM users WHERE id = ? AND status = 'active'", (user_id,)).fetchone()
    if row is None or not _verify(row["password_hash"], current):
        raise AuthError("The current password is not correct.")
    check_password(new, row["username"])
    with conn:
        conn.execute("UPDATE users SET password_hash = ?, password_changed_at = ? WHERE id = ?",
                     (hash_password(new), db.now_iso(), user_id))
        conn.execute("DELETE FROM auth_sessions WHERE user_id = ? AND token_hash != ?",
                     (user_id, digest(keep_token) if keep_token else ""))


# --- sign-in and sessions -----------------------------------------------------------------------------------------

def _failures(conn, column: str, value: str, since: str) -> int:
    return conn.execute(f"""SELECT COUNT(*) FROM login_attempts WHERE {column} = ? AND success = 0
                            AND attempted_at > ? AND attempted_at > COALESCE(
                              (SELECT MAX(attempted_at) FROM login_attempts WHERE {column} = ? AND success = 1), '')""",
                        (value, since, value)).fetchone()[0]


def _record_attempt(conn, username: str, ip: Optional[str], success: bool) -> None:
    with conn:
        conn.execute("INSERT INTO login_attempts(username, ip, attempted_at, success) VALUES (?, ?, ?, ?)",
                     (username[:64], ip, _iso(utcnow()), int(success)))
        conn.execute("DELETE FROM login_attempts WHERE attempted_at < ?", (_iso(utcnow() - timedelta(days=1)),))


def authenticate(conn, username: str, password: str, ip: Optional[str] = None) -> dict:
    """Check credentials, with throttling. Returns the public user; raises AuthError otherwise."""
    username = (username or "").strip()
    since = _iso(utcnow() - timedelta(minutes=LOCKOUT_MINUTES))
    if _failures(conn, "username", username, since) >= MAX_FAILURES_PER_USER or \
            (ip and _failures(conn, "ip", ip, since) >= MAX_FAILURES_PER_IP):
        raise AuthError(f"Too many failed attempts. Try again in {LOCKOUT_MINUTES} minutes.")
    row = conn.execute("SELECT * FROM users WHERE username = ? AND status = 'active'", (username,)).fetchone()
    if not _verify(row["password_hash"] if row else None, password or ""):
        _record_attempt(conn, username, ip, False)
        raise AuthError(GENERIC_FAILURE)
    _record_attempt(conn, username, ip, True)
    with conn:
        conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (db.now_iso(), row["id"]))
    if HASHER.check_needs_rehash(row["password_hash"]):
        with conn:
            conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(password), row["id"]))
    return public_user(row)


def create_session(conn, user_id: int) -> str:
    """Start a session and return its token (for the browser cookie). Only the digest is stored."""
    token = secrets.token_urlsafe(32)
    now = utcnow()
    with conn:
        conn.execute("INSERT INTO auth_sessions(user_id, token_hash, created_at, expires_at, last_seen_at) "
                     "VALUES (?, ?, ?, ?, ?)",
                     (user_id, digest(token), _iso(now), _iso(now + timedelta(days=SESSION_DAYS)), _iso(now)))
        conn.execute("DELETE FROM auth_sessions WHERE expires_at < ?", (_iso(now),))
    return token


def validate_session(conn, token: Optional[str]) -> Optional[dict]:
    """The signed-in user for a session token, or None if it is unknown, expired, idle too long, or the
    account is no longer active. Refreshes the idle clock at most hourly (no write on every page load)."""
    if not isinstance(token, str) or not token or len(token) > 256:
        return None
    now = utcnow()
    row = conn.execute("""SELECT s.id AS session_id, s.expires_at, s.last_seen_at, u.*
                          FROM auth_sessions s JOIN users u ON u.id = s.user_id
                          WHERE s.token_hash = ? AND u.status = 'active'""", (digest(token),)).fetchone()
    if row is None:
        return None
    last_seen = datetime.strptime(row["last_seen_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    if row["expires_at"] <= _iso(now) or now - last_seen > timedelta(days=IDLE_DAYS):
        end_session(conn, token)
        return None
    if now - last_seen > timedelta(hours=1):
        with conn:
            conn.execute("UPDATE auth_sessions SET last_seen_at = ? WHERE id = ?", (_iso(now), row["session_id"]))
    return public_user(row)


def end_session(conn, token: Optional[str]) -> None:
    if token:
        with conn:
            conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (digest(token),))
