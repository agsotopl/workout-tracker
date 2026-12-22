"""Workout lifecycle: in-memory active workouts, Finish, Pause & save, Resume and Discard.

App tests drive the real multipage app (app.py) with AppTest against a temporary database. ``writes`` records
every INSERT/UPDATE/DELETE sent on any connection the app opens, to prove that logging a workout never
writes and that only Finish, Pause & save and discarding a paused draft do.
"""
import re
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from utils import analytics, database as db, editor
from utils.progression import load_history, recommend

from conftest import make_user
from helpers import USER, app_test, day, ex_id, log, routine_id, start_routine

ROOT = Path(__file__).resolve().parent.parent
WRITE = re.compile(r"^\s*(INSERT|UPDATE|DELETE|REPLACE)\b", re.IGNORECASE)
# Sign-in bookkeeping (sessions, attempts) is account management, separate from workout persistence.
AUTH_TABLES = re.compile(r"\b(auth_sessions|login_attempts)\b", re.IGNORECASE)


@pytest.fixture
def writes(db_path, monkeypatch):
    """Every write statement executed through utils.database connections from now on."""
    seen: list[str] = []
    real = db.open_connection

    def tracing(path=None, user_id=None):
        conn = real(path, user_id)
        conn.set_trace_callback(lambda sql: seen.append(sql) if WRITE.match(sql) and not AUTH_TABLES.search(sql)
                                else None)
        return conn

    monkeypatch.setattr(db, "open_connection", tracing)
    return seen


@pytest.fixture
def day_rid(db_path):
    """A two-exercise routine (Leg Press 3 sets, Leg Extension 2 sets), made before write tracing starts."""
    with db.connect(db_path, user_id=USER) as conn:
        items = [{"exercise_id": ex_id(conn, "Leg Press"), "target_sets": 3, "min_reps": 8, "max_reps": 12},
                 {"exercise_id": ex_id(conn, "Leg Extension"), "target_sets": 2, "min_reps": 10, "max_reps": 15}]
        return db.save_routine(conn, None, "Test Day", items)


def counts() -> dict:
    with db.connect(user_id=USER) as conn:
        return db.table_counts(conn)


def workout_page() -> AppTest:
    at = app_test("app.py")
    at.run()
    at.switch_page("views/workout.py").run()
    ok(at)
    return at


def ok(at: AppTest) -> AppTest:
    assert not at.exception, [e.message for e in at.exception]
    return at


def click(at: AppTest, key: str) -> AppTest:
    at.button(key=key).click().run()
    return ok(at)


def start(at: AppTest, rid: int) -> AppTest:
    at.selectbox(key="start_routine").set_value(rid).run()
    next(b for b in at.button if b.label == "Start workout").click().run()
    return ok(at)


def uids(at: AppTest) -> list[str]:
    """Exercise uids on screen, in order (from each card's first weight field, ``w-<uid>-0``)."""
    return [str(t.key)[2:-2] for t in at.text_input if re.fullmatch(r"w-\w+-0", str(t.key))]


def enter(at: AppTest, uid: str, i: int, weight=None, reps=None) -> None:
    if weight is not None:
        at.text_input(key=f"w-{uid}-{i}").input(str(weight)).run()
    if reps is not None:
        at.text_input(key=f"r-{uid}-{i}").input(str(reps)).run()
    ok(at)


def values(at: AppTest, uid: str) -> list[tuple[str, str]]:
    n = len([t for t in at.text_input if str(t.key).startswith(f"w-{uid}-")])
    return [(at.text_input(key=f"w-{uid}-{i}").value, at.text_input(key=f"r-{uid}-{i}").value) for i in range(n)]


def on_start_screen(at: AppTest) -> bool:
    return at.title[0].value == "Workout" and any(b.label == "Start workout" for b in at.button)


# --- logging never writes -------------------------------------------------------------------------------------

