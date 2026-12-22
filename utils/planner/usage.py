"""AI request log: daily limits, duplicate-request protection and usage reporting.

Each request to Anthropic is recorded in ``ai_usage`` *before* it is sent (status ``pending``, inside a
write-locked transaction that also checks the daily limit and that no other request of the same user is in
flight) and completed afterwards with the outcome and Anthropic's token counts. Only metadata is stored -
never prompts or responses - and nothing here touches workout records.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Optional

from utils import database as db

FINAL_STATUSES = ("success", "invalid_response", "refused", "truncated", "rate_limited", "timeout", "auth_error",
                  "billing", "model_error", "bad_request", "unavailable", "error")


class LimitReached(Exception):
    pass


class RequestInFlight(Exception):
    pass


def _utc(t: Optional[datetime] = None) -> str:
    return (t or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def requests_today(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM ai_usage WHERE user_id = ? AND local_date = ?",
                        (db.uid(conn), db.today_local().isoformat())).fetchone()[0]


def start_request(conn, model: str, daily_limit: int, stale_after: float) -> int:
    """Reserve a request for this user, or raise ``LimitReached`` / ``RequestInFlight``. Atomic, so repeated
    clicks, reruns or a second browser tab can't send two requests at once or exceed the limit."""
    user, now = db.uid(conn), datetime.now(timezone.utc)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        # A request that never finished (e.g. the server stopped mid-request) stops blocking after a while.
        conn.execute("UPDATE ai_usage SET status = 'error', finished_at = ? WHERE user_id = ? AND status = 'pending' "
                     "AND requested_at < ?", (_utc(now), user, _utc(now - timedelta(seconds=stale_after))))
        if conn.execute("SELECT 1 FROM ai_usage WHERE user_id = ? AND status = 'pending'", (user,)).fetchone():
            raise RequestInFlight()
        if requests_today(conn) >= daily_limit:
            raise LimitReached()
        return conn.execute("INSERT INTO ai_usage(user_id, requested_at, local_date, model, status) "
                            "VALUES (?, ?, ?, ?, 'pending')",
                            (user, _utc(now), db.today_local().isoformat(), model)).lastrowid


def finish_request(conn, request_id: int, status: str, model: Optional[str] = None, usage=None) -> None:
    """Record the outcome and whatever token counts Anthropic returned (missing counts stay empty)."""
    assert status in FINAL_STATUSES, status
    get = (lambda name: getattr(usage, name, None)) if usage is not None else (lambda name: None)
    with conn:
        conn.execute(
            """UPDATE ai_usage SET status = ?, model = COALESCE(?, model), input_tokens = ?, output_tokens = ?,
                   cache_creation_tokens = ?, cache_read_tokens = ?, finished_at = ?
               WHERE id = ? AND user_id = ?""",
            (status, model, get("input_tokens"), get("output_tokens"), get("cache_creation_input_tokens"),
             get("cache_read_input_tokens"), _utc(), request_id, db.uid(conn)))


# --- administrator reports ----------------------------------------------------------------------------------------

def estimate_cost(row: dict, pricing: dict) -> Optional[float]:
    """Dollars for one usage row from administrator-entered prices ($ per million tokens), or None when that
    model has no input/output price configured. No prices are built in, so none can go stale."""
    prices = pricing.get(row["model"]) or {}
    if "input" not in prices or "output" not in prices:
        return None
    tokens = {"input": row["input_tokens"], "output": row["output_tokens"],
              "cache_write": row["cache_creation_tokens"], "cache_read": row["cache_read_tokens"]}
    rate = {**prices, "cache_write": prices.get("cache_write", prices["input"]),
            "cache_read": prices.get("cache_read", prices["input"])}
    return sum((tokens[k] or 0) * rate[k] for k in tokens) / 1_000_000


def report(conn, pricing: dict, days: int = 14) -> dict:
    """Administrator only: totals, per user, per day (last ``days``) and per month, with estimated costs
    where prices are configured (``cost_complete`` False when some usage has no price)."""
    db.require_admin(conn)
    rows = [dict(r) for r in conn.execute(
        """SELECT u.username, a.* FROM ai_usage a JOIN users u ON u.id = a.user_id ORDER BY a.requested_at""")]
    cutoff = (db.today_local() - timedelta(days=days - 1)).isoformat()

    def bucket():
        return {"requests": 0, "succeeded": 0, "input_tokens": 0, "output_tokens": 0, "cache_creation_tokens": 0,
                "cache_read_tokens": 0, "cost": 0.0, "cost_complete": True}

    total, by_user, by_day, by_month = bucket(), defaultdict(bucket), defaultdict(bucket), defaultdict(bucket)
    for r in rows:
        cost = estimate_cost(r, pricing)
        targets = [total, by_user[r["username"]], by_month[r["local_date"][:7]]]
        if r["local_date"] >= cutoff:
            targets.append(by_day[r["local_date"]])
        for b in targets:
            b["requests"] += 1
            b["succeeded"] += r["status"] == "success"
            for k in ("input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens"):
                b[k] += r[k] or 0
            if cost is None:
                b["cost_complete"] = b["cost_complete"] and not (r["input_tokens"] or r["output_tokens"])
            else:
                b["cost"] += cost
    return {"total": total, "by_user": dict(by_user), "by_day": dict(sorted(by_day.items(), reverse=True)),
            "by_month": dict(sorted(by_month.items(), reverse=True))}
