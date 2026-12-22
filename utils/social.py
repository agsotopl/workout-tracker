"""Friends, sharing, and comparing best sets (workout cards and Leaderboards).

Privacy rules, enforced here rather than in the pages:
* Friendships are mutual: one row per pair, accepted only by the person who received the request.
* You see a friend's records only while you are friends and that friend shares (user_preferences.
  share_performance, off by default). Nobody else's records are ever returned.
* Only best sets are exposed: display name, exercise, weight, reps and date of one real completed set.
  Notes, workouts, routines and settings are never shared.

Comparisons (``best_sets``):
* Same exercise ID only, from completed workouts, set rows that were actually logged (skipped exercises,
  paused, discarded and empty workouts don't count; the active workout is never in the database).
* Weight and reps always come from the same set: the heaviest set, then the most reps at that weight.
* Weights are compared as each person logs them, so a result counts only when both people use the same
  weight convention for the exercise: loading type (plates vs stack/dumbbells) and volume multiplier (e.g.
  per dumbbell vs both). Plate-loaded loads that include the machine's own resistance are normalized by
  subtracting it. Anything else is shown as not comparable, never ranked.
* Machines and cables differ between gyms, so their weights are nominal (as shown on each machine).
* Nothing here feeds progression: recommendations only ever read your own history.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Optional

from utils import database as db

SEARCH_LIMIT = 10


# --- friends ------------------------------------------------------------------------------------------------------

def search_users(conn, query: str) -> list[dict]:
    """Active accounts whose username starts with ``query`` (3+ characters), excluding you. Only public
    profile fields are returned."""
    me = db.uid(conn)
    query = (query or "").strip()
    if len(query) < 3:
        return []
    like = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    rows = conn.execute(
        """SELECT u.id, u.username, u.display_name,
                  (SELECT f.status FROM friendships f
                    WHERE (f.requester_id = :me AND f.addressee_id = u.id)
                       OR (f.requester_id = u.id AND f.addressee_id = :me)) AS friendship
           FROM users u WHERE u.status = 'active' AND u.id != :me AND u.username LIKE :like ESCAPE '\\'
           ORDER BY u.username COLLATE NOCASE LIMIT :limit""",
        {"me": me, "like": like, "limit": SEARCH_LIMIT}).fetchall()
    return [dict(r) for r in rows]


def send_request(conn, other_id: int) -> str:
    """Ask someone to be friends. If they already asked you, this accepts. Returns 'pending' or 'accepted'."""
    me = db.uid(conn)
    if other_id == me:
        raise ValueError("You can't add yourself.")
    if not conn.execute("SELECT 1 FROM users WHERE id = ? AND status = 'active'", (other_id,)).fetchone():
        raise ValueError("No such user.")
    with conn:
        existing = conn.execute(
            """SELECT * FROM friendships WHERE (requester_id = ? AND addressee_id = ?)
                                           OR (requester_id = ? AND addressee_id = ?)""",
            (me, other_id, other_id, me)).fetchone()
        if existing is None:
            conn.execute("INSERT INTO friendships(requester_id, addressee_id, status, created_at) "
                         "VALUES (?, ?, 'pending', ?)", (me, other_id, db.now_iso()))
            return "pending"
        if existing["status"] == "pending" and existing["addressee_id"] == me:
            conn.execute("UPDATE friendships SET status = 'accepted', responded_at = ? WHERE id = ?",
                         (db.now_iso(), existing["id"]))
            return "accepted"
        return existing["status"]


def respond(conn, request_id: int, accept: bool) -> None:
    """Accept or decline a request sent to you (nobody else can answer it)."""
    me = db.uid(conn)
    with conn:
        row = conn.execute("SELECT * FROM friendships WHERE id = ? AND addressee_id = ? AND status = 'pending'",
                           (request_id, me)).fetchone()
        if row is None:
            raise PermissionError("Friend request not found.")
        if accept:
            conn.execute("UPDATE friendships SET status = 'accepted', responded_at = ? WHERE id = ?",
                         (db.now_iso(), request_id))
        else:
            conn.execute("DELETE FROM friendships WHERE id = ?", (request_id,))


def cancel_request(conn, request_id: int) -> None:
    """Withdraw a request you sent that hasn't been answered."""
    with conn:
        conn.execute("DELETE FROM friendships WHERE id = ? AND requester_id = ? AND status = 'pending'",
                     (request_id, db.uid(conn)))


