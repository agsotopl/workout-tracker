"""Accounts, per-user data isolation, friends, sharing, competitive comparisons and leaderboards.

Three accounts on a temporary database, each with its own history, paused workout, routines and equipment
settings: Andrés (``USER``, administrator), Marcos and Sofía.
"""
import sqlite3
import threading
from datetime import timedelta
from pathlib import Path

import pytest

from utils import analytics, auth, editor, social
from utils import database as db
from utils.progression import recommend
from utils.ui import safe

from conftest import make_user, use_previous_release
from helpers import PASSWORD, USER, app_test, claim, day, ex_id, log, routine_id, single_user_data

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def trio(db_path):
    """Marcos and Sofía join Andrés (USER). Distinct histories, paused workouts and settings."""
    ids = {"andres": USER, "marcos": make_user(db_path, "marcos", "Marcos", admin=False),
           "sofia": make_user(db_path, "sofia", "Sofía", admin=False)}
    loads = {"andres": [65, 65], "marcos": [75, 70], "sofia": [40]}
    for name, user in ids.items():
        with db.connect(db_path, user_id=user) as conn:
            incline = ex_id(conn, "Incline Dumbbell Press")
            log(conn, day(0), incline, loads[name], reps=10)
            model = editor.new_model(conn, routine_id(conn, "Legs"), day(1))
            model["exercises"][2]["rows"][0].update(weight=200 + user, reps=8)
            editor.pause(conn, model)
            db.log_bodyweight(conn, day(1), 150 + user)
    with db.connect(db_path, user_id=ids["marcos"]) as conn:  # Marcos' gym: 10 lb cable row steps
        db.save_exercise_settings(conn, ex_id(conn, "Seated Cable Row"), {"weight_increment": 10})
        db.set_exercise_available(conn, ex_id(conn, "Leg Press"), False)
    return ids


def submit_form(at, *values):
    """Fill a form's text fields in order and submit it (form values are sent together with the click)."""
    for field, value in zip(at.text_input, values):
        field.input(value)
    at.button[0].click().run()
    assert not at.exception, [e.message for e in at.exception]


def as_user(db_path, user_id):
    return db.connect(db_path, user_id=user_id)


def befriend(db_path, a, b, share_a=True, share_b=True):
    with as_user(db_path, a) as conn:
        social.send_request(conn, b)
        db.set_preferences(conn, share_performance=int(share_a))
    with as_user(db_path, b) as conn:
        request = social.list_requests(conn)["incoming"][0]["id"]
        social.respond(conn, request, True)
        db.set_preferences(conn, share_performance=int(share_b))


# --- accounts -----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("username,display,password,message", [
    ("ab", "A", PASSWORD, "Usernames"), ("bad name", "A", PASSWORD, "Usernames"), ("ok_name", "", PASSWORD, "Display"),
    ("ok_name", "A", "short", "Passwords"), ("ok_name", "A", "ok_name", "Passwords"),
    ("longpassword", "A", "LongPassword", "isn't your username")])
def test_account_validation(db_path, username, display, password, message):
    with as_user(db_path, USER) as admin, pytest.raises(auth.AuthError, match=message):
        auth.create_user(admin, username, display, password)


def test_passwords_are_stored_only_as_argon2id_hashes(db_path):
    with db.connect(db_path) as conn:
        stored = conn.execute("SELECT password_hash FROM users WHERE id = ?", (USER,)).fetchone()[0]
        assert stored.startswith("$argon2id$") and PASSWORD not in stored
        user = auth.authenticate(conn, "tester", PASSWORD)
        token = auth.create_session(conn, user["id"])
    raw = Path(db_path).read_bytes() + (Path(str(db_path) + "-wal").read_bytes()
                                        if Path(str(db_path) + "-wal").exists() else b"")
    assert PASSWORD.encode() not in raw and token.encode() not in raw  # neither password nor token on disk


def test_sign_in_and_invalid_credentials(db_path):
    with db.connect(db_path) as conn:
        assert auth.authenticate(conn, "Tester", PASSWORD)["id"] == USER  # username is case-insensitive
        for user, password in (("tester", "wrong password!"), ("nobody", PASSWORD), ("tester", "")):
            with pytest.raises(auth.AuthError) as exc:
                auth.authenticate(conn, user, password)
            assert str(exc.value) == auth.GENERIC_FAILURE  # same answer for unknown users and bad passwords


