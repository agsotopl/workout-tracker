import sys
from pathlib import Path

import pytest
from argon2 import PasswordHasher

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from utils import auth  # noqa: E402
from utils import database as db  # noqa: E402

from helpers import PASSWORD, USER  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture(autouse=True)
def fast_password_hashing(monkeypatch):
    """Still Argon2id, with tiny cost parameters so hundreds of test accounts stay quick. Production uses
    the argon2-cffi defaults (utils/auth.py)."""
    monkeypatch.setattr(auth, "HASHER", PasswordHasher(time_cost=1, memory_cost=1024, parallelism=1))


def use_previous_release(monkeypatch, accounts: bool = False) -> None:
    """Make init_db use the seed of the release before the personal split (the old default templates) and
    skip personal_split_v1. Without ``accounts`` it is that release exactly (no accounts migration either),
    for building old single-user databases; with it, every later migration still runs."""
    skip = {"personal_split_v1"} | (set() if accounts else {"multiuser_v1"})
    monkeypatch.setattr(db, "SEED_PATH", FIXTURES / "seed_v2.json")
    monkeypatch.setattr(db, "DATA_MIGRATIONS", [m for m in db.DATA_MIGRATIONS if m[0] not in skip])


@pytest.fixture
def previous_release(monkeypatch):
    """Upgrade tests for the migrations before the split: everything except personal_split_v1 runs."""
    use_previous_release(monkeypatch, accounts=True)


def make_user(path, username="tester", display="Tester", admin=True) -> int:
    """The administrator (set up as manage.py init-admin does), or a regular user created by them. Either way
    the account starts with its own copy of the default routines."""
    if admin:
        with db.connect(path) as conn:
            return auth.init_admin(conn, username, display, PASSWORD)[0]
    with db.connect(path, user_id=USER) as admin_conn:
        return auth.create_user(admin_conn, username, display, PASSWORD)


def insert_user(path, username="tester", display="Tester", admin=True) -> int:
    """A bare account row, as releases before account management stored them (no starting data)."""
    with db.connect(path) as conn, conn:
        return conn.execute("INSERT INTO users(username, display_name, password_hash, is_admin, status, created_at) "
                            "VALUES (?, ?, ?, ?, 'active', ?)",
                            (username, display, auth.hash_password(PASSWORD), int(admin), db.now_iso())).lastrowid


@pytest.fixture
def db_path(tmp_path, monkeypatch, request):
    """A fresh database with one signed-up user (``USER``, an administrator) who copied the default split.
    Tests marked ``previous_templates`` get the release before the personal split instead, with its
    routines belonging to that user, for tests written against the old default templates."""
    path = tmp_path / "test.db"
    monkeypatch.setenv(db.DB_PATH_ENV, str(path))
    previous = request.node.get_closest_marker("previous_templates")
    if previous:
        use_previous_release(monkeypatch)
    db.init_db(path)
    if previous:  # the single-user data of that release is this user's
        user = insert_user(path)
        with db.connect(path, user_id=user) as conn, conn:
            conn.execute("UPDATE routines SET user_id = ? WHERE user_id IS NULL", (user,))
    else:
        user = make_user(path)
    assert user == USER
    return path


@pytest.fixture
def conn(db_path):
    with db.connect(db_path, user_id=USER) as c:
        yield c