def remove_friend(conn, other_id: int) -> None:
    """End a friendship (either side can). Their records stop being visible to you, and yours to them."""
    me = db.uid(conn)
    with conn:
        conn.execute("""DELETE FROM friendships WHERE status = 'accepted'
                          AND ((requester_id = ? AND addressee_id = ?) OR (requester_id = ? AND addressee_id = ?))""",
                     (me, other_id, other_id, me))


def list_friends(conn) -> list[dict]:
    me = db.uid(conn)
    rows = conn.execute(
        """SELECT u.id, u.username, u.display_name, COALESCE(p.share_performance, 0) AS sharing
           FROM friendships f JOIN users u ON u.id = CASE WHEN f.requester_id = ? THEN f.addressee_id
                                                          ELSE f.requester_id END
           LEFT JOIN user_preferences p ON p.user_id = u.id
           WHERE f.status = 'accepted' AND ? IN (f.requester_id, f.addressee_id) AND u.status = 'active'
           ORDER BY u.display_name COLLATE NOCASE""", (me, me)).fetchall()
    return [dict(r) for r in rows]


def list_requests(conn) -> dict[str, list[dict]]:
    """Pending requests: 'incoming' (to you, answer them) and 'outgoing' (from you, waiting)."""
    me = db.uid(conn)
    out = {}
    for kind, mine, theirs in (("incoming", "addressee_id", "requester_id"), ("outgoing", "requester_id",
                                                                             "addressee_id")):
        rows = conn.execute(
            f"""SELECT f.id, u.id AS user_id, u.username, u.display_name, f.created_at
                FROM friendships f JOIN users u ON u.id = f.{theirs}
                WHERE f.{mine} = ? AND f.status = 'pending' AND u.status = 'active' ORDER BY f.id""",
            (me,)).fetchall()
        out[kind] = [dict(r) for r in rows]
    return out


def sharing_friend_ids(conn) -> list[int]:
    """Accepted friends who share their records with friends."""
    return [f["id"] for f in list_friends(conn) if f["sharing"]]


# --- comparing best sets ------------------------------------------------------------------------------------------

def best_sets(conn, exercise_ids, user_ids, since=None) -> dict[tuple[int, int], dict]:
    """Each person's best completed set per exercise: {(exercise_id, user_id): {weight, reps, date, ...}}.

    The best set is the heaviest (after normalization), then most reps at that weight, then earliest. Weight
    and reps come from that one set row. ``convention`` is (loading_type, weight_multiplier) under that
    person's settings, used to decide whether two results are comparable. One query for everything.
    Callers pass only user IDs they may see (see ``visible_user_ids``).
    """
    ex_ids = sorted({int(i) for i in exercise_ids})
    users = sorted({int(u) for u in user_ids})
    if not ex_ids or not users:
        return {}
    since_sql, params = "", [*users, *ex_ids]
    if since is not None:
        since_sql = "AND s.workout_date >= ?"
        params.append(db.to_date(since).isoformat())
    rows = conn.execute(
        f"""WITH sets AS (
              SELECT s.user_id, se.exercise_id, l.weight AS logged, l.reps, s.workout_date, l.id AS set_id,
                     COALESCE(us.loading_type, e.loading_type) AS loading_type,
                     COALESCE(us.weight_multiplier, e.weight_multiplier) AS multiplier,
                     CASE WHEN COALESCE(us.loading_type, e.loading_type) = 'plate_loaded'
                               AND COALESCE(us.include_base_resistance, e.include_base_resistance) = 1
                          THEN MAX(l.weight - COALESCE(us.base_resistance, e.base_resistance), 0)
                          ELSE l.weight END AS weight
              FROM set_logs l
              JOIN session_exercises se ON se.id = l.session_exercise_id
              JOIN workout_sessions s ON s.id = se.session_id
              JOIN exercises e ON e.id = se.exercise_id
              {db.settings_join(user="s.user_id")}
              WHERE s.status = 'completed' AND se.skipped = 0 AND e.tracking_type != 'duration'
                AND s.user_id IN ({", ".join("?" * len(users))})
                AND se.exercise_id IN ({", ".join("?" * len(ex_ids))}) {since_sql}),
            ranked AS (
              SELECT *, ROW_NUMBER() OVER (PARTITION BY user_id, exercise_id
                                           ORDER BY weight DESC, reps DESC, workout_date, set_id) AS place
              FROM sets)
            SELECT r.*, u.display_name, u.username FROM ranked r JOIN users u ON u.id = r.user_id
            WHERE r.place = 1""", params).fetchall()
    return {(r["exercise_id"], r["user_id"]): {
        "user_id": r["user_id"], "display_name": r["display_name"], "username": r["username"],
        "weight": float(r["weight"]), "logged": float(r["logged"]), "reps": int(r["reps"]),
        "date": r["workout_date"], "set_id": r["set_id"],
        "convention": (r["loading_type"], float(r["multiplier"]))} for r in rows}