def test_logging_a_workout_never_writes(day_rid, writes):
    at = start(workout_page(), day_rid)
    assert at.title[0].value == "Test Day"
    press, ext = uids(at)
    enter(at, press, 0, 180, 10)          # several sets
    enter(at, press, 1, 180, 9)
    enter(at, press, 1, 185, 8)           # change a weight and reps
    click(at, f"add-set-{press}")         # add a set, then remove it via the menu's set count
    at.number_input(key=f"n-{press}").set_value(3).run()
    with db.connect(user_id=USER) as conn:
        hack, bike = ex_id(conn, "Hack Squat"), ex_id(conn, "Stationary Bike")
    at.selectbox(key=f"sub-{ext}").set_value(hack).run()   # substitute
    at.selectbox(key="add_ex").set_value(bike).run()       # add an exercise
    next(b for b in at.button if b.label == "Add").click().run()
    click(at, f"dn-{press}")                                # reorder
    at.date_input(key="wk_date").set_value(day(0)).run()  # change the date
    for _ in range(3):
        at.run()                                            # plain reruns
    ok(at)
    assert uids(at)[1] == press
    assert values(at, press) == [("180", "10"), ("185", "8"), ("", "")]  # entries survive every rerun
    at.switch_page("views/history.py").run()               # navigate away and back
    at.switch_page("views/progress.py").run()
    at.switch_page("views/workout.py").run()
    ok(at)
    assert values(at, press) == [("180", "10"), ("185", "8"), ("", "")]
    assert at.date_input(key="wk_date").value == day(0)
    assert writes == []                                     # not one INSERT, UPDATE or DELETE
    assert counts()["workout_sessions"] == 0


def test_rerun_after_finish_does_not_duplicate(day_rid, writes):
    at = start(workout_page(), day_rid)
    press, _ = uids(at)
    enter(at, press, 0, 200, 10)
    click(at, "finish")
    assert on_start_screen(at)
    for _ in range(3):
        at.run()
    at.switch_page("views/history.py").run()
    ok(at)
    assert counts()["workout_sessions"] == 1 and counts()["set_logs"] == 1
    assert len([w for w in writes if w.lstrip().upper().startswith("INSERT INTO WORKOUT_SESSIONS")]) == 1


# --- finish ---------------------------------------------------------------------------------------------------

def test_finish_with_zero_sets_discards(day_rid, writes):
    at = start(workout_page(), day_rid)
    # Weights are prefilled-style entries without reps: not sets.
    enter(at, uids(at)[0], 0, weight=180)
    assert at.button(key="finish").label == "Finish workout"
    click(at, "finish")
    assert on_start_screen(at)
    assert any("Nothing was logged" in i.value for i in at.info)
    assert writes == [] and counts()["workout_sessions"] == 0


def test_finish_with_one_set(day_rid):
    at = start(workout_page(), day_rid)
    press, _ = uids(at)
    enter(at, press, 0, 97.5, 10)
    assert at.button(key="finish").label == "Finish workout · 1 logged"
    click(at, "finish")
    assert on_start_screen(at) and "wk" not in at.session_state
    with db.connect(user_id=USER) as conn:
        done = db.list_sessions(conn)
        assert len(done) == 1 and done[0]["status"] == "completed" and done[0]["set_count"] == 1
        s = db.get_session(conn, done[0]["id"])
    assert [e["name"] for e in s["exercises"]] == ["Leg Press"]  # the untouched exercise isn't recorded
    assert s["exercises"][0]["sets"][0]["weight"] == 97.5 and s["routine_id"] == day_rid


def test_finish_partially_completed_workout(day_rid):
    at = start(workout_page(), day_rid)
    press, ext = uids(at)
    enter(at, press, 0, 180, 10)
    enter(at, press, 1, 180, 9)
    enter(at, press, 2, 180)        # third set: weight only, never performed
    enter(at, ext, 0, 70)           # second exercise: weight only
    click(at, "finish")
    with db.connect(user_id=USER) as conn:
        s = db.get_session(conn, db.list_sessions(conn)[0]["id"])
    assert [(e["name"], [(x["weight"], x["reps"]) for x in e["sets"]]) for e in s["exercises"]] == [
        ("Leg Press", [(180.0, 10), (180.0, 9)])]


def test_finish_cardio_and_mobility_without_sets(db_path):
    with db.connect(db_path, user_id=USER) as conn:
        rid = routine_id(conn, "Cardio & Mobility")
    at = start(workout_page(), rid)
    acts = [c for c in at.checkbox if str(c.key).startswith("ad-")]
    acts[0].check().run()
    at.number_input(key=f"am-{str(acts[0].key)[3:]}").set_value(30.0).run()
    at.checkbox(key=str(acts[1].key)).check().run()
    ok(at)
    assert at.button(key="finish").label == "Finish workout · 2 logged"
    click(at, "finish")
    with db.connect(user_id=USER) as conn:
        done = db.list_sessions(conn)
        assert len(done) == 1 and done[0]["set_count"] == 0 and done[0]["activity_count"] == 2
        s = db.get_session(conn, done[0]["id"])
        assert s["exercises"][0]["activity"]["duration_minutes"] == 30
        assert analytics.workout_frequency(conn)["sessions"].sum() == 1  # counts as a workout
        assert db.empty_sessions(conn) == []                               # and is never "empty"


