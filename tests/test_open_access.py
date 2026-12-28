"""TRACKER_AUTH=off: sign-in switched off, everyone is the administrator. On by default."""
import pytest
from streamlit.testing.v1 import AppTest

from utils import auth
from utils import database as db

from conftest import use_previous_release
from helpers import PASSWORD, ROOT, USER, day, ex_id, log, single_user_data


def page(path: str) -> AppTest:
    at = AppTest.from_file(str(ROOT / path), default_timeout=30)
    at.run()
    assert not at.exception, [e.message for e in at.exception]
    return at


@pytest.fixture
def auth_off(monkeypatch):
    monkeypatch.setenv("TRACKER_AUTH", "off")


def test_sign_in_is_on_by_default(db_path, monkeypatch):
    monkeypatch.delenv("TRACKER_AUTH", raising=False)
    at = page("app.py")
    assert [b.label for b in at.button] == ["Sign in"]


@pytest.mark.parametrize("value,off", [("off", True), ("OFF", True), ("false", True), ("0", True), ("no", True),
                                       ("disabled", True), ("on", False), ("", False), ("true", False)])
def test_setting_values(monkeypatch, value, off):
    from utils.ui import auth_disabled
    monkeypatch.setenv("TRACKER_AUTH", value)
    assert auth_disabled() is off


def test_off_opens_the_app_as_the_existing_administrator(db_path, auth_off):
    with db.connect(db_path) as conn:
        stored = conn.execute("SELECT password_hash FROM users WHERE id = ?", (USER,)).fetchone()[0]
    at = page("app.py")
    assert not [b for b in at.button if b.label == "Sign in"]
    assert any("Hi, Tester" in c.value for c in at.caption)
    assert any("Sign-in is off" in w.value for w in at.warning)  # never silently open
    assert at.session_state["auth"]["id"] == USER and at.session_state["auth"]["is_admin"]
    with db.connect(db_path) as conn:  # the real password is untouched; it works again once sign-in is back on
        assert conn.execute("SELECT password_hash FROM users WHERE id = ?", (USER,)).fetchone()[0] == stored
        assert auth.authenticate(conn, "tester", PASSWORD)["id"] == USER
    logout = page("views/logout.py")
    assert not [b for b in logout.button if b.label == "Sign out"]
    assert any("nothing to sign out of" in i.value for i in logout.info)


def test_off_on_an_empty_database_creates_an_administrator_nobody_can_sign_in_as(tmp_path, monkeypatch, auth_off):
    path = tmp_path / "cloud.db"  # like a fresh Streamlit Community Cloud deployment
    monkeypatch.setenv(db.DB_PATH_ENV, str(path))
    page("app.py")
    page("views/workout.py")  # a second session
    with db.connect(path) as conn:
        users = [tuple(r) for r in conn.execute("SELECT username, display_name, is_admin, status FROM users")]
        assert users == [("andressoto", "Andres", 1, "active")]
        for guess in ("", PASSWORD, "andressoto", "password1234"):
            with pytest.raises(auth.AuthError):
                auth.authenticate(conn, "andressoto", guess)
        admin = conn.execute("SELECT id FROM users").fetchone()[0]
    with db.connect(path, user_id=admin) as conn:  # with their own copy of the default routines
        assert [r["name"] for r in db.list_routines(conn)] == [t["name"] for t in db.list_templates(conn)]


def test_off_takes_over_data_recorded_before_accounts(tmp_path, monkeypatch, auth_off):
    path = tmp_path / "old.db"
    with monkeypatch.context() as m:
        use_previous_release(m)
        db.init_db(path)
        with single_user_data(path) as conn:
            log(conn, day(0), ex_id(conn, "Leg Press"), [270])
    monkeypatch.setenv(db.DB_PATH_ENV, str(path))
    at = page("app.py")
    with db.connect(path, user_id=at.session_state["auth"]["id"]) as conn:
        assert [s["set_count"] for s in db.list_sessions(conn)] == [1]


def test_workouts_work_with_sign_in_off(db_path, auth_off):
    with db.connect(db_path, user_id=USER) as conn:
        rid = conn.execute("SELECT id FROM routines WHERE name = 'Arms' AND user_id = ?", (USER,)).fetchone()[0]
    at = page("views/workout.py")
    at.selectbox(key="start_routine").set_value(rid).run()
    next(b for b in at.button if b.label == "Start workout").click().run()
    assert not at.exception and at.title[0].value == "Arms" and at.session_state["wk"]["user_id"] == USER