def my_conventions(conn, exercise_ids) -> dict[int, tuple[str, float]]:
    """Your weight convention per exercise (loading type, volume multiplier), under your settings."""
    exercises = db.get_exercises_by_id(conn, exercise_ids)
    return {i: (e["loading_type"], float(e["weight_multiplier"])) for i, e in exercises.items()}


def visible_user_ids(conn) -> list[int]:
    """You, plus accepted friends who share: the only people whose records this account may see."""
    return [db.uid(conn), *sharing_friend_ids(conn)]


def _key(best: dict) -> tuple[float, int]:
    return best["weight"], best["reps"]


def friend_leaders(conn, exercise_ids) -> dict[int, dict]:
    """For workout cards: per exercise, the friend with the best comparable set, when it beats your own best
    (or when you have none yet). Exercises where no friend is ahead are left out."""
    me, friends = db.uid(conn), sharing_friend_ids(conn)
    if not friends:
        return {}
    exercise_ids = list(exercise_ids)
    bests = best_sets(conn, exercise_ids, [me, *friends])
    mine = my_conventions(conn, exercise_ids)
    out = {}
    for ex in set(exercise_ids):
        candidates = [b for (e, u), b in bests.items() if e == ex and u != me and b["convention"] == mine.get(ex)]
        if not candidates:
            continue
        leader = max(candidates, key=lambda b: (*_key(b), -b["user_id"]))
        own = bests.get((ex, me))
        if own is None or _key(leader) > _key(own):
            out[ex] = leader
    return out


def leaderboard(conn, exercise_id: int, days: Optional[int] = None) -> list[dict]:
    """You and your sharing friends, one row each: best set for the exercise in the period (all time, or the
    last ``days`` days). Ranked by weight, then reps; people whose weight convention differs from yours
    get no rank (``comparable`` False) and follow the ranked rows."""
    me = db.uid(conn)
    since = db.today_local() - timedelta(days=days - 1) if days else None
    bests = best_sets(conn, [exercise_id], visible_user_ids(conn), since)
    mine = my_conventions(conn, [exercise_id]).get(exercise_id)
    rows = [{**b, "me": b["user_id"] == me, "comparable": b["convention"] == mine} for b in bests.values()]
    ranked = sorted((r for r in rows if r["comparable"]), key=lambda r: (-r["weight"], -r["reps"], r["date"]))
    for place, r in enumerate(ranked, start=1):
        r["rank"] = place
    others = sorted((r for r in rows if not r["comparable"]), key=lambda r: r["display_name"].lower())
    for r in others:
        r["rank"] = None
    return ranked + others