def test_failed_finish_keeps_the_workout_open(day_rid):
    at = start(workout_page(), day_rid)
    press, _ = uids(at)
    enter(at, press, 0, 180, 10)
    enter(at, press, 1, 180, 9)
    with db.connect(user_id=USER) as conn:  # make the set insert fail half-way through the transaction
        conn.execute("CREATE TRIGGER fail_sets BEFORE INSERT ON set_logs BEGIN SELECT RAISE(ABORT, 'disk full'); END")
    click(at, "finish")
    assert any("Could not save the workout" in e.value and "disk full" in e.value for e in at.error)
    assert at.title[0].value == "Test Day" and values(at, press)[:2] == [("180", "10"), ("180", "9")]
    with db.connect(user_id=USER) as conn:  # rolled back whole: no session, exercise or set rows
        assert [conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("workout_sessions", "session_exercises", "set_logs")] == [0, 0, 0]
    with db.connect(user_id=USER) as conn:
        conn.execute("DROP TRIGGER fail_sets")
    click(at, "finish")
    assert counts()["workout_sessions"] == 1 and counts()["set_logs"] == 2


def test_failed_pause_keeps_the_workout_open(day_rid):
    at = start(workout_page(), day_rid)
    enter(at, uids(at)[0], 0, 180, 10)
    with db.connect(user_id=USER) as conn:
        conn.execute("CREATE TRIGGER fail_pause BEFORE INSERT ON workout_sessions "
                     "BEGIN SELECT RAISE(ABORT, 'database is locked'); END")
    click(at, "pause")
    assert any("Could not pause" in e.value for e in at.error) and at.title[0].value == "Test Day"
    assert counts()["workout_sessions"] == 0


# --- pause and resume -----------------------------------------------------------------------------------------

def test_pause_partial_workout_and_resume_after_restart(day_rid, writes):
    at = start(workout_page(), day_rid)
    at.date_input(key="wk_date").set_value(day(3)).run()
    press, ext = uids(at)
    with db.connect(user_id=USER) as conn:
        hack = ex_id(conn, "Hack Squat")
    at.selectbox(key=f"sub-{ext}").set_value(hack).run()
    click(at, f"dn-{press}")                 # order: Hack Squat, Leg Press
    enter(at, press, 0, 180, 10)
    enter(at, press, 1, 185)                 # partially entered row: weight, no reps
    at.text_area(key="wk_notes").input("knee ok").run()
    writes.clear()
    click(at, "pause")
    assert on_start_screen(at)
    assert len(writes) == 2 and writes[0].lstrip().upper().startswith("INSERT INTO WORKOUT_SESSIONS")
    with db.connect(user_id=USER) as conn:
        paused = db.list_paused(conn)
        assert [(p["routine_name"], p["workout_date"], p["exercises_logged"], p["sets_logged"]) for p in paused] == [
            ("Test Day", day(3).isoformat(), 1, 1)]
        sid = paused[0]["id"]
        assert db.list_sessions(conn) == [] and analytics.sets_df(conn).empty  # not history
    assert "1 exercise · 1 set done" in " ".join(m.value for m in at.markdown)

    # A brand-new session (browser closed, app restarted) finds it and restores everything.
    at = workout_page()
    writes.clear()
    click(at, f"resume-{sid}")
    assert writes == []                      # resuming only reads
    assert at.title[0].value == "Test Day" and at.date_input(key="wk_date").value == day(3)
    hack_uid, press_uid = uids(at)
    assert [m.value.split("**")[1] for m in at.markdown if "sets ×" in m.value] == ["Hack Squat", "Leg Press"]
    assert values(at, press_uid) == [("180", "10"), ("185", ""), ("", "")]
    assert at.text_area(key="wk_notes").value == "knee ok"
    assert at.session_state["wk"]["session_id"] == sid