def test_repeated_failures_are_throttled(db_path):
    other = make_user(db_path, "other", "Other", admin=False)
    with db.connect(db_path) as conn:
        for _ in range(auth.MAX_FAILURES_PER_USER):
            with pytest.raises(auth.AuthError, match="Invalid"):
                auth.authenticate(conn, "tester", "wrong password!", "10.0.0.1")
        with pytest.raises(auth.AuthError, match="Too many"):
            auth.authenticate(conn, "tester", PASSWORD, "10.0.0.2")  # even the right password, for a while
        assert auth.authenticate(conn, "other", PASSWORD, "10.0.0.1")["id"] == other  # other accounts unaffected
        for n in range(auth.MAX_FAILURES_PER_IP):
            with pytest.raises(auth.AuthError):
                auth.authenticate(conn, f"guess{n}", "x" * 12, "10.9.9.9")
        with pytest.raises(auth.AuthError, match="Too many"):
            auth.authenticate(conn, "other", PASSWORD, "10.9.9.9")  # that address is slowed down too


def test_sessions_digest_expiry_idle_and_sign_out(db_path, monkeypatch):
    with db.connect(db_path) as conn:
        token = auth.create_session(conn, USER)
        assert conn.execute("SELECT token_hash FROM auth_sessions").fetchone()[0] == auth.digest(token)
        assert auth.validate_session(conn, token)["id"] == USER
        assert auth.validate_session(conn, token + "x") is None and auth.validate_session(conn, None) is None
        start = auth.utcnow()
        monkeypatch.setattr(auth, "utcnow", lambda: start + timedelta(days=auth.IDLE_DAYS, hours=1))
        assert auth.validate_session(conn, token) is None  # idle too long: ended
        monkeypatch.setattr(auth, "utcnow", lambda: start)
        token = auth.create_session(conn, USER)
        for days in range(0, auth.SESSION_DAYS, 3):  # used every few days, but not past its lifetime
            monkeypatch.setattr(auth, "utcnow", lambda d=days: start + timedelta(days=d))
            assert auth.validate_session(conn, token)
        monkeypatch.setattr(auth, "utcnow", lambda: start + timedelta(days=auth.SESSION_DAYS, minutes=1))
        assert auth.validate_session(conn, token) is None
        monkeypatch.setattr(auth, "utcnow", lambda: start)
        token = auth.create_session(conn, USER)
        auth.end_session(conn, token)
        assert auth.validate_session(conn, token) is None


def test_password_change_ends_other_sessions(db_path):
    with db.connect(db_path) as conn:
        here, elsewhere = auth.create_session(conn, USER), auth.create_session(conn, USER)
        with pytest.raises(auth.AuthError, match="current password"):
            auth.change_password(conn, USER, "not it at all", "a brand new password", here)
        auth.change_password(conn, USER, PASSWORD, "a brand new password", here)
        assert auth.validate_session(conn, here) and auth.validate_session(conn, elsewhere) is None
        assert auth.authenticate(conn, "tester", "a brand new password")
        with pytest.raises(auth.AuthError):
            auth.authenticate(conn, "tester", PASSWORD)


def test_inactive_or_unknown_accounts_cannot_act(db_path):
    with pytest.raises(PermissionError):
        db.connect(db_path, user_id=999).__enter__()
    with db.connect(db_path) as conn:  # no account: private data is out of reach
        for call in (lambda: db.list_sessions(conn), lambda: db.list_routines(conn), lambda: db.list_paused(conn),
                     lambda: analytics.sets_df(conn), lambda: recommend(conn, 1, day(0))):
            with pytest.raises(PermissionError):
                call()


def test_display_names_cannot_inject_markup():
    assert safe("<script>alert(1)</script>") == "&lt;script&gt;alert\\(1\\)&lt;/script&gt;"
    assert "[" not in safe("**x** [link](http://e)").replace("\\[", "")
    assert safe("Marcos") == "Marcos"


# --- existing data: migration and claiming ------------------------------------------------------------------------

