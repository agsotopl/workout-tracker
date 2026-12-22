"""AI Workout Planner configuration and access.

* The Anthropic API key comes only from the ``ANTHROPIC_API_KEY`` environment variable or Streamlit secrets. It
  is never stored in SQLite, shown in the app, logged, or sent to the browser. Without it the planner is off;
  everything else in the app works as usual.
* Model, max tokens, timeout and the daily request limit start from ``ANTHROPIC_MODEL``,
  ``ANTHROPIC_MAX_TOKENS`` and ``ANTHROPIC_TIMEOUT`` (or built-in defaults) and can be changed by the
  administrator in the app (stored in ``app_meta``), which takes precedence.
* The administrator may always use the planner; anyone else only when granted (``ai_access``). Only the
  administrator can change settings or access.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Optional

from utils import database as db

# A current Claude Sonnet model as the recommended default; switch to Haiku or Opus in the AI Settings page.
DEFAULT_MODEL = "claude-sonnet-5-5"
KNOWN_MODELS = {
    "claude-sonnet-5-5": "Claude Sonnet 5.5 (recommended)",
    "claude-haiku-5-5": "Claude Haiku 5.5 (fastest, lowest cost)",
    "claude-opus-5-5": "Claude Opus 5.5 (most capable Opus)",
}
# Models that accept server-side refusal fallbacks (``fallbacks: "default"``); others are called without it.
FALLBACK_MODELS = {"claude-sonnet-5-5", "claude-opus-5-5", "claude-opus-5", "claude-fable-5-1"}
DEFAULT_MAX_TOKENS = 16000
DEFAULT_TIMEOUT = 120.0  # seconds per attempt
DEFAULT_DAILY_LIMIT = 5
MAX_RETRIES = 2  # the SDK retries rate limits, overload, 5xx, timeouts and connection errors with backoff
RANGES = {"max_tokens": (1024, 64000), "timeout": (10.0, 600.0), "daily_limit": (0, 100)}
META = "ai:"


def secret(name: str) -> Optional[str]:
    """An environment variable, else a Streamlit secret of the same name (None if neither is set)."""
    value = os.environ.get(name)
    if value:
        return value
    try:
        import streamlit as st
        value = st.secrets.get(name)
    except Exception:  # no secrets file, or not running in Streamlit
        return None
    return str(value) if value else None


def api_key() -> Optional[str]:
    return secret("ANTHROPIC_API_KEY")


@dataclass
class Settings:
    enabled: bool = True
    model: str = DEFAULT_MODEL
    max_tokens: int = DEFAULT_MAX_TOKENS
    timeout: float = DEFAULT_TIMEOUT
    daily_limit: int = DEFAULT_DAILY_LIMIT
    pricing: dict = field(default_factory=dict)  # {model: {"input", "output", "cache_write", "cache_read"} $/MTok}


def _number(raw, cast, default):
    try:
        return cast(raw) if raw not in (None, "") else default
    except (TypeError, ValueError):
        return default


def load_settings(conn) -> Settings:
    """Current settings: what the administrator saved, else the environment/secrets, else defaults."""
    meta = {r[0][len(META):]: r[1] for r in conn.execute("SELECT key, value FROM app_meta WHERE key LIKE ?",
                                                         (META + "%",))}
    try:
        pricing = json.loads(meta.get("pricing") or "{}")
    except json.JSONDecodeError:
        pricing = {}
    return Settings(
        enabled=meta.get("enabled", "1") == "1",
        model=meta.get("model") or secret("ANTHROPIC_MODEL") or DEFAULT_MODEL,
        max_tokens=_number(meta.get("max_tokens") or secret("ANTHROPIC_MAX_TOKENS"), int, DEFAULT_MAX_TOKENS),
        timeout=_number(meta.get("timeout") or secret("ANTHROPIC_TIMEOUT"), float, DEFAULT_TIMEOUT),
        daily_limit=_number(meta.get("daily_limit"), int, DEFAULT_DAILY_LIMIT),
        pricing=pricing if isinstance(pricing, dict) else {},
    )


def save_settings(conn, **values) -> None:
    """Administrator only: save planner settings (enabled, model, max_tokens, timeout, daily_limit, pricing)."""
    db.require_admin(conn)
    rows = {}
    for key, value in values.items():
        if key == "enabled":
            rows[key] = "1" if value else "0"
        elif key == "model":
            model = str(value or "").strip()
            if not model or len(model) > 100 or any(c.isspace() for c in model):
                raise ValueError("Enter a model ID, e.g. claude-sonnet-5-5.")
            rows[key] = model
        elif key in RANGES:
            lo, hi = RANGES[key]
            number = float(value) if key == "timeout" else int(value)
            if not lo <= number <= hi:
                raise ValueError(f"{key.replace('_', ' ').capitalize()} must be between {lo:g} and {hi:g}.")
            rows[key] = str(number)
        elif key == "pricing":
            rows[key] = json.dumps(_clean_pricing(value), sort_keys=True)
        else:
            raise ValueError(f"Unknown setting: {key}")
    with conn:
        conn.executemany("INSERT OR REPLACE INTO app_meta(key, value) VALUES (?, ?)",
                         [(META + k, v) for k, v in rows.items()])


def _clean_pricing(pricing: dict) -> dict:
    out = {}
    for model, prices in (pricing or {}).items():
        kept = {k: float(v) for k, v in (prices or {}).items()
                if k in ("input", "output", "cache_write", "cache_read") and v not in (None, "") and float(v) >= 0}
        if kept:
            out[str(model)] = kept
    return out


def has_access(conn) -> bool:
    """The administrator always; anyone else once granted."""
    user = db.uid(conn)
    if getattr(conn, "is_admin", False):
        return True
    return bool(conn.execute("SELECT 1 FROM ai_access WHERE user_id = ?", (user,)).fetchone())


def set_access(conn, user_id: int, allowed: bool) -> None:
    """Administrator only: grant or remove another user's access to the planner."""
    db.require_admin(conn)
    with conn:
        if allowed:
            conn.execute("INSERT OR IGNORE INTO ai_access(user_id, granted_at) VALUES (?, ?)", (user_id, db.now_iso()))
        else:
            conn.execute("DELETE FROM ai_access WHERE user_id = ?", (user_id,))


def granted_users(conn) -> set[int]:
    db.require_admin(conn)
    return {r[0] for r in conn.execute("SELECT user_id FROM ai_access")}


def availability(conn) -> tuple[bool, str]:
    """Whether this user can generate workouts now, and why not. Reasons mentioning configuration are meant
    for the administrator; regular users get a plain message (see the planner page)."""
    if not has_access(conn):
        return False, "no_access"
    if not api_key():
        return False, "no_key"
    if not load_settings(conn).enabled:
        return False, "disabled"
    return True, "ok"