def test_pause_with_zero_sets_is_allowed(day_rid):
    at = start(workout_page(), day_rid)
    click(at, "pause")
    with db.connect(user_id=USER) as conn:
        paused = db.list_paused(conn)
        assert [(p["exercises_logged"], p["sets_logged"]) for p in paused] == [(0, 0)]
        assert db.empty_sessions(conn) == []  # an intentionally paused workout is not "empty" clutter


def test_repeated_pause_resume_then_finish_keeps_one_record(day_rid):
    at = start(workout_page(), day_rid)
    enter(at, uids(at)[0], 0, 180, 10)
    click(at, "pause")
    with db.connect(user_id=USER) as conn:
        sid = db.list_paused(conn)[0]["id"]
    for reps in (9, 8):
        click(at, f"resume-{sid}")
        press = uids(at)[0]
        enter(at, press, 1, 180, reps)
        click(at, "pause")
        assert counts()["workout_sessions"] == 1
    click(at, f"resume-{sid}")
    assert values(at, uids(at)[0])[:2] == [("180", "10"), ("180", "8")]
    click(at, "finish")
    with db.connect(user_id=USER) as conn:
        assert db.list_paused(conn) == []
        done = db.list_sessions(conn)
        assert [d["id"] for d in done] == [sid] and done[0]["set_count"] == 2
        assert conn.execute("SELECT draft_state FROM workout_sessions WHERE id = ?", (sid,)).fetchone()[0] is None


@pytest.mark.previous_templates
def test_resume_a_draft_left_by_the_previous_version(db_path):
    """Drafts auto-saved at start by earlier versions (rows, no saved state) still resume and finish."""
    with db.connect(db_path, user_id=USER) as conn:
        sid = start_routine(conn, day(0), "Legs & Core")
    at = workout_page()
    assert "0 exercises · 0 sets done" in " ".join(m.value for m in at.markdown)
    click(at, f"resume-{sid}")
    enter(at, uids(at)[0], 0, 135, 8)
    click(at, "finish")
    with db.connect(user_id=USER) as conn:
        assert [d["id"] for d in db.list_sessions(conn)] == [sid]


# --- discard --------------------------------------------------------------------------------------------------

def test_discard_unsaved_empty_workout_is_immediate(day_rid, writes):
    at = start(workout_page(), day_rid)
    click(at, "discard")
    assert on_start_screen(at) and not [b for b in at.button if str(b.key) == "dlg-discard"]
    assert writes == [] and counts()["workout_sessions"] == 0


def test_discard_with_entries_asks_first_and_can_be_cancelled(day_rid, writes):
    at = start(workout_page(), day_rid)
    press, _ = uids(at)
    enter(at, press, 0, 180, 10)
    click(at, "discard")
    assert at.button(key="dlg-keep").label == "Continue workout"
    assert at.button(key="dlg-discard").label == "Discard workout"
    click(at, "dlg-keep")                      # cancel the dialog: nothing lost
    assert at.title[0].value == "Test Day" and values(at, press)[0] == ("180", "10")
    click(at, "discard")
    click(at, "dlg-discard")
    assert on_start_screen(at)
    assert writes == [] and counts()["workout_sessions"] == 0  # never saved, so nothing to delete


