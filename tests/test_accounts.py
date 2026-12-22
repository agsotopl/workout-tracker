"""Administrator-controlled accounts: no registration, one administrator, user management, init-admin."""
import getpass
import sqlite3

import pytest
from streamlit.testing.v1 import AppTest

import manage
from utils import auth
from utils import database as db

from conftest import make_user, use_previous_release
from helpers import PASSWORD, ROOT, USER, app_test, day, ex_id, log, single_user_data

NEW_PASSWORD = "a different long password"


def as_user(path, user_id):
    return db.connect(path, user_id=user_id)


def test_there_is_no_registration(db_path):
    for name in ("register", "create_invite", "claim_owner", "create_admin", "verify_setup_token"):
        assert not hasattr(auth, name), name
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=30)
    at.run()
    assert not at.exception
    assert [t.label for t in at.text_input] == ["Username", "Password"]
    assert [b.label for b in at.button] == ["Sign in"]
    assert not at.segmented_control and not at.checkbox and not at.markdown and not at.info


def test_administrator_creates_regular_users(db_path):
    with as_user(db_path, USER) as admin:
        marcos = auth.create_user(admin, "marcos", "Marcos", PASSWORD)
        for taken in ("marcos", "MARCOS", "tester"):
            with pytest.raises(auth.AuthError, match="taken"):
                auth.create_user(admin, taken, "Dup", PASSWORD)
        templates = [t["name"] for t in db.list_templates(admin)]
        catalog = admin.execute("SELECT COUNT(*) FROM exercises").fetchone()[0]
    with db.connect(db_path) as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (marcos,)).fetchone()
        assert (row["is_admin"], row["status"]) == (0, "active")
        assert row["password_hash"].startswith("$argon2id$") and PASSWORD not in row["password_hash"]
        assert conn.execute("SELECT share_performance FROM user_preferences WHERE user_id = ?",
                            (marcos,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM user_exercise_settings WHERE user_id = ?",
                            (marcos,)).fetchone()[0] == catalog  # their own copy of every equipment setting
        assert auth.authenticate(conn, "marcos", PASSWORD)["id"] == marcos  # the credentials you gave them
        assert conn.execute("SELECT last_login_at FROM users WHERE id = ?", (marcos,)).fetchone()[0]
    with as_user(db_path, marcos) as conn:
        assert [r["name"] for r in db.list_routines(conn)] == templates  # their own copy of the routines
        assert db.list_sessions(conn) == [] and db.list_paused(conn) == [] and db.list_bodyweight(conn) == []
        mine = db.list_routines(conn)[0]["id"]
    with as_user(db_path, USER) as admin:
        assert db.get_routine(admin, mine) is None  # independent copies, not shared rows


def test_regular_users_cannot_manage_accounts_or_become_administrators(db_path):
    marcos = make_user(db_path, "marcos", "Marcos", admin=False)
    with as_user(db_path, marcos) as conn:
        for attempt in (lambda: auth.create_user(conn, "sofia", "Sofía", PASSWORD),
                        lambda: auth.list_users(conn),
                        lambda: auth.update_user(conn, marcos, "marcos", "Boss"),
                        lambda: auth.update_user(conn, USER, "hijacked", "X"),
                        lambda: auth.reset_password(conn, USER, NEW_PASSWORD),
                        lambda: auth.set_account_active(conn, USER, False)):
            with pytest.raises(PermissionError):
                attempt()
    with db.connect(db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError):  # the database itself refuses a second administrator
            conn.execute("UPDATE users SET is_admin = 1 WHERE id = ?", (marcos,))
        conn.rollback()
        with pytest.raises(auth.AuthError, match="only one"):
            auth.init_admin(conn, "marcos", "Marcos", PASSWORD)
        assert conn.execute("SELECT COUNT(*) FROM users WHERE is_admin = 1").fetchone()[0] == 1
        assert auth.authenticate(conn, "tester", PASSWORD)["is_admin"]


def test_reset_password_and_edit_names(db_path):
    marcos = make_user(db_path, "marcos", "Marcos", admin=False)
    with db.connect(db_path) as conn:
        token = auth.create_session(conn, marcos)
    with as_user(db_path, USER) as admin:
        auth.reset_password(admin, marcos, NEW_PASSWORD)
        auth.update_user(admin, marcos, "marcos.r", "Marcos R")
        with pytest.raises(auth.AuthError, match="taken"):
            auth.update_user(admin, marcos, "TESTER", "x")
        listed = {u["username"]: u for u in auth.list_users(admin)}
    assert listed["marcos.r"]["display_name"] == "Marcos R" and "password_hash" not in listed["marcos.r"]
    with db.connect(db_path) as conn:
        assert auth.validate_session(conn, token) is None  # signed out everywhere
        with pytest.raises(auth.AuthError):
            auth.authenticate(conn, "marcos.r", PASSWORD)
        assert auth.authenticate(conn, "marcos.r", NEW_PASSWORD)["display_name"] == "Marcos R"


def test_disabled_accounts_cannot_sign_in_and_keep_their_records(db_path):
    marcos = make_user(db_path, "marcos", "Marcos", admin=False)
    with as_user(db_path, marcos) as conn:
        log(conn, day(0), ex_id(conn, "Leg Press"), [200])
    with db.connect(db_path) as conn:
        token = auth.create_session(conn, marcos)
    with as_user(db_path, USER) as admin:
        auth.set_account_active(admin, marcos, False)
        with pytest.raises(auth.AuthError, match="can't be disabled"):
            auth.set_account_active(admin, USER, False)  # the administrator account
    with db.connect(db_path) as conn:
        with pytest.raises(auth.AuthError, match="Invalid username or password"):
            auth.authenticate(conn, "marcos", PASSWORD)
        assert auth.validate_session(conn, token) is None
        assert conn.execute("SELECT COUNT(*) FROM workout_sessions WHERE user_id = ?", (marcos,)).fetchone()[0] == 1
    with pytest.raises(PermissionError):
        db.connect(db_path, user_id=marcos).__enter__()
    with as_user(db_path, USER) as admin:
        auth.set_account_active(admin, marcos, True)
    with as_user(db_path, marcos) as conn:
        assert len(db.list_sessions(conn)) == 1  # back, with everything


def test_init_admin_takes_over_existing_data_and_is_idempotent(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    with monkeypatch.context() as m:
        use_previous_release(m)
        db.init_db(path)
        with single_user_data(path) as conn:
            conn.execute("UPDATE routines SET user_id = ? WHERE user_id IS NULL", (conn.user_id,))
            conn.commit()
            log(conn, day(0), ex_id(conn, "Leg Press"), [270])
    monkeypatch.setenv(db.DB_PATH_ENV, str(path))
    answers = iter([PASSWORD, PASSWORD, NEW_PASSWORD, NEW_PASSWORD])
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": next(answers))
    assert manage.main(["init-admin"]) == 0  # andressoto / Andres; upgrades the database first
    with db.connect(path) as conn:
        users = [tuple(r) for r in conn.execute("SELECT id, username, display_name, is_admin, status FROM users")]
        assert users == [(1, "andressoto", "Andres", 1, "active")]
        stored = conn.execute("SELECT password_hash FROM users").fetchone()[0]
        assert stored.startswith("$argon2id$") and PASSWORD not in stored
        user = auth.authenticate(conn, "andressoto", PASSWORD)
    with db.connect(path, user_id=user["id"]) as conn:
        assert [s["set_count"] for s in db.list_sessions(conn)] == [1]  # the existing records are yours
        assert db.list_routines(conn, include_archived=True)
    for _ in range(3):  # app launches never touch credentials
        db.init_db(path)
    with db.connect(path) as conn:
        assert conn.execute("SELECT password_hash FROM users").fetchone()[0] == stored
    assert manage.main(["init-admin"]) == 0  # again: updates the same account
    with db.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1
        assert auth.authenticate(conn, "andressoto", NEW_PASSWORD)["id"] == user["id"]
    with db.connect(path, user_id=user["id"]) as conn:
        assert [s["set_count"] for s in db.list_sessions(conn)] == [1]


def test_init_admin_on_a_new_database_creates_the_account_with_routines(tmp_path):
    path = tmp_path / "new.db"
    db.init_db(path)
    with db.connect(path) as conn:
        user, action = auth.init_admin(conn, "andressoto", "Andres", PASSWORD)
        assert action == "created"
    with db.connect(path, user_id=user) as conn:
        assert [r["name"] for r in db.list_routines(conn)] == [t["name"] for t in db.list_templates(conn)]


# --- pages --------------------------------------------------------------------------------------------------------

def test_user_management_page(db_path):
    at = app_test("views/users.py")
    at.run()
    assert not at.exception and [t.value for t in at.title] == ["User Management"]
    assert list(at.table[0].value.columns) == ["Username", "Display name", "Status", "Created", "Last sign-in"]
    at.button(key="um_create").click().run()
    for field, value in zip(at.text_input, ["marcos", "Marcos", PASSWORD, PASSWORD]):
        field.input(value)
    next(b for b in at.button if b.label == "Create").click().run()
    assert not at.exception
    assert list(at.table[0].value["Username"]) == ["tester (admin)", "marcos"]
    assert not any(PASSWORD in str(v) for v in at.table[0].value.to_numpy().ravel())
    with db.connect(db_path) as conn:
        marcos = conn.execute("SELECT id FROM users WHERE username = 'marcos'").fetchone()[0]
    at.selectbox(key="um_pick").set_value(marcos).run()
    next(b for b in at.button if b.label == "Disable account").click().run()
    assert list(at.table[0].value["Status"]) == ["Active", "Disabled"]
    at.selectbox(key="um_pick").set_value(USER).run()
    assert any("can't be disabled" in c.value for c in at.caption)
    assert not [b for b in at.button if b.label == "Disable account"]


def test_regular_users_cannot_open_user_management(db_path):
    marcos = make_user(db_path, "marcos", "Marcos", admin=False)
    at = app_test("views/users.py", marcos)
    at.run()
    assert [e.value for e in at.error] == ["This page is only for the administrator."]
    assert not at.table and not at.button


def test_users_page_requires_sign_in(db_path):
    at = AppTest.from_file(str(ROOT / "views/users.py"), default_timeout=30)
    at.run()
    assert [b.label for b in at.button] == ["Sign in"] and not at.table
