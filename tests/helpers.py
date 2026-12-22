from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

from streamlit.testing.v1 import AppTest

from utils import auth
from utils import database as db

ROOT = Path(__file__).resolve().parent.parent
USER = 1  # the test account every fresh test database starts with (tests/conftest.py)
PASSWORD = "correct horse battery"

# A fixed point safely in the past so no test date is ever "in the future".
D0 = db.today_local() - timedelta(days=120)


def day(n: int):
    return D0 + timedelta(days=n)


def ex_id(conn, name: str) -> int:
    return conn.execute("SELECT id FROM exercises WHERE name = ?", (name,)).fetchone()["id"]


def routine_id(conn, name: str) -> int:
    """One of the connection user's routines, by name."""
    return conn.execute("SELECT id FROM routines WHERE name = ? AND user_id = ?",
                        (name, db.uid(conn))).fetchone()["id"]


def log(conn, when, exercise_id: int, weights, reps: int = 10, routine=None, complete: bool = True) -> int:
    """Create a session on ``when`` with one exercise and the given set weights."""
    sid = db.create_session(conn, when, routine)
    db.save_session(conn, sid, when, "", [{
        "exercise_id": exercise_id, "target_sets": len(weights),
        "sets": [{"weight": w, "reps": reps} for w in weights],
    }], complete=complete)
    return sid


def start_routine(conn, when, name: str, count: int = db.MAX_EXERCISES) -> int:
    """Start a session from a routine, choosing its first ``count`` resistance exercises (plus any cardio or
    mobility), as the Workout start screen requires for routines over the exercise limit."""
    rid = routine_id(conn, name)
    items = db.get_routine_exercises(conn, rid)
    lifts = [i["id"] for i in items if i["tracking_type"] != "duration"][:count]
    keep = set(lifts) | {i["id"] for i in items if i["tracking_type"] == "duration"}
    return db.create_session(conn, when, rid, item_ids=[i["id"] for i in items if i["id"] in keep])


def app_test(page: str, user_id: int = USER, db_path=None) -> AppTest:
    """An AppTest for ``page`` signed in as ``user_id`` through a real session (as after signing in)."""
    with db.connect(db_path) as conn:
        token = auth.create_session(conn, user_id)
        user = auth.get_user(conn, user_id)
    at = AppTest.from_file(str(ROOT / page), default_timeout=30)
    at.session_state["auth"] = {**user, "token": token}
    return at


@contextmanager
def single_user_data(path):
    """Write data the way a release before accounts stored it (no owner), using today's API: a temporary
    account does the writing, then its rows are left ownerless and the account removed."""
    with db.connect(path) as conn, conn:
        temp = conn.execute("INSERT INTO users(username, display_name, password_hash, is_admin, status, created_at) "
                            "VALUES ('legacy-writer', 'Legacy', ?, 1, 'active', ?)",
                            (auth.hash_password(PASSWORD), db.now_iso())).lastrowid
    with db.connect(path, user_id=temp) as conn:
        yield conn
        with conn:
            for table in ("routines", "workout_sessions", "bodyweight_logs"):
                conn.execute(f"UPDATE {table} SET user_id = NULL WHERE user_id = ?", (temp,))
            # Back then settings lived on the exercises themselves and plates in app_meta.
            for col in db.USER_FIELDS:
                conn.execute(f"""UPDATE exercises SET {col} = COALESCE((SELECT us.{col} FROM user_exercise_settings us
                                 WHERE us.exercise_id = exercises.id AND us.user_id = ?), {col})""", (temp,))
            plates = conn.execute("SELECT plate_denominations FROM user_preferences WHERE user_id = ?",
                                  (temp,)).fetchone()
            if plates and plates[0]:
                conn.execute("INSERT OR REPLACE INTO app_meta(key, value) VALUES ('plate_denominations', ?)",
                             (plates[0],))
            conn.execute("DELETE FROM user_exercise_settings WHERE user_id = ?", (temp,))
            conn.execute("DELETE FROM user_preferences WHERE user_id = ?", (temp,))
            conn.execute("DELETE FROM users WHERE id = ?", (temp,))


def claim(path, username: str = "andressoto", display: str = "Andres") -> int:
    """Set up the administrator of a migrated database as ``manage.py init-admin`` does (it takes over the
    unclaimed owner's data); returns its ID. Running it again keeps the same account."""
    with db.connect(path) as conn:
        named = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
        if named:
            return named["id"]
        return auth.init_admin(conn, username, display, PASSWORD)[0]