def test_discard_a_paused_workout_deletes_it_completely(day_rid):
    with db.connect(user_id=USER) as conn:
        keep = log(conn, day(0), ex_id(conn, "Leg Press"), [150])  # unrelated history
    before = counts()
    at = start(workout_page(), day_rid)
    enter(at, uids(at)[0], 0, 180, 10)
    click(at, "pause")
    with db.connect(user_id=USER) as conn:
        sid = db.list_paused(conn)[0]["id"]
    click(at, f"resume-{sid}")
    click(at, "discard")
    click(at, "dlg-discard")
    with db.connect(user_id=USER) as conn:
        assert conn.execute("SELECT COUNT(*) FROM workout_sessions WHERE id = ?", (sid,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM session_exercises WHERE session_id = ?", (sid,)).fetchone()[0] == 0
        assert db.get_session(conn, keep)["exercises"][0]["sets"][0]["weight"] == 150
        assert db.get_routine(conn, day_rid) is not None
    assert counts() == before


def test_discard_from_paused_list(day_rid):
    at = start(workout_page(), day_rid)
    click(at, "pause")                         # paused with nothing logged: discarded without asking
    with db.connect(user_id=USER) as conn:
        empty_id = db.list_paused(conn)[0]["id"]
    click(at, f"drop-{empty_id}")
    assert counts()["workout_sessions"] == 0
    at = start(at, day_rid)
    enter(at, uids(at)[0], 0, 180, 10)
    click(at, "pause")
    with db.connect(user_id=USER) as conn:
        sid = db.list_paused(conn)[0]["id"]
    click(at, f"drop-{sid}")                   # something logged: confirm first
    click(at, "dlg-keep")
    assert counts()["workout_sessions"] == 1
    click(at, f"drop-{sid}")
    click(at, "dlg-discard")
    assert counts()["workout_sessions"] == 0


# --- one active workout at a time -------------------------------------------------------------------------------

def test_starting_another_workout_asks_about_the_active_one(day_rid, writes):
    at = start(workout_page(), day_rid)
    press, _ = uids(at)
    enter(at, press, 0, 180, 10)
    at.switch_page("views/routines.py").run()
    click(at, f"start-{day_rid}")                          # Start "Test Day" again from the Routines page
    at.switch_page("views/workout.py").run()               # (switch_page in AppTest needs an explicit run)
    ok(at)
    assert at.title[0].value == "Test Day" and values(at, press)[0] == ("180", "10")  # not replaced
    box = " ".join(m.value for m in at.markdown)
    assert "is still in progress" in box and "start Test Day" in box
    click(at, "keep-current")                              # Continue current workout
    assert "wk_pending" not in at.session_state and values(at, press)[0] == ("180", "10")
    assert writes == [] and counts()["workout_sessions"] == 0

    with db.connect(user_id=USER) as conn:
        cardio = routine_id(conn, "Cardio & Mobility")
    at.switch_page("views/routines.py").run()
    click(at, f"start-{cardio}")
    at.switch_page("views/workout.py").run()
    click(at, "pause")                                     # Pause & save the current one, then start the other
    assert at.title[0].value == "Cardio & Mobility"
    with db.connect(user_id=USER) as conn:
        assert [p["routine_name"] for p in db.list_paused(conn)] == ["Test Day"]
    assert counts()["workout_sessions"] == 1


def test_finish_current_then_open_requested_history_edit(day_rid):
    with db.connect(user_id=USER) as conn:
        old = log(conn, db.today_local() - timedelta(days=2), ex_id(conn, "Leg Press"), [150])  # in History's range
    at = start(workout_page(), day_rid)
    enter(at, uids(at)[0], 0, 180, 10)
    at.switch_page("views/history.py").run()
    at.button(key=f"edit-{old}").click().run()
    at.switch_page("views/workout.py").run()
    ok(at)
    assert at.title[0].value == "Test Day"                 # the active workout was not replaced
    click(at, "finish")                                    # Finish current, then the edit opens
    assert at.session_state["wk"]["session_id"] == old and at.session_state["wk"]["status"] == "completed"
    with db.connect(user_id=USER) as conn:
        assert len(db.list_sessions(conn)) == 2


def test_home_shows_active_and_paused_workouts(day_rid):
    at = start(workout_page(), day_rid)
    home = app_test("app.py")  # Home with the same session state
    home.session_state["wk"] = at.session_state["wk"]
    home.run()
    assert any("Workout in progress: **Test Day**" in i.value for i in ok(home).info)
    click(at, "pause")
    home = app_test("app.py")
    home.run()
    assert any("1 paused workout" in i.value for i in ok(home).info)
    assert any(b.label == "Resume or start a workout" for b in home.button)


# --- analytics, progression and cleanup -----------------------------------------------------------------------

def _legacy_empty_completed(conn, when, exercise_id) -> int:
    """A completed workout with no logged set, as an earlier version could leave behind."""
    sid = db.create_session(conn, when, None)
    now = db.now_iso()
    with conn:
        conn.execute("INSERT INTO session_exercises(session_id, exercise_id, exercise_order, target_sets) "
                     "VALUES (?, ?, 1, 3)", (sid, exercise_id))
        conn.execute("UPDATE workout_sessions SET status = 'completed', completed_at = ? WHERE id = ?", (now, sid))
    return sid


@pytest.mark.previous_templates
def test_paused_and_empty_workouts_excluded_from_analytics_and_progression(conn):
    press = ex_id(conn, "Leg Press")
    # Session-based progression: 2 sessions at a load before an increase.
    conn.execute("UPDATE exercises SET progression_mode = 'auto', progression_basis = 'sessions', "
                 "progression_sessions = 2, weight_increment = 10 WHERE id = ?", (press,))
    conn.commit()
    real = log(conn, day(0), press, [200])
    empty = _legacy_empty_completed(conn, day(1), press)        # listed the exercise, logged nothing
    legacy_draft = start_routine(conn, day(2), "Legs & Core")   # auto-saved at start by an earlier version
    model = editor.new_model(conn, None, day(3))
    model["exercises"].append(editor.new_entry(conn, press, day(3), None))
    model["exercises"][0]["rows"][0].update(weight=200, reps=10)
    paused = editor.pause(conn, model)                           # paused with a performed set

    assert [s["id"] for s in db.list_sessions(conn)] == [real]
    assert db.latest_completed_session(conn)["id"] == real
    assert analytics.workout_frequency(conn, as_of=day(10))["sessions"].sum() == 1
    assert len(analytics.days_between_workouts(conn)) == 1
    assert list(analytics.sets_df(conn)["session_id"]) == [real]
    assert [p.session_id for p in load_history(conn, press)] == [real]
    rec = recommend(conn, press, day(10))
    assert rec.sessions_at_load == 1 and rec.status == "hold"    # the paused and empty ones don't count
    assert {e["id"] for e in db.empty_sessions(conn)} == {empty, legacy_draft}
    assert paused not in {e["id"] for e in db.empty_sessions(conn)}

    log(conn, day(4), press, [200])                              # a second real session makes it due
    assert recommend(conn, press, day(10)).status == "increase"


@pytest.mark.previous_templates
def test_cleanup_removes_only_empty_records(conn):
    press = ex_id(conn, "Leg Press")
    real = log(conn, day(0), press, [200])
    cardio = db.create_session(conn, day(1), None)
    db.finish_workout(conn, cardio, day(1), "", [{"exercise_id": ex_id(conn, "Stationary Bike"), "sets": [],
                                                 "activity": {"duration_minutes": 20}}])
    empty = _legacy_empty_completed(conn, day(2), press)
    legacy_draft = start_routine(conn, day(3), "Legs & Core")
    before = db.table_counts(conn)
    assert db.delete_empty_sessions(conn, [empty, legacy_draft, real, cardio]) == 2  # real ones refused
    after = db.table_counts(conn)
    assert after["workout_sessions"] == before["workout_sessions"] - 2
    assert after["set_logs"] == before["set_logs"] and after["activity_logs"] == before["activity_logs"]
    assert {s["id"] for s in db.list_sessions(conn)} == {real, cardio}


def test_settings_cleanup_backs_up_first(db_path):
    with db.connect(db_path, user_id=USER) as conn:
        empty = _legacy_empty_completed(conn, day(0), ex_id(conn, "Leg Press"))
        real = log(conn, day(1), ex_id(conn, "Leg Press"), [200])
    at = app_test("views/settings.py")
    at.run()
    assert at.multiselect(key="empty_pick").value == [empty]
    click(at, "empty_delete")
    with db.connect(db_path, user_id=USER) as conn:
        assert [s["id"] for s in db.list_sessions(conn)] == [real] and db.empty_sessions(conn) == []
    backups = list((db_path.parent / "backups").glob("pre-cleanup-*.db"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as b:
        assert b.execute("SELECT COUNT(*) FROM workout_sessions").fetchone()[0] == 2


def test_draft_state_migration_backs_up_and_keeps_legacy_draft(tmp_path, previous_release):
    path = tmp_path / "old.db"
    db.init_db(path)
    user = make_user(path)
    with db.connect(path, user_id=user) as conn:
        sid = start_routine(conn, day(0), "Legs & Core")
        conn.execute("ALTER TABLE workout_sessions DROP COLUMN draft_state")  # as before this version
        conn.commit()
    db.init_db(path)
    db.init_db(path)  # idempotent
    with db.connect(path, user_id=user) as conn:
        assert "draft_state" in {r[1] for r in conn.execute("PRAGMA table_info(workout_sessions)")}
        assert [p["id"] for p in db.list_paused(conn)] == [sid]
        assert len(db.get_session(conn, sid)["exercises"]) == 4
    assert len(list((tmp_path / "backups").glob("pre-migration-*.db"))) == 1