def test_existing_data_belongs_to_an_unclaimed_owner_until_init_admin(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    with monkeypatch.context() as m:
        use_previous_release(m)  # single-user release
        db.init_db(path)
        with single_user_data(path) as conn:
            conn.execute("UPDATE routines SET user_id = ? WHERE user_id IS NULL", (conn.user_id,))
            conn.commit()
            log(conn, day(0), ex_id(conn, "Leg Press"), [270])
            model = editor.new_model(conn, None, day(1))
            model["exercises"].append(editor.new_entry(conn, ex_id(conn, "Leg Press"), day(1), None))
            model["exercises"][0]["rows"][0].update(weight=275, reps=6)
            editor.pause(conn, model)
            db.log_bodyweight(conn, day(0), 181)
            db.save_exercise_settings(conn, ex_id(conn, "Seated Calf Raise"), {"weight_increment": 2.5})
            db.set_plate_denominations(conn, [45, 25, 10, 5, 2.5])
    db.init_db(path)
    assert len(list((tmp_path / "backups").glob("pre-migration-*.db"))) == 1
    with db.connect(path) as conn:
        owner = auth.unclaimed_owner(conn)
        assert owner and auth.user_count(conn) == 0
        with pytest.raises(auth.AuthError):
            auth.authenticate(conn, db.OWNER_PLACEHOLDER, "")  # nobody can sign in as it
    me = claim(path)  # manage.py init-admin
    assert me == owner
    with db.connect(path, user_id=me) as conn:
        assert [s["set_count"] for s in db.list_sessions(conn)] == [1]
        assert [p["sets_logged"] for p in db.list_paused(conn)] == [1]
        assert [b["weight"] for b in db.list_bodyweight(conn)] == [181]
        mine = {r["name"] for r in db.list_routines(conn, include_archived=True)}
        assert {"Legs & Core (previous default)", "Legs", "Cardio & Mobility"} <= mine
        calf = ex_id(conn, "Seated Calf Raise")
        assert db.get_exercise(conn, calf)["weight_increment"] == 2.5
        assert db.get_plate_denominations(conn) == [45, 35, 25, 10, 5, 2.5]  # yours, plus the split's 35 lb
        assert {t["name"] for t in db.list_templates(conn)} >= {"Cardio & Mobility"}  # for new users to copy
        newcomer = auth.create_user(conn, "newbie", "Newbie", PASSWORD)
    with db.connect(path, user_id=newcomer) as conn:
        assert db.list_sessions(conn) == [] and db.list_paused(conn) == [] and db.list_bodyweight(conn) == []
        assert {r["name"] for r in db.list_routines(conn)} == {t["name"] for t in db.list_templates(conn)}
        # Settings recorded before accounts also remain the catalog's starting defaults: a copy, not shared.
        assert db.get_exercise(conn, calf)["weight_increment"] == 2.5
    with db.connect(path, user_id=me) as conn:
        db.save_exercise_settings(conn, calf, {"weight_increment": 5})
    with db.connect(path, user_id=newcomer) as conn:
        assert db.get_exercise(conn, calf)["weight_increment"] == 2.5  # the owner's change doesn't reach them
        db.save_exercise_settings(conn, calf, {"weight_increment": 10})
    with db.connect(path, user_id=me) as conn:
        assert db.get_exercise(conn, calf)["weight_increment"] == 5  # nor theirs the owner


# --- isolation ----------------------------------------------------------------------------------------------------

def test_each_user_sees_only_their_own_records(db_path, trio):
    for name, user in trio.items():
        with as_user(db_path, user) as conn:
            sessions = db.list_sessions(conn)
            assert len(sessions) == 1 and {s["user_id"] for s in sessions} == {user}
            assert [p["routine_name"] for p in db.list_paused(conn)] == ["Legs"]
            draft = editor.build_model(conn, db.list_paused(conn)[0]["id"])
            assert draft["exercises"][2]["rows"][0]["weight"] == 200 + user
            assert [b["weight"] for b in db.list_bodyweight(conn)] == [150 + user]
            assert {r["user_id"] for r in db.list_routines(conn, include_archived=True)} == {user}
            assert set(analytics.sets_df(conn)["session_id"]) == {sessions[0]["id"]}
            assert analytics.workout_frequency(conn, as_of=day(10))["sessions"].sum() == 1


def test_no_one_can_read_change_resume_or_delete_another_users_records(db_path, trio):
    with as_user(db_path, trio["marcos"]) as conn:
        theirs = db.list_sessions(conn)[0]["id"]
        their_draft = db.list_paused(conn)[0]["id"]
        their_routine = routine_id(conn, "Arms")
        their_weight = db.list_bodyweight(conn)[0]["id"]
    with as_user(db_path, trio["sofia"]) as conn:
        snapshot = {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")] for t in
                    ("workout_sessions", "session_exercises", "set_logs", "routines", "routine_exercises",
                     "bodyweight_logs")}
        assert db.get_session(conn, theirs) is None and db.get_draft_state(conn, their_draft) is None
        assert db.get_routine(conn, their_routine) is None and db.get_routine_exercises(conn, their_routine) == []
        payload = [{"exercise_id": ex_id(conn, "Leg Press"), "sets": [{"weight": 1, "reps": 1}]}]
        for attempt in (
                lambda: db.finish_workout(conn, theirs, day(2), "", payload),
                lambda: db.pause_workout(conn, their_draft, day(2), "", {"exercises": []}),
                lambda: db.save_session(conn, theirs, day(2), "", payload, complete=True),
                lambda: db.delete_session(conn, theirs),
                lambda: db.delete_session(conn, their_draft),
                lambda: db.save_routine(conn, their_routine, "Mine now", []),
                lambda: db.duplicate_routine(conn, their_routine),
                lambda: db.replace_routine_exercises(conn, their_routine, []),
                lambda: db.update_routine(conn, their_routine, "x", None, True),
                lambda: editor.build_model(conn, their_draft),
                lambda: db.create_session(conn, day(2), their_routine)):
            with pytest.raises((PermissionError, ValueError)):
                attempt()
        db.delete_routine(conn, their_routine)      # silently nothing: not yours
        db.delete_bodyweight(conn, their_weight)
        db.delete_empty_sessions(conn, [theirs, their_draft])
        assert {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")] for t in snapshot} == snapshot


def test_workout_model_of_one_user_cannot_be_saved_by_another(db_path, trio):
    with as_user(db_path, trio["marcos"]) as conn:
        model = editor.new_model(conn, routine_id(conn, "Arms"), day(2))
        model["exercises"][0]["rows"][0].update(weight=50, reps=10)
    with as_user(db_path, trio["sofia"]) as conn:
        for action in (editor.finish, editor.pause, editor.discard):
            with pytest.raises(PermissionError):
                action(conn, model)
        assert len(db.list_sessions(conn)) == 1


def test_equipment_settings_are_per_user(db_path, trio):
    row = lambda conn: db.get_exercise(conn, ex_id(conn, "Seated Cable Row"))  # noqa: E731
    with as_user(db_path, trio["marcos"]) as conn:
        assert row(conn)["weight_increment"] == 10
        assert not db.get_exercise(conn, ex_id(conn, "Leg Press"))["available"]
        assert "Leg Press" not in {e["name"] for e in db.list_exercises(conn, available=True)}
    for user in (trio["andres"], trio["sofia"]):
        with as_user(db_path, user) as conn:
            assert row(conn)["weight_increment"] == 15  # the catalog default, untouched
            assert db.get_exercise(conn, ex_id(conn, "Leg Press"))["available"]
    with db.connect(db_path) as conn:
        assert conn.execute("SELECT weight_increment FROM exercises WHERE name = 'Seated Cable Row'").fetchone()[0] == 15


def test_progression_is_independent(db_path, trio):
    with as_user(db_path, trio["marcos"]) as conn:
        e = ex_id(conn, "Seated Cable Row")
        for n in (0, 2, 4):
            log(conn, day(n), e, [100])
        assert recommend(conn, e, day(5)).recommended_load == 110  # his 10 lb step, his 3 sessions
    with as_user(db_path, trio["sofia"]) as conn:
        e = ex_id(conn, "Seated Cable Row")
        log(conn, day(0), e, [60])
        rec = recommend(conn, e, day(5))
        assert (rec.current_load, rec.status) == (60, "hold")  # her history only, never Marcos'


def test_routines_are_independent(db_path, trio):
    with as_user(db_path, trio["marcos"]) as conn:
        arms = routine_id(conn, "Arms")
        db.save_routine(conn, arms, "Arms", [{"exercise_id": ex_id(conn, "Barbell Curl"), "target_sets": 5}],
                        max_exercises=6)
        mine = db.save_routine(conn, None, "Push A", [])
    with as_user(db_path, trio["sofia"]) as conn:
        assert [i["name"] for i in db.get_routine_exercises(conn, routine_id(conn, "Arms"))][0] == "Cable T-Bar Curl"
        assert db.routine_limit(conn, routine_id(conn, "Arms")) == 4
        db.save_routine(conn, None, "Push A", [])  # the same name is fine for someone else
        assert db.routine_limit(conn, mine) == db.MAX_EXERCISES  # can't even read Marcos' limit
    with db.connect(db_path) as conn:
        template = conn.execute("SELECT id FROM routines WHERE user_id IS NULL AND name = 'Arms'").fetchone()[0]
    with as_user(db_path, trio["marcos"]) as conn:
        assert [i["name"] for i in db.get_routine_exercises(conn, template)][0] == "Cable T-Bar Curl"  # templates fixed
        with pytest.raises(PermissionError):
            db.save_routine(conn, template, "Arms", [])


def test_only_administrators_change_the_shared_catalog(db_path, trio):
    with as_user(db_path, trio["marcos"]) as conn:
        e = db.get_exercise(conn, ex_id(conn, "Leg Press"))
        fields = {k: e[k] for k in db.EXERCISE_FIELDS}
        for attempt in (lambda: db.create_exercise(conn, {**fields, "name": "Mine"}, e["primary_ids"]),
                        lambda: db.update_exercise(conn, e["id"], {**fields, "name": "Renamed"}, e["primary_ids"]),
                        lambda: db.set_exercise_active(conn, e["id"], False),
                        lambda: db.delete_exercise(conn, e["id"])):
            with pytest.raises(PermissionError):
                attempt()
        db.save_exercise_settings(conn, e["id"], {"weight_increment": 20, "name": "Ignored"})
        assert db.get_exercise(conn, e["id"])["name"] == "Leg Press"  # only personal fields are saved
    with as_user(db_path, USER) as conn:
        assert db.get_exercise(conn, e["id"])["weight_increment"] == 10  # Andrés' own setting unaffected


def test_new_users_start_with_their_own_copy_of_the_default_split(db_path):
    newbie = make_user(db_path, "newbie", "Newbie", admin=False)
    with as_user(db_path, newbie) as conn:
        assert db.list_sessions(conn) == [] and db.list_paused(conn) == []
        names = [r["name"] for r in db.list_routines(conn)]
        assert names == [t["name"] for t in db.list_templates(conn)]
        assert names[:5] == ["Chest & Back (Machines)", "Arms", "Shoulders", "Chest & Back (Dumbbells)", "Legs"]
        db.copy_default_split(conn)  # copying again adds numbered copies, never overwrites
        assert "Legs 2" in {r["name"] for r in db.list_routines(conn)}


def test_concurrent_users_finishing_workouts(db_path, trio):
    """Several people saving at once (WAL + busy timeout): every workout is stored, nothing is lost."""
    errors = []

    def finish_many(user):
        try:
            for n in range(8):
                with as_user(db_path, user) as conn:
                    model = editor.new_model(conn, routine_id(conn, "Arms"), day(10 + n))
                    model["exercises"][0]["rows"][0].update(weight=40 + n, reps=10)
                    editor.finish(conn, model)
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(repr(exc))

    threads = [threading.Thread(target=finish_many, args=(u,)) for u in trio.values()]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    for user in trio.values():
        with as_user(db_path, user) as conn:
            assert len(db.list_sessions(conn)) == 1 + 8
    with db.connect(db_path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


# --- friends and sharing ------------------------------------------------------------------------------------------

def test_friend_requests(db_path, trio):
    a, m, s = trio["andres"], trio["marcos"], trio["sofia"]
    with as_user(db_path, a) as conn:
        assert [u["username"] for u in social.search_users(conn, "mar")] == ["marcos"]
        assert social.search_users(conn, "ma") == [] and social.search_users(conn, "tes") == []  # 3+ chars, not you
        with pytest.raises(ValueError):
            social.send_request(conn, a)
        assert social.send_request(conn, m) == "pending"
        assert social.send_request(conn, m) == "pending"  # no duplicate
        request = social.list_requests(conn)["outgoing"][0]["id"]
        with pytest.raises(PermissionError):
            social.respond(conn, request, True)  # can't accept your own request
    with db.connect(db_path) as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO friendships(requester_id, addressee_id, created_at) VALUES (?, ?, 'x')", (m, a))
    with db.connect(db_path) as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO friendships(requester_id, addressee_id, created_at) VALUES (?, ?, 'x')", (a, a))
    with as_user(db_path, s) as conn, pytest.raises(PermissionError):
        social.respond(conn, request, True)  # nor can a third person
    with as_user(db_path, m) as conn:
        assert [r["username"] for r in social.list_requests(conn)["incoming"]] == ["tester"]
        social.respond(conn, request, True)
        assert [f["username"] for f in social.list_friends(conn)] == ["tester"]
        social.send_request(conn, s)
    with as_user(db_path, s) as conn:
        social.respond(conn, social.list_requests(conn)["incoming"][0]["id"], False)  # declined
        assert social.list_friends(conn) == []
        assert social.send_request(conn, m) == "pending"
    with as_user(db_path, m) as conn:
        assert social.send_request(conn, s) == "accepted"  # asking back accepts
        social.remove_friend(conn, s)
        assert [f["username"] for f in social.list_friends(conn)] == ["tester"]
    with as_user(db_path, a) as conn:
        social.send_request(conn, s)
        social.cancel_request(conn, social.list_requests(conn)["outgoing"][0]["id"])
        assert social.list_requests(conn)["outgoing"] == []


def test_records_visible_only_to_friends_who_share(db_path, trio):
    a, m, s = trio["andres"], trio["marcos"], trio["sofia"]
    incline = lambda c: ex_id(c, "Incline Dumbbell Press")  # noqa: E731
    with as_user(db_path, a) as conn:
        assert [r["display_name"] for r in social.leaderboard(conn, incline(conn))] == ["Tester"]  # strangers: no
    befriend(db_path, a, m, share_b=False)
    with as_user(db_path, a) as conn:
        assert social.visible_user_ids(conn) == [a]  # friends, but Marcos doesn't share
        assert social.best_sets(conn, [incline(conn)], social.visible_user_ids(conn)).keys() == {(incline(conn), a)}
    with as_user(db_path, m) as conn:
        db.set_preferences(conn, share_performance=1)
    with as_user(db_path, a) as conn:
        assert {r["display_name"] for r in social.leaderboard(conn, incline(conn))} == {"Tester", "Marcos"}
    with as_user(db_path, s) as conn:  # Sofía isn't Marcos' friend: still nothing of his
        assert {r["display_name"] for r in social.leaderboard(conn, incline(conn))} == {"Sofía"}
    with as_user(db_path, m) as conn:
        social.remove_friend(conn, a)
    with as_user(db_path, a) as conn:
        assert {r["display_name"] for r in social.leaderboard(conn, incline(conn))} == {"Tester"}


# --- competitive comparisons --------------------------------------------------------------------------------------

def test_best_set_keeps_weight_and_reps_from_the_same_set(db_path, trio):
    a, m = trio["andres"], trio["marcos"]
    befriend(db_path, a, m)
    with as_user(db_path, m) as conn:
        e = ex_id(conn, "Seated Dumbbell Shoulder Press")
        db.finish_workout(conn, None, day(3), "", [{"exercise_id": e, "sets": [
            {"weight": 60, "reps": 12}, {"weight": 70, "reps": 5}, {"weight": 65, "reps": 9}]}])
    with as_user(db_path, a) as conn:
        best = social.best_sets(conn, [e], [m])[(e, m)]
        assert (best["weight"], best["reps"]) == (70, 5)  # never 70 × 12
        with db.connect(db_path) as raw:
            row = raw.execute("SELECT weight, reps FROM set_logs WHERE id = ?", (best["set_id"],)).fetchone()
        assert (row[0], row[1]) == (70, 5)  # an actual recorded set


def test_friend_line_only_when_a_friend_is_ahead(db_path, trio):
    a, m, s = trio["andres"], trio["marcos"], trio["sofia"]
    befriend(db_path, a, m)
    befriend(db_path, a, s)
    with as_user(db_path, a) as conn:
        incline, row = ex_id(conn, "Incline Dumbbell Press"), ex_id(conn, "Single-Arm Dumbbell Row")
        leaders = social.friend_leaders(conn, [incline, row])
        assert (leaders[incline]["display_name"], leaders[incline]["weight"], leaders[incline]["reps"]) == \
            ("Marcos", 75, 10)  # 75 × 10 beats my 65 × 10; Sofía's 40 doesn't
        assert row not in leaders  # nobody has done it
    with as_user(db_path, s) as conn:  # a tie on weight goes to the most reps
        db.finish_workout(conn, None, day(4), "", [{"exercise_id": incline, "sets": [{"weight": 75, "reps": 11}]}])
    with as_user(db_path, a) as conn:
        assert social.friend_leaders(conn, [incline])[incline]["display_name"] == "Sofía"
        log(conn, day(5), incline, [80], reps=6)  # I'm now ahead: no line
        assert social.friend_leaders(conn, [incline]) == {}
    newbie = make_user(db_path, "newbie", "Newbie", admin=False)
    befriend(db_path, newbie, m)
    with as_user(db_path, newbie) as conn:  # no record of my own: the leading friend as a reference
        assert social.friend_leaders(conn, [incline])[incline]["display_name"] == "Marcos"


def test_only_compatible_weight_conventions_are_compared(db_path, trio):
    a, m, s = trio["andres"], trio["marcos"], trio["sofia"]
    befriend(db_path, a, m)
    befriend(db_path, a, s)
    with as_user(db_path, m) as conn:  # Marcos logs both dumbbells together: 150 isn't comparable to per-dumbbell
        incline = ex_id(conn, "Incline Dumbbell Press")
        db.save_exercise_settings(conn, incline, {"weight_multiplier": 1})
        db.finish_workout(conn, None, day(5), "", [{"exercise_id": incline, "sets": [{"weight": 150, "reps": 8}]}])
    with as_user(db_path, a) as conn:
        assert social.friend_leaders(conn, [incline]) == {}  # Sofía's 40 is behind; Marcos isn't comparable
        board = {r["display_name"]: r for r in social.leaderboard(conn, incline)}
        assert board["Marcos"]["rank"] is None and not board["Marcos"]["comparable"]
        assert [r["display_name"] for r in social.leaderboard(conn, incline)][-1] == "Marcos"
        assert (board["Tester"]["rank"], board["Sofía"]["rank"]) == (1, 2)
    with as_user(db_path, s) as conn:  # Sofía's leg press counts the sled: compared without it
        press = ex_id(conn, "Leg Press")
        db.save_exercise_settings(conn, press, {"include_base_resistance": 1, "base_resistance": 50})
        db.finish_workout(conn, None, day(6), "", [{"exercise_id": press, "sets": [{"weight": 250, "reps": 10}]}])
    with as_user(db_path, m) as conn:  # Marcos' leg press is a selectorized stack: a different machine
        db.save_exercise_settings(conn, press, {"loading_type": "standard"})
        db.finish_workout(conn, None, day(6), "", [{"exercise_id": press, "sets": [{"weight": 400, "reps": 10}]}])
    with as_user(db_path, a) as conn:
        log(conn, day(6), press, [180])
        board = {r["display_name"]: r for r in social.leaderboard(conn, press)}
        assert board["Sofía"]["weight"] == 200 and board["Sofía"]["logged"] == 250 and board["Sofía"]["rank"] == 1
        assert board["Marcos"]["rank"] is None
        assert social.friend_leaders(conn, [press])[press]["display_name"] == "Sofía"


def test_leaderboard_counts_only_completed_sets_and_filters_by_period(db_path, trio):
    a, m = trio["andres"], trio["marcos"]
    befriend(db_path, a, m)
    today = db.today_local()
    with as_user(db_path, m) as conn:
        e = ex_id(conn, "EZ-Bar Curl")
        db.finish_workout(conn, None, today - timedelta(days=100), "", [{"exercise_id": e, "sets": [{"weight": 90, "reps": 8}]}])
        db.finish_workout(conn, None, today - timedelta(days=40), "", [{"exercise_id": e, "sets": [{"weight": 80, "reps": 8}]}])
        db.finish_workout(conn, None, today - timedelta(days=5), "", [{"exercise_id": e, "sets": [{"weight": 70, "reps": 9}]}])
        # Not counted: paused, skipped, discarded, and an active workout that only lives in memory.
        model = editor.new_model(conn, None, today)
        model["exercises"].append(editor.new_entry(conn, e, today, None))
        model["exercises"][0]["rows"][0].update(weight=200, reps=10)
        editor.pause(conn, model)
        sid = db.create_session(conn, today)
        db.save_session(conn, sid, today, "", [{"exercise_id": e, "skipped": True, "sets": [{"weight": 190, "reps": 5}]},
                                               {"exercise_id": ex_id(conn, "Leg Press"), "sets": [{"weight": 1, "reps": 1}]}],
                        complete=True)
        gone = db.finish_workout(conn, None, today, "", [{"exercise_id": e, "sets": [{"weight": 180, "reps": 5}]}])
        db.delete_session(conn, gone)
        active = editor.new_model(conn, None, today)
        active["exercises"].append(editor.new_entry(conn, e, today, None))
        active["exercises"][0]["rows"][0].update(weight=170, reps=5)
    with as_user(db_path, a) as conn:
        log(conn, today - timedelta(days=2), e, [75], reps=10)
        def board(days):
            return [(r["display_name"], r["weight"], r["reps"], r["rank"], r["me"])
                    for r in social.leaderboard(conn, e, days)]
        assert board(None) == [("Marcos", 90, 8, 1, False), ("Tester", 75, 10, 2, True)]
        assert board(90) == [("Marcos", 80, 8, 1, False), ("Tester", 75, 10, 2, True)]
        assert board(30) == [("Tester", 75, 10, 1, True), ("Marcos", 70, 9, 2, False)]


def test_friends_never_change_my_recommendations(db_path, trio):
    a, m = trio["andres"], trio["marcos"]
    with as_user(db_path, a) as conn:
        e = ex_id(conn, "Incline Dumbbell Press")
        before = recommend(conn, e, day(3))
    befriend(db_path, a, m)
    with as_user(db_path, m) as conn:
        db.finish_workout(conn, None, day(2), "", [{"exercise_id": e, "sets": [{"weight": 120, "reps": 10}]}])
    with as_user(db_path, a) as conn:
        assert recommend(conn, e, day(3)) == before


# --- pages --------------------------------------------------------------------------------------------------------

PAGES = ["views/workout.py", "views/history.py", "views/progress.py", "views/routines.py",
         "views/exercise_library.py", "views/settings.py", "views/friends.py", "views/leaderboards.py",
         "views/account.py", "views/logout.py"]


@pytest.mark.parametrize("page", PAGES)
def test_pages_refuse_signed_out_visitors(db_path, trio, page):
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(str(ROOT / page), default_timeout=30)
    at.run()
    assert not at.exception
    assert [t.value for t in at.title] == ["Hypertrophy Tracker"]  # the sign-in screen, in place of the page
    assert [b.label for b in at.button] == ["Sign in"] and at.text_input[0].label == "Username"
    shown = " ".join(m.value for m in at.markdown) + " ".join(t.value for t in at.title)
    for private in ("Incline Dumbbell Press", "Legs", "Marcos", "Sofía", "Tester"):
        assert private not in shown


def test_forged_or_expired_session_is_signed_out(db_path, trio):
    at = app_test("views/history.py")
    at.session_state["auth"] = {**at.session_state["auth"], "token": "forged"}
    at.run()
    assert [b.label for b in at.button] == ["Sign in"] and "auth" not in at.session_state


def test_sign_in_page_and_wrong_password(db_path, trio):
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=30)
    at.run()
    assert [t.value for t in at.title] == ["Hypertrophy Tracker"] and at.text_input[0].label == "Username"
    submit_form(at, "marcos", "wrong password")
    assert [e.value for e in at.error] == [auth.GENERIC_FAILURE]
    submit_form(at, "marcos", PASSWORD)
    assert not at.exception and any("Hi, Marcos" in c.value for c in at.caption)


def test_signing_out_with_an_active_workout_and_switching_accounts(db_path, trio):
    at = app_test("app.py", trio["marcos"])
    at.run()
    at.switch_page("views/workout.py").run()
    with as_user(db_path, trio["marcos"]) as conn:
        arms = routine_id(conn, "Arms")
    at.selectbox(key="start_routine").set_value(arms).run()
    next(b for b in at.button if b.label == "Start workout").click().run()
    uid = next(str(t.key)[2:-2] for t in at.text_input if str(t.key).startswith("w-"))
    at.text_input(key=f"w-{uid}-0").input("55").run()
    at.text_input(key=f"r-{uid}-0").input("9").run()
    at.switch_page("views/logout.py").run()
    assert any("still in progress" in w.value for w in at.warning)
    at.button(key="logout-cancel").click().run()  # cancel: the workout is still there
    assert at.session_state["wk"]["exercises"][0]["rows"][0]["weight"] == 55
    at.switch_page("views/logout.py").run()
    at.button(key="logout-pause").click().run()
    assert "wk" not in at.session_state and "auth" not in at.session_state
    with as_user(db_path, trio["marcos"]) as conn:
        assert [p["sets_logged"] for p in db.list_paused(conn) if p["routine_name"] == "Arms"] == [1]
    # Sofía signs in on the same browser session: nothing of Marcos' is there.
    at.run()
    submit_form(at, "sofia", PASSWORD)
    assert "wk" not in at.session_state and at.session_state["auth"]["username"] == "sofia"
    at.switch_page("views/workout.py").run()
    with as_user(db_path, trio["sofia"]) as conn:
        hers = {p["id"] for p in db.list_paused(conn)}
    shown = {int(str(b.key).split("-")[1]) for b in at.button if str(b.key).startswith("resume-")}
    assert shown == hers  # only her own paused workout; Marcos' just-paused one is not offered


def test_state_left_by_another_account_is_dropped(db_path, trio):
    with as_user(db_path, trio["marcos"]) as conn:
        model = editor.new_model(conn, routine_id(conn, "Arms"), day(2))
    at = app_test("views/workout.py", trio["sofia"])
    at.session_state["wk"] = model  # Marcos' workout in Sofía's session
    at.run()
    assert not at.exception and "wk" not in at.session_state
    assert any(b.label == "Start workout" for b in at.button)


def test_workout_card_shows_friend_line_safely(db_path, trio):
    with db.connect(db_path) as conn:
        auth.update_display_name(conn, trio["marcos"], "<b>Marcos</b> [x](y)")
    befriend(db_path, trio["andres"], trio["marcos"])
    at = app_test("views/workout.py")
    at.run()
    with as_user(db_path, USER) as conn:
        dumbbells = routine_id(conn, "Chest & Back (Dumbbells)")
    at.selectbox(key="start_routine").set_value(dumbbells).run()
    next(b for b in at.button if b.label == "Start workout").click().run()
    header = next(m.value for m in at.markdown if m.value.startswith("**Incline Dumbbell Press**"))
    lines = header.split("  \n")
    assert lines[1] == "<small>:gray[Last session: 65 lb]</small>"
    assert lines[2] == "<small>:blue[&lt;b&gt;Marcos&lt;/b&gt; \\[x\\]\\(y\\): 75 lb × 10 reps]</small>"
    assert lines[3] == "<small>4 sets × 6–10 reps</small>"
    assert not any("Marcos" in m.value for m in at.markdown if "Dumbbell Pullover" in m.value)


def test_leaderboards_page(db_path, trio):
    befriend(db_path, trio["andres"], trio["marcos"])
    at = app_test("views/leaderboards.py")
    at.run()
    with as_user(db_path, USER) as conn:
        incline = ex_id(conn, "Incline Dumbbell Press")
    at.selectbox(key="lb_exercise").set_value(incline).run()
    table = at.table[0].value
    assert list(table["Name"]) == ["Marcos", "You"] and list(table["#"]) == ["1", "2"]
    assert list(table["lb"]) == ["75", "65"] and "Sofía" not in set(table["Name"])
    at.segmented_control(key="lb_period").set_value("Last 30 days").run()  # both sets are 120 days old
    assert not at.table and any("No completed sets" in i.value for i in at.info)


def test_friends_page_flow(db_path, trio):
    at = app_test("views/friends.py")
    at.run()
    at.text_input(key="fr_search").input("sof").run()
    at.button(key=f"add-{trio['sofia']}").click().run()
    assert not at.exception
    sofia = app_test("views/friends.py", trio["sofia"])
    sofia.run()
    sofia.button(key=next(str(b.key) for b in sofia.button if str(b.key).startswith("accept-"))).click().run()
    sofia.toggle(key="fr_share").set_value(True).run()
    at.run()
    assert any("Sofía" in m.value and "shares best sets" in m.value for m in at.markdown)


def test_settings_backup_is_for_administrators_only(db_path, trio):
    marcos = app_test("views/settings.py", trio["marcos"])
    marcos.run()
    assert not [b for b in marcos.get("download_button")] and not marcos.get("file_uploader")
    admin = app_test("views/settings.py")
    admin.run()
    assert admin.get("download_button")
