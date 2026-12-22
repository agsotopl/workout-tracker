"""SQLite persistence: connection handling, schema/seed init, CRUD, backup and restore.

All functions take an open connection (see ``connect``) except the init/backup helpers,
which take a database path. Writes run inside ``with conn:`` so each call is one transaction.

Ownership is enforced here, not in the pages: a connection opened with ``connect(user_id=...)`` acts for that
user, and every function that touches private data (routines, workouts, bodyweight, equipment settings,
preferences) reads ``conn.user_id`` and only sees or changes that user's rows. Without a user those
functions raise ``PermissionError``. Catalog changes (exercise definitions) also need ``conn.is_admin``.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Iterator, Optional
from zoneinfo import ZoneInfo

from utils import plates

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT / "sql" / "schema.sql"
SEED_PATH = ROOT / "data" / "seed.json"
DEFAULT_DB_PATH = ROOT / "data" / "workouts.db"
DB_PATH_ENV = "WORKOUT_DB_PATH"
TZ = ZoneInfo("America/Puerto_Rico")

EQUIPMENT = ("barbell", "dumbbell", "machine", "cable", "bodyweight", "other")
EXERCISE_TYPES = ("compound", "isolation", "cardio", "mobility")
TRACKING_TYPES = ("weight_reps", "bodyweight_reps", "duration")
BODY_REGIONS = ("Chest", "Back", "Shoulders", "Arms", "Legs", "Core", "Conditioning")
LOADING_TYPES = ("standard", "plate_loaded")
PROGRESSION_MODES = ("auto", "manual")
PROGRESSION_BASES = ("days", "sessions")
# What the Exercise Library shows: mode + basis combined into one choice.
PROGRESSION_RULES = ("time", "sessions", "manual")

# Columns added after the first schema version: (table, column, definition). New databases get them
# from sql/schema.sql; existing ones get them here via ALTER TABLE, keeping every row and ID.
COLUMN_MIGRATIONS = [
    ("exercises", "loading_type",
     "TEXT NOT NULL DEFAULT 'standard' CHECK (loading_type IN ('standard', 'plate_loaded'))"),
    ("exercises", "plate_layout",
     "TEXT NOT NULL DEFAULT 'symmetric' CHECK (plate_layout IN ('symmetric', 'independent', 'single'))"),
    ("exercises", "base_resistance",
     "REAL NOT NULL DEFAULT 0 CHECK (base_resistance >= 0 AND base_resistance <= 1000)"),
    ("exercises", "include_base_resistance",
     "INTEGER NOT NULL DEFAULT 0 CHECK (include_base_resistance IN (0, 1))"),
    ("exercises", "progression_mode",
     "TEXT NOT NULL DEFAULT 'auto' CHECK (progression_mode IN ('auto', 'manual'))"),
    ("exercises", "progression_days",
     "INTEGER NOT NULL DEFAULT 7 CHECK (progression_days BETWEEN 1 AND 60)"),
    ("set_logs", "plate_config", "TEXT CHECK (plate_config IS NULL OR json_valid(plate_config))"),
    ("exercises", "progression_basis",
     "TEXT NOT NULL DEFAULT 'days' CHECK (progression_basis IN ('days', 'sessions'))"),
    ("exercises", "progression_sessions",
     "INTEGER NOT NULL DEFAULT 3 CHECK (progression_sessions BETWEEN 1 AND 20)"),
    ("exercises", "progression_review",
     "INTEGER NOT NULL DEFAULT 0 CHECK (progression_review IN (0, 1))"),
    ("exercises", "available", "INTEGER NOT NULL DEFAULT 1 CHECK (available IN (0, 1))"),
    ("workout_sessions", "draft_state", "TEXT CHECK (draft_state IS NULL OR json_valid(draft_state))"),
    ("routines", "max_exercises", "INTEGER NOT NULL DEFAULT 4 CHECK (max_exercises BETWEEN 1 AND 20)"),
    ("workout_sessions", "user_id", "INTEGER REFERENCES users(id) ON DELETE CASCADE"),
    ("users", "last_login_at", "TEXT"),
    ("user_preferences", "training_goals", "TEXT NOT NULL DEFAULT ''"),
]
# Indexes on columns that older databases only get from migrations (so they can't live in schema.sql).
POST_MIGRATION_INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_sessions_user ON workout_sessions(user_id, status, workout_date, id)",
    "CREATE INDEX IF NOT EXISTS idx_routines_user ON routines(user_id, active)",
    "CREATE INDEX IF NOT EXISTS idx_bodyweight_user ON bodyweight_logs(user_id, log_date)",
    # There is one administrator: the database refuses a second one, whatever the code does.
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_one_admin ON users(is_admin) WHERE is_admin = 1",
]

# Default most weight/bodyweight exercises per workout or routine (cardio and mobility are not counted).
# Each routine has its own limit (routines.max_exercises, editable on the Routines page); custom workouts and
# new routines use this default.
MAX_EXERCISES = 4
LIMIT_RANGE = (1, 20)

# Gym-specific plate-loaded machines: (existing exercise name, layout, increment when auto is enabled).
# Matched by name and updated in place; IDs, history and templates are untouched.
PLATE_LOADED_V1 = [
    ("Incline Machine Chest Press", "symmetric", 10),
    ("Flat Machine Chest Press", "symmetric", 10),
    ("Leg Press", "symmetric", 10),
    ("Standing Calf Raise", "single", 5),
    ("Seated Calf Raise", "single", 5),
]
MACHINE_HIP_THRUST = {
    "name": "Machine Hip Thrust", "equipment": "machine", "exercise_type": "compound",
    "tracking_type": "weight_reps", "weight_increment": 10, "default_sets": 3, "min_reps": 8, "max_reps": 12,
    "default_minutes": None, "weight_multiplier": 1, "is_unilateral": 0, "notes": "",
    "loading_type": "plate_loaded", "plate_layout": "symmetric", "base_resistance": 0,
    "include_base_resistance": 0, "progression_mode": "manual", "progression_days": 7,
}

# Equipment-specific progression defaults (README "Progression"). Each preset fills the progression fields
# of an exercise; everything stays editable per exercise in the Exercise Library.
PROGRESSION_PRESETS = {
    "dumbbell": ("Dumbbells: +5 lb per dumbbell every 7 days",
                 dict(weight_increment=5, progression_mode="auto", progression_basis="days", progression_days=7,
                      progression_review=0)),
    "ez_bar_10": ("Fixed EZ bars, 10 lb steps: +10 lb every 14 days",
                  dict(weight_increment=10, progression_mode="auto", progression_basis="days", progression_days=14,
                       progression_review=0)),
    "ez_bar_20": ("Fixed EZ bars, 20 lb steps: manual, review every 14 days",
                  dict(weight_increment=20, progression_mode="manual", progression_basis="days",
                       progression_days=14, progression_review=1)),
    "selectorized": ("Selectorized machines and cables: +7.5 lb every 3 sessions",
                     dict(weight_increment=7.5, progression_mode="auto", progression_basis="sessions",
                          progression_sessions=3, progression_review=0)),
    "plate_machine": ("Plate-loaded machines: manual (+10 lb mirrored, +5 lb single point when automatic)",
                      dict(progression_mode="manual", progression_review=0)),
    "plate_barbell": ("Plate-loaded barbells: manual (+10 lb, one 5 lb plate per side, when automatic)",
                      dict(weight_increment=10, progression_mode="manual", progression_review=0)),
    "bodyweight": ("Bodyweight: manual (added-load increment is up to you)",
                   dict(progression_mode="manual", progression_review=0)),
}


def plate_increment(layout: str) -> float:
    """Default plate-loaded step: one 5 lb plate on each mirrored point, or one on a single point."""
    return 5.0 if layout == "single" else 10.0


def preset_fields(key: str, exercise: dict) -> dict:
    fields = dict(PROGRESSION_PRESETS[key][1])
    if key == "plate_machine":
        fields["weight_increment"] = plate_increment(exercise.get("plate_layout", "symmetric"))
    return fields


def default_preset(exercise: dict) -> Optional[str]:
    """The equipment category an exercise's progression defaults come from (None: duration/other)."""
    name = exercise["name"].lower()
    if exercise["tracking_type"] == "duration":
        return None
    if exercise.get("loading_type") == "plate_loaded":
        return "plate_machine"
    if exercise["tracking_type"] == "bodyweight_reps" or exercise["equipment"] == "bodyweight":
        return "bodyweight"
    if exercise["equipment"] == "dumbbell":
        return "dumbbell"
    if exercise["equipment"] in ("machine", "cable"):
        return "selectorized"
    if exercise["equipment"] == "barbell":
        return "ez_bar_10" if "ez-bar" in name or "ez bar" in name else "plate_barbell"
    return None


def progression_rule(exercise: dict) -> str:
    if exercise.get("progression_mode") == "manual":
        return "manual"
    return "sessions" if exercise.get("progression_basis") == "sessions" else "time"


# Face pulls are the primary rear-delt exercise (matched by either name; the ID is kept).
FACE_PULL = "Cable Face Pull"
FACE_PULL_OLD_NAMES = ("Face Pull",)
FACE_PULL_MUSCLES = (["Rear Delts"], ["Traps", "Rhomboids", "External Rotators"])
NEW_MUSCLE_GROUPS = [("Rhomboids", "Back"), ("External Rotators", "Shoulders")]
FACE_PULL_TEMPLATE = ("Shoulders & Arms (Machines)", "Reverse Pec Deck")

# Personal five-day split (personal_split_v1). Applied once; afterwards everything is edited in the app.
# Exercises are matched by name (first match wins) and reused when they are the same movement; only the
# missing ones are created. Equivalent names never get a second record.
SPLIT_MUSCLE_GROUPS = [("Hip Abductors", "Legs"), ("Hip Adductors", "Legs")]
_PLATE_MANUAL = dict(loading_type="plate_loaded", progression_mode="manual", progression_review=0)
SPLIT_NEW_EXERCISES = [
    dict(name="Iso-Lateral Chest Press", equipment="machine", exercise_type="compound", default_sets=4,
         min_reps=8, max_reps=12, plate_layout="independent", weight_increment=10, **_PLATE_MANUAL,
         notes="Plate-loaded, arms loaded separately. Log the total of both sides.",
         primary=["Chest"], secondary=["Front Delts", "Triceps"]),
    dict(name="Iso-Lateral Back Row", equipment="machine", exercise_type="compound", default_sets=4,
         min_reps=8, max_reps=12, plate_layout="independent", weight_increment=10, **_PLATE_MANUAL,
         notes="Plate-loaded, arms loaded separately. Log the total of both sides.",
         primary=["Lats", "Upper Back"], secondary=["Biceps", "Rear Delts"]),
    dict(name="Cable T-Bar Curl", equipment="cable", exercise_type="isolation", default_sets=4, min_reps=8,
         max_reps=12, notes="T-bar attachment on the cable stack.", primary=["Biceps"], secondary=["Forearms"]),
    dict(name="Cable T-Bar Triceps Pushdown", equipment="cable", exercise_type="isolation", default_sets=4,
         min_reps=10, max_reps=15, notes="T-bar attachment on the cable stack.", primary=["Triceps"], secondary=[]),
    dict(name="EZ-Bar Upright Row", equipment="barbell", exercise_type="compound", default_sets=3, min_reps=10,
         max_reps=12, notes="Fixed-weight EZ bar.", primary=["Lateral Delts"], secondary=["Traps", "Front Delts"]),
    dict(name="Machine Hip Adduction", equipment="machine", exercise_type="isolation", default_sets=3,
         min_reps=12, max_reps=15, primary=["Hip Adductors"], secondary=[], copy_config_from="Machine Hip Abduction"),
]
# Reused exercises: name -> (other names it may have, fields to set). An empty dict keeps the exercise's own
# configuration (machines whose increments are still to be confirmed).
SPLIT_EXERCISES = {
    "Seated Cable Row": (("Close-Grip Seated Row",),
                         dict(equipment="cable", weight_increment=15, progression_mode="auto",
                              progression_basis="sessions", progression_sessions=3, progression_review=0)),
    "Cable T-Bar Curl": ((), "selectorized"),
    "Cable T-Bar Triceps Pushdown": ((), "selectorized"),
    "Cable Face Pull": (("Face Pull",), "selectorized"),
    "EZ-Bar Curl": ((), "ez_bar_10"),
    "EZ-Bar Upright Row": ((), "ez_bar_10"),
    "Seated Dumbbell Shoulder Press": ((), "dumbbell"),
    "Incline Dumbbell Press": ((), "dumbbell"),
    "Dumbbell Pullover": ((), dict(weight_multiplier=1, **PROGRESSION_PRESETS["dumbbell"][1])),
    "Single-Arm Dumbbell Row": ((), dict(is_unilateral=1, **PROGRESSION_PRESETS["dumbbell"][1])),
    "Iso-Lateral Chest Press": ((), dict(_PLATE_MANUAL)),
    "Iso-Lateral Back Row": ((), dict(_PLATE_MANUAL)),
    "Leg Press": ((), dict(_PLATE_MANUAL)),
    "Machine Hip Thrust": ((), dict(_PLATE_MANUAL)),
    "Standing Calf Raise": ((), dict(_PLATE_MANUAL)),
    "Machine Hip Abduction": ((), {}),
    "Machine Hip Adduction": ((), {}),
    "Seated Hamstring Curl": ((), {}),
    "Leg Extension": ((), {}),
}
SPLIT_MUSCLES = {"Machine Hip Abduction": (["Hip Abductors"], ["Glutes"])}
SPLIT_ROUTINES = [  # (name, exercise limit, [(exercise, sets, min reps, max reps)])
    ("Chest & Back (Machines)", 4, [("Iso-Lateral Chest Press", 4, 8, 12), ("Iso-Lateral Back Row", 4, 8, 12),
                                    ("Seated Cable Row", 3, 8, 12)]),
    ("Arms", 4, [("Cable T-Bar Curl", 4, 8, 12), ("Cable T-Bar Triceps Pushdown", 4, 10, 15),
                 ("EZ-Bar Curl", 3, 8, 12)]),
    ("Shoulders", 4, [("Seated Dumbbell Shoulder Press", 4, 6, 10), ("EZ-Bar Upright Row", 3, 10, 12),
                      ("Cable Face Pull", 4, 12, 20)]),
    ("Chest & Back (Dumbbells)", 4, [("Incline Dumbbell Press", 4, 6, 10), ("Dumbbell Pullover", 3, 10, 12),
                                     ("Single-Arm Dumbbell Row", 4, 8, 12)]),
    ("Legs", 7, [("Machine Hip Abduction", 3, 12, 15), ("Machine Hip Adduction", 3, 12, 15),
                 ("Leg Press", 4, 8, 12), ("Machine Hip Thrust", 3, 8, 12), ("Standing Calf Raise", 3, 12, 20),
                 ("Seated Hamstring Curl", 3, 10, 15), ("Leg Extension", 3, 10, 15)]),
]
# The original default templates this split replaces (archived and renamed, never deleted).
PREVIOUS_DEFAULT_ROUTINES = ("Chest & Back (Free Weights)", "Shoulders & Arms (Free Weights)", "Legs & Core",
                             "Chest & Back (Machines)", "Shoulders & Arms (Machines)")
SPLIT_PLATES = (45.0, 35.0, 25.0, 10.0, 5.0)

# Tables (and a subset of columns) a restored backup must contain.
REQUIRED_SCHEMA = {
    "muscle_groups": {"id", "name", "body_region"},
    "exercises": {"id", "name", "equipment", "tracking_type", "weight_increment", "weight_multiplier", "active"},
    "exercise_muscles": {"exercise_id", "muscle_id", "involvement"},
    "routines": {"id", "name", "sequence_order", "active"},
    "routine_exercises": {"routine_id", "exercise_id", "exercise_order", "target_sets"},
    "workout_sessions": {"id", "routine_id", "workout_date", "created_at", "completed_at", "status"},
    "session_exercises": {"id", "session_id", "exercise_id", "exercise_order", "target_sets"},
    "set_logs": {"id", "session_exercise_id", "set_number", "weight", "reps", "rir"},
    "activity_logs": {"id", "session_exercise_id", "duration_minutes", "average_heart_rate"},
}


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------

def today_local() -> date:
    return datetime.now(TZ).date()


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def to_date(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


# ---------------------------------------------------------------------------
# Connections and initialization
# ---------------------------------------------------------------------------

def get_db_path() -> Path:
    return Path(os.environ.get(DB_PATH_ENV) or DEFAULT_DB_PATH)


class Connection(sqlite3.Connection):
    """A connection acting for one signed-in user (``user_id``), or for no one (None: catalog reads,
    initialization and authentication only)."""
    user_id: Optional[int] = None
    is_admin: bool = False
    fresh_install: bool = False  # set by init_db while migrating a database it has just created


def open_connection(db_path: Optional[Path] = None, user_id: Optional[int] = None) -> Connection:
    path = Path(db_path or get_db_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10, factory=Connection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    if user_id is not None:
        row = conn.execute("SELECT is_admin FROM users WHERE id = ? AND status = 'active'", (user_id,)).fetchone()
        if row is None:
            conn.close()
            raise PermissionError("Unknown or inactive account.")
        conn.user_id, conn.is_admin = int(user_id), bool(row["is_admin"])
    return conn


@contextmanager
def connect(db_path: Optional[Path] = None, user_id: Optional[int] = None) -> Iterator[Connection]:
    conn = open_connection(db_path, user_id)
    try:
        yield conn
    finally:
        conn.close()


def uid(conn) -> int:
    """The user this connection acts for; private data is out of reach without one."""
    user = getattr(conn, "user_id", None)
    if user is None:
        raise PermissionError("Sign in required.")
    return user


def require_admin(conn) -> None:
    uid(conn)
    if not getattr(conn, "is_admin", False):
        raise PermissionError("Only an administrator can change the shared exercise catalog.")


def init_db(db_path: Optional[Path] = None) -> None:
    """Create missing tables/columns, seed defaults once, apply pending data migrations.

    Never deletes or resets records. An existing database with workout history is backed up before any
    column or data migration is applied.
    """
    path = Path(db_path or get_db_path())
    with connect(path) as conn:
        # WAL lets readers continue while one writer commits (several people using the app at once).
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        # Any database that already existed (seeded earlier) is backed up first, even without workouts:
        # it may hold routines, exercises and settings you've changed.
        existing = conn.execute("SELECT 1 FROM app_meta WHERE key = 'seeded'").fetchone()
        needs_backup = bool(existing) and bool(missing_columns(conn) or _pending_migrations(conn))
    if needs_backup:
        _pre_migration_backup(path)
    with connect(path) as conn:
        ensure_columns(conn)
        seeded = conn.execute("SELECT value FROM app_meta WHERE key = 'seeded'").fetchone()
        if not seeded:
            seed_database(conn, json.loads(SEED_PATH.read_text(encoding="utf-8")))
        conn.fresh_install = not seeded
        pending = _pending_migrations(conn)
        for name, func in DATA_MIGRATIONS:
            if name not in pending:
                continue
            if name in SELF_MANAGED_MIGRATIONS:  # runs its own transaction (table rebuilds)
                func(conn)
                with conn:
                    conn.execute("INSERT OR REPLACE INTO app_meta(key, value) VALUES (?, ?)",
                                 (f"migration:{name}", now_iso()))
                continue
            with conn:
                func(conn)
                conn.execute("INSERT OR REPLACE INTO app_meta(key, value) VALUES (?, ?)",
                             (f"migration:{name}", now_iso()))
        for sql in POST_MIGRATION_INDEXES:
            table, column = re.search(r"ON (\w+)\((\w+)", sql).groups()
            if column in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
                conn.execute(sql)
        conn.commit()


def _pending_migrations(conn) -> list[str]:
    return [name for name, _ in DATA_MIGRATIONS if not _meta(conn, f"migration:{name}")]


def _pre_migration_backup(path: Path) -> Path:
    stamp = datetime.now(TZ).strftime("%Y%m%d-%H%M%S")
    target, n = path.parent / "backups" / f"pre-migration-{stamp}.db", 1
    while target.exists():  # never overwrite an earlier pre-migration backup
        n += 1
        target = target.with_name(f"pre-migration-{stamp}-{n}.db")
    return backup_to_file(target, path)


def missing_columns(conn) -> list[tuple[str, str]]:
    out = []
    for table, column, _ in COLUMN_MIGRATIONS:
        if column not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
            out.append((table, column))
    return out


def ensure_columns(conn: sqlite3.Connection) -> None:
    for table, column, definition in COLUMN_MIGRATIONS:
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    conn.commit()


def _meta(conn, key: str) -> Optional[str]:
    row = conn.execute("SELECT value FROM app_meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _migrate_plate_loaded_v1(conn: sqlite3.Connection) -> None:
    """Mark the gym's plate-loaded machines; existing set weights are left exactly as recorded."""
    for name, layout, increment in PLATE_LOADED_V1:
        conn.execute(
            """UPDATE exercises SET loading_type = 'plate_loaded', plate_layout = ?, weight_increment = ?,
                   progression_mode = 'manual', base_resistance = 0, include_base_resistance = 0
               WHERE name = ?""",
            (layout, increment, name),
        )
    if not conn.execute("SELECT 1 FROM exercises WHERE name = ?", (MACHINE_HIP_THRUST["name"],)).fetchone():
        cols = list(MACHINE_HIP_THRUST)
        cur = conn.execute(f"INSERT INTO exercises({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                           [MACHINE_HIP_THRUST[c] for c in cols])
        muscles = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM muscle_groups")}
        if "Glutes" in muscles:
            _write_muscles(conn, cur.lastrowid, [muscles["Glutes"]],
                           [muscles["Hamstrings"]] if "Hamstrings" in muscles else [])


def _migrate_equipment_progression_v1(conn: sqlite3.Connection) -> None:
    """Replace the universal weekly rule with equipment defaults, only where the exercise still has the
    old untouched default (automatic, 7 days, 5 lb, or 0 lb for bodyweight). Customized rules, plate-loaded
    machines (already manual) and history are left alone."""
    rows = conn.execute(
        """SELECT * FROM exercises WHERE loading_type = 'standard' AND progression_mode = 'auto'
               AND progression_days = 7 AND progression_basis = 'days'
               AND weight_increment = CASE tracking_type WHEN 'bodyweight_reps' THEN 0 ELSE 5 END""").fetchall()
    for row in rows:
        key = default_preset(dict(row))
        if key is None:
            continue
        fields = preset_fields(key, dict(row))
        conn.execute(f"UPDATE exercises SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                     [*fields.values(), row["id"]])


def _migrate_face_pull_v1(conn: sqlite3.Connection) -> None:
    """Cable face pulls: rear delts primary; traps, rhomboids, external rotators secondary; selectorized
    session-based progression; replace the reverse pec deck in the machines shoulder template.
    The reverse pec deck and rear delt raises stay in the catalog; no records are deleted."""
    for name, region in NEW_MUSCLE_GROUPS:
        conn.execute("INSERT OR IGNORE INTO muscle_groups(name, body_region) VALUES (?, ?)", (name, region))
    muscles = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM muscle_groups")}
    names = (FACE_PULL, *FACE_PULL_OLD_NAMES)
    row = conn.execute(f"SELECT id, name FROM exercises WHERE name IN ({', '.join('?' * len(names))}) "
                       "ORDER BY name = ? DESC, id LIMIT 1", (*names, FACE_PULL)).fetchone()
    progression = dict(PROGRESSION_PRESETS["selectorized"][1])
    if row is None:
        fields = {"name": FACE_PULL, "equipment": "cable", "exercise_type": "isolation",
                  "tracking_type": "weight_reps", "default_sets": 3, "min_reps": 12, "max_reps": 20,
                  "weight_multiplier": 1, **progression}
        cur = conn.execute(f"INSERT INTO exercises({', '.join(fields)}) VALUES ({', '.join('?' * len(fields))})",
                           list(fields.values()))
        face_pull = cur.lastrowid
    else:
        face_pull = row["id"]
        fields = {"equipment": "cable", "default_sets": 3, "min_reps": 12, "max_reps": 20, "active": 1}
        if row["name"] != FACE_PULL:
            fields["name"] = FACE_PULL
        fields.update(progression)
        conn.execute(f"UPDATE exercises SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                     [*fields.values(), face_pull])
    primary, secondary = FACE_PULL_MUSCLES
    _write_muscles(conn, face_pull, [muscles[m] for m in primary if m in muscles],
                   [muscles[m] for m in secondary if m in muscles])

    routine, replaced = FACE_PULL_TEMPLATE
    rid = conn.execute("SELECT id FROM routines WHERE name = ?", (routine,)).fetchone()
    old = conn.execute("SELECT id FROM exercises WHERE name = ?", (replaced,)).fetchone()
    if rid and old and not conn.execute("SELECT 1 FROM routine_exercises WHERE routine_id = ? AND exercise_id = ?",
                                        (rid[0], face_pull)).fetchone():
        conn.execute("""UPDATE routine_exercises SET exercise_id = ?, target_sets = 3, min_reps = 12, max_reps = 20
                        WHERE routine_id = ? AND exercise_id = ?""", (face_pull, rid[0], old[0]))


def _unique_routine_name(conn, base: str, routine_id: Optional[int] = None, user_id: Optional[int] = None) -> str:
    """``base``, or "base 2", "base 3"... if that user (or, with no user, the shared templates) has it."""
    name, n = base, 1
    # Migrations that predate accounts run on the old routines table, which has no user_id yet.
    owned = "user_id" in {r[1] for r in conn.execute("PRAGMA table_info(routines)")}
    clash = "SELECT 1 FROM routines WHERE name = ? AND id IS NOT ?" + (" AND user_id IS ?" if owned else "")
    while conn.execute(clash, (name, routine_id, user_id) if owned else (name, routine_id)).fetchone():
        n += 1
        name = f"{base} {n}"
    return name


def _migrate_personal_split_v1(conn: sqlite3.Connection) -> None:
    """Install the personal five-day split. Retired templates are archived and renamed, never deleted;
    custom routines, history and paused workouts are untouched."""
    for name, region in SPLIT_MUSCLE_GROUPS:
        conn.execute("INSERT OR IGNORE INTO muscle_groups(name, body_region) VALUES (?, ?)", (name, region))
    muscles = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM muscle_groups")}

    def find(name: str, others=()) -> Optional[sqlite3.Row]:
        for candidate in (name, *others):
            row = conn.execute("SELECT * FROM exercises WHERE name = ?", (candidate,)).fetchone()
            if row:
                return row
        return None

    for spec in SPLIT_NEW_EXERCISES:
        if find(spec["name"], SPLIT_EXERCISES.get(spec["name"], ((),))[0]):
            continue
        fields = {k: v for k, v in spec.items() if k not in ("primary", "secondary", "copy_config_from")}
        fields.setdefault("tracking_type", "weight_reps")
        fields.setdefault("weight_multiplier", 1)
        source = find(spec.get("copy_config_from", ""))
        if source:  # same machine type: start from that machine's settings until you confirm your own
            for k in ("weight_increment", "progression_mode", "progression_basis", "progression_days",
                      "progression_sessions", "progression_review", "loading_type", "plate_layout"):
                fields[k] = source[k]
        else:
            key = default_preset({**fields, "loading_type": fields.get("loading_type", "standard")})
            fields = {**(preset_fields(key, fields) if key else {}), **fields}
        cur = conn.execute(f"INSERT INTO exercises({', '.join(fields)}) VALUES ({', '.join('?' * len(fields))})",
                           list(fields.values()))
        _write_muscles(conn, cur.lastrowid, [muscles[m] for m in spec["primary"] if m in muscles],
                       [muscles[m] for m in spec["secondary"] if m in muscles])

    ids = {}
    for name, (others, config) in SPLIT_EXERCISES.items():
        row = find(name, others)
        if row is None:
            continue
        ids[name] = row["id"]
        fields = dict(PROGRESSION_PRESETS[config][1]) if isinstance(config, str) else dict(config)
        if row["name"] != name and not find(name):
            fields["name"] = name  # e.g. Close-Grip Seated Row -> Seated Cable Row: same movement, same history
        if fields:
            conn.execute(f"UPDATE exercises SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                         [*fields.values(), row["id"]])
    for name, (primary, secondary) in SPLIT_MUSCLES.items():
        if name in ids:
            _write_muscles(conn, ids[name], [muscles[m] for m in primary if m in muscles],
                           [muscles[m] for m in secondary if m in muscles])

    for name in PREVIOUS_DEFAULT_ROUTINES:
        row = conn.execute("SELECT id FROM routines WHERE name = ?", (name,)).fetchone()
        if row:
            conn.execute("UPDATE routines SET active = 0, sequence_order = NULL, name = ? WHERE id = ?",
                         (_unique_routine_name(conn, f"{name} (previous default)", row["id"]), row["id"]))
    # Cardio & Mobility stays selectable but leaves the rotation, which is now the five-day split.
    conn.execute("UPDATE routines SET sequence_order = NULL WHERE name = 'Cardio & Mobility'")
    for order, (name, limit, items) in enumerate(SPLIT_ROUTINES, start=1):
        if any(e not in ids for e, *_ in items):
            continue
        # A routine of yours that already has this name is kept as it is; the new one gets a numbered name.
        rid = conn.execute("INSERT INTO routines(name, sequence_order, max_exercises) VALUES (?, ?, ?)",
                           (_unique_routine_name(conn, name), order, limit)).lastrowid
        _write_routine_items(conn, rid, [{"exercise_id": ids[e], "target_sets": sets, "min_reps": lo, "max_reps": hi}
                                         for e, sets, lo, hi in items])

    current = set(get_plate_denominations(conn))
    if not set(SPLIT_PLATES) <= current:  # add the gym's plates; any extra plates you listed are kept
        conn.execute("INSERT OR REPLACE INTO app_meta(key, value) VALUES ('plate_denominations', ?)",
                     (json.dumps(sorted(current | set(SPLIT_PLATES), reverse=True)),))


# Per-user equipment and progression settings (user_exercise_settings); everything else about an exercise is
# the shared catalog definition, changed only by administrators.
USER_FIELDS = ("weight_increment", "weight_multiplier", "loading_type", "plate_layout", "base_resistance",
               "include_base_resistance", "progression_mode", "progression_basis", "progression_days",
               "progression_sessions", "progression_review", "available")
OWNER_PLACEHOLDER = "owner"


def _schema_table_sql(table: str) -> str:
    """The CREATE TABLE statement for ``table`` from schema.sql (the single source of its current shape)."""
    text = SCHEMA_PATH.read_text(encoding="utf-8")
    start = text.index(f"CREATE TABLE IF NOT EXISTS {table} (")
    return text[start:text.index("\n);", start) + 3]


def _rebuild_table(conn, table: str) -> None:
    """Recreate ``table`` with its current schema.sql definition, copying every row (SQLite can't drop a
    UNIQUE constraint in place). The caller holds the transaction with foreign keys off."""
    conn.execute(_schema_table_sql(table).replace(f"CREATE TABLE IF NOT EXISTS {table} (",
                                                  f"CREATE TABLE {table}__new (", 1))
    old = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
    new = {r[1] for r in conn.execute(f"PRAGMA table_info({table}__new)")}
    cols = ", ".join(c for c in old if c in new)
    conn.execute(f"INSERT INTO {table}__new({cols}) SELECT {cols} FROM {table}")
    conn.execute(f"DROP TABLE {table}")
    conn.execute(f"ALTER TABLE {table}__new RENAME TO {table}")


def _template_specs(conn) -> list[tuple[str, Optional[int], int, list[dict]]]:
    """The default split (and Cardio & Mobility) as (name, order, limit, items), resolved by exercise name."""
    ids = {r["name"].lower(): r["id"] for r in conn.execute("SELECT id, name FROM exercises")}
    specs = []
    for order, (name, limit, items) in enumerate(SPLIT_ROUTINES, start=1):
        specs.append((name, order, limit, [{"exercise": e, "target_sets": n, "min_reps": lo, "max_reps": hi}
                                           for e, n, lo, hi in items]))
    seed = json.loads(SEED_PATH.read_text(encoding="utf-8"))
    for r in seed["routines"]:
        specs.append((r["name"], r.get("sequence_order"), MAX_EXERCISES,
                      [{"exercise": i["exercise"], "target_sets": i["sets"], "min_reps": i.get("min_reps"),
                        "max_reps": i.get("max_reps"), "target_minutes": i.get("minutes"),
                        "notes": i.get("notes", "")} for i in r["exercises"]]))
    out = []
    for name, order, limit, items in specs:
        if all(i["exercise"].lower() in ids for i in items):
            out.append((name, order, limit, [{**i, "exercise_id": ids[i["exercise"].lower()]} for i in items]))
    return out


def _install_templates(conn) -> None:
    """Shared default routines (user_id NULL) that each user can copy as a starting point."""
    if conn.execute("SELECT 1 FROM routines WHERE user_id IS NULL").fetchone():
        return
    for name, order, limit, items in _template_specs(conn):
        rid = conn.execute("INSERT INTO routines(user_id, name, sequence_order, max_exercises) VALUES (NULL, ?, ?, ?)",
                           (name, order, limit)).lastrowid
        _write_routine_items(conn, rid, items)


def _migrate_multiuser_v1(conn) -> None:
    """Accounts. Rebuild routines and bodyweight_logs so names/dates are unique per user, then:

    * a database created just now: its routines are the shared default templates;
    * an existing (single-user) database: everything recorded so far is assigned to an unclaimed owner
      account, which you claim with ``python manage.py claim-owner`` (or the setup token). Your equipment
      settings and plate list become that account's own, and shared templates are added for new users.

    One transaction with foreign keys off (required to rebuild tables); every row is copied, then
    ``PRAGMA foreign_key_check`` must come back clean before anything is committed.
    """
    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        for table in ("routines", "bodyweight_logs"):
            if "user_id" not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
                _rebuild_table(conn, table)
        if not conn.fresh_install:
            owner = conn.execute(
                "INSERT INTO users(username, display_name, password_hash, is_admin, status, created_at) "
                "VALUES (?, 'Owner', NULL, 1, 'unclaimed', ?)", (OWNER_PLACEHOLDER, now_iso())).lastrowid
            for table in ("routines", "workout_sessions", "bodyweight_logs"):
                conn.execute(f"UPDATE {table} SET user_id = ? WHERE user_id IS NULL", (owner,))
            cols = ", ".join(USER_FIELDS)
            conn.execute(f"INSERT OR IGNORE INTO user_exercise_settings(user_id, exercise_id, {cols}) "
                         f"SELECT ?, id, {cols} FROM exercises", (owner,))
            conn.execute("INSERT OR IGNORE INTO user_preferences(user_id, plate_denominations) VALUES (?, ?)",
                         (owner, _meta(conn, "plate_denominations")))
            _install_templates(conn)
        problems = conn.execute("PRAGMA foreign_key_check").fetchall()
        if problems:
            raise RuntimeError(f"Foreign key check failed after migration: {[tuple(p) for p in problems][:5]}")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


DATA_MIGRATIONS = [
    ("plate_loaded_v1", _migrate_plate_loaded_v1),
    ("equipment_progression_v1", _migrate_equipment_progression_v1),
    ("face_pull_v1", _migrate_face_pull_v1),
    ("personal_split_v1", _migrate_personal_split_v1),
    ("multiuser_v1", _migrate_multiuser_v1),
]
SELF_MANAGED_MIGRATIONS = {"multiuser_v1"}


def get_preferences(conn) -> dict:
    """This user's preferences (defaults when none were saved)."""
    row = conn.execute("SELECT * FROM user_preferences WHERE user_id = ?", (uid(conn),)).fetchone()
    return dict(row) if row else {"user_id": uid(conn), "share_performance": 0, "plate_denominations": None,
                                  "training_goals": ""}


def set_preferences(conn, **values) -> None:
    """Save this user's preferences (share_performance, plate_denominations, training_goals)."""
    allowed = {"share_performance", "plate_denominations", "training_goals"}
    if not values or set(values) - allowed:
        raise ValueError(f"Unknown preference: {sorted(set(values) - allowed)}")
    cols = list(values)
    with conn:
        conn.execute(
            f"""INSERT INTO user_preferences(user_id, {', '.join(cols)}) VALUES (?, {', '.join('?' * len(cols))})
                ON CONFLICT(user_id) DO UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in cols)}""",
            [uid(conn), *values.values()])


def get_plate_denominations(conn) -> list[float]:
    """The signed-in user's plates; without a user, the installation default."""
    raw = None
    if getattr(conn, "user_id", None) is not None:
        raw = get_preferences(conn)["plate_denominations"]
    raw = raw or _meta(conn, "plate_denominations")
    if raw:
        try:
            return [float(x) for x in json.loads(raw)]
        except (TypeError, ValueError):
            pass
    return list(plates.DEFAULT_DENOMINATIONS)


def set_plate_denominations(conn, values: list[float]) -> None:
    """Save the plates available at this user's gym."""
    values = sorted({float(v) for v in values}, reverse=True)
    if not values or any(v <= 0 for v in values):
        raise ValueError("Plate weights must be positive.")
    set_preferences(conn, plate_denominations=json.dumps(values))


def seed_database(conn: sqlite3.Connection, seed: dict) -> None:
    """Insert seed rows that are missing (matched by name) and mark the DB as seeded."""
    with conn:
        for m in seed["muscle_groups"]:
            conn.execute(
                "INSERT OR IGNORE INTO muscle_groups(name, body_region) VALUES (?, ?)",
                (m["name"], m["body_region"]),
            )
        muscles = {r["name"].lower(): r["id"] for r in conn.execute("SELECT id, name FROM muscle_groups")}

        for ex in seed["exercises"]:
            if conn.execute("SELECT 1 FROM exercises WHERE name = ?", (ex["name"],)).fetchone():
                continue
            cur = conn.execute(
                """INSERT INTO exercises(name, equipment, exercise_type, tracking_type, weight_increment,
                       default_sets, min_reps, max_reps, default_minutes, weight_multiplier, is_unilateral, notes)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (ex["name"], ex["equipment"], ex["exercise_type"], ex["tracking_type"], ex["weight_increment"],
                 ex["default_sets"], ex.get("min_reps"), ex.get("max_reps"), ex.get("default_minutes"),
                 ex["weight_multiplier"], ex.get("is_unilateral", 0), ex.get("notes", "")),
            )
            _write_muscles(conn, cur.lastrowid,
                           [muscles[n.lower()] for n in ex["primary"]],
                           [muscles[n.lower()] for n in ex.get("secondary", [])])

        exercises = {r["name"].lower(): r["id"] for r in conn.execute("SELECT id, name FROM exercises")}
        for routine in seed["routines"]:
            if conn.execute("SELECT 1 FROM routines WHERE name = ?", (routine["name"],)).fetchone():
                continue
            cur = conn.execute(
                "INSERT INTO routines(name, sequence_order, description) VALUES (?, ?, ?)",
                (routine["name"], routine.get("sequence_order"), routine.get("description", "")),
            )
            for order, item in enumerate(routine["exercises"], start=1):
                conn.execute(
                    """INSERT INTO routine_exercises(routine_id, exercise_id, exercise_order, target_sets,
                           min_reps, max_reps, target_minutes, notes) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (cur.lastrowid, exercises[item["exercise"].lower()], order, item["sets"],
                     item.get("min_reps"), item.get("max_reps"), item.get("minutes"), item.get("notes", "")),
                )
        conn.execute("INSERT OR REPLACE INTO app_meta(key, value) VALUES ('seeded', ?)", (now_iso(),))


def _write_muscles(conn, exercise_id: int, primary: list[int], secondary: list[int]) -> None:
    conn.execute("DELETE FROM exercise_muscles WHERE exercise_id = ?", (exercise_id,))
    for mid in dict.fromkeys(primary):
        conn.execute("INSERT INTO exercise_muscles VALUES (?, ?, 'primary')", (exercise_id, mid))
    for mid in dict.fromkeys(secondary):
        if mid not in primary:
            conn.execute("INSERT INTO exercise_muscles VALUES (?, ?, 'secondary')", (exercise_id, mid))


# ---------------------------------------------------------------------------
# Muscles and exercises
# ---------------------------------------------------------------------------

def list_muscle_groups(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT id, name, body_region FROM muscle_groups ORDER BY id"
    ).fetchall()
    return [dict(r) for r in rows]


EXERCISE_FIELDS = ("name", "equipment", "exercise_type", "tracking_type", "weight_increment", "default_sets",
                   "min_reps", "max_reps", "default_minutes", "weight_multiplier", "is_unilateral", "notes",
                   "loading_type", "plate_layout", "base_resistance", "include_base_resistance",
                   "progression_mode", "progression_days", "progression_basis", "progression_sessions",
                   "progression_review", "available")
# Values used when a caller omits the newer configuration fields.
EXERCISE_DEFAULTS = {"loading_type": "standard", "plate_layout": "symmetric", "base_resistance": 0.0,
                     "include_base_resistance": 0, "progression_mode": "auto", "progression_days": 7,
                     "progression_basis": "days", "progression_sessions": 3, "progression_review": 0,
                     "available": 1}


def exercise_columns(conn, alias: str = "e", settings: str = "us") -> str:
    """Select list for exercises with the user's own settings applied over the catalog defaults."""
    cols = [r[1] for r in conn.execute("PRAGMA table_info(exercises)")]
    return ", ".join(f"COALESCE({settings}.{c}, {alias}.{c}) AS {c}" if c in USER_FIELDS else f"{alias}.{c}"
                     for c in cols)


def settings_join(alias: str = "e", settings: str = "us", user: str = "?") -> str:
    return (f"LEFT JOIN user_exercise_settings {settings} "
            f"ON {settings}.exercise_id = {alias}.id AND {settings}.user_id = {user}")


def list_exercises(conn, include_archived: bool = False, region: Optional[str] = None,
                   muscle_id: Optional[int] = None, equipment: Optional[str] = None,
                   search: Optional[str] = None, available: Optional[bool] = None) -> list[dict]:
    """Catalog exercises (with this user's settings) and comma-separated primary/secondary muscle names,
    filtered and sorted by name. ``available`` True/False keeps only exercises the user marked (un)available
    at their gym; None keeps both."""
    where, params = [], [getattr(conn, "user_id", None)]
    if not include_archived:
        where.append("e.active = 1")
    if available is not None:
        where.append("COALESCE(us.available, e.available) = ?")
        params.append(int(available))
    if equipment:
        where.append("e.equipment = ?")
        params.append(equipment)
    if search:
        where.append("e.name LIKE ?")
        params.append(f"%{search.strip()}%")
    if muscle_id:
        where.append("EXISTS (SELECT 1 FROM exercise_muscles x WHERE x.exercise_id = e.id AND x.muscle_id = ?)")
        params.append(muscle_id)
    if region:
        where.append("""EXISTS (SELECT 1 FROM exercise_muscles x JOIN muscle_groups m ON m.id = x.muscle_id
                        WHERE x.exercise_id = e.id AND x.involvement = 'primary' AND m.body_region = ?)""")
        params.append(region)
    sql = f"""
        SELECT {exercise_columns(conn)},
          (SELECT group_concat(m.name, ', ') FROM exercise_muscles x JOIN muscle_groups m ON m.id = x.muscle_id
            WHERE x.exercise_id = e.id AND x.involvement = 'primary') AS primary_muscles,
          (SELECT group_concat(m.name, ', ') FROM exercise_muscles x JOIN muscle_groups m ON m.id = x.muscle_id
            WHERE x.exercise_id = e.id AND x.involvement = 'secondary') AS secondary_muscles
        FROM exercises e {settings_join()}
        {"WHERE " + " AND ".join(where) if where else ""}
        ORDER BY e.name COLLATE NOCASE"""
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def get_exercise(conn, exercise_id: int) -> Optional[dict]:
    """One exercise with this user's settings applied (catalog defaults without a user)."""
    row = conn.execute(f"SELECT {exercise_columns(conn)} FROM exercises e {settings_join()} WHERE e.id = ?",
                       (getattr(conn, "user_id", None), exercise_id)).fetchone()
    if not row:
        return None
    ex = dict(row)
    muscles = conn.execute("SELECT muscle_id, involvement FROM exercise_muscles WHERE exercise_id = ?",
                           (exercise_id,)).fetchall()
    ex["primary_ids"] = [m["muscle_id"] for m in muscles if m["involvement"] == "primary"]
    ex["secondary_ids"] = [m["muscle_id"] for m in muscles if m["involvement"] == "secondary"]
    return ex


def get_exercises_by_id(conn, ids) -> dict[int, dict]:
    ids = list({int(i) for i in ids})
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    return {r["id"]: dict(r) for r in conn.execute(
        f"SELECT {exercise_columns(conn)} FROM exercises e {settings_join()} WHERE e.id IN ({marks})",
        [getattr(conn, "user_id", None), *ids])}


def _validate_exercise(fields: dict, primary: list[int]) -> None:
    if not str(fields.get("name", "")).strip():
        raise ValueError("Exercise name is required.")
    if fields["equipment"] not in EQUIPMENT:
        raise ValueError(f"Unknown equipment: {fields['equipment']}")
    if fields["exercise_type"] not in EXERCISE_TYPES:
        raise ValueError(f"Unknown exercise type: {fields['exercise_type']}")
    if fields["tracking_type"] not in TRACKING_TYPES:
        raise ValueError(f"Unknown tracking type: {fields['tracking_type']}")
    if not primary:
        raise ValueError("Choose at least one primary muscle.")
    lo, hi = fields.get("min_reps"), fields.get("max_reps")
    if lo and hi and hi < lo:
        raise ValueError("Max reps must be at least min reps.")
    if fields["loading_type"] not in LOADING_TYPES:
        raise ValueError(f"Unknown loading type: {fields['loading_type']}")
    if fields["plate_layout"] not in plates.LAYOUTS:
        raise ValueError(f"Unknown plate layout: {fields['plate_layout']}")
    if fields["progression_mode"] not in PROGRESSION_MODES:
        raise ValueError(f"Unknown progression mode: {fields['progression_mode']}")
    if fields["progression_basis"] not in PROGRESSION_BASES:
        raise ValueError(f"Unknown progression basis: {fields['progression_basis']}")
    if not 1 <= fields["progression_days"] <= 60:
        raise ValueError("Progression interval must be 1-60 days.")
    if not 1 <= fields["progression_sessions"] <= 20:
        raise ValueError("Progression interval must be 1-20 sessions.")
    if fields["loading_type"] == "plate_loaded" and fields["tracking_type"] != "weight_reps":
        raise ValueError("Plate-loaded exercises must use weight_reps tracking.")


def _normalize_exercise(fields: dict) -> dict:
    out = {k: fields.get(k) for k in EXERCISE_FIELDS}
    for k, default in EXERCISE_DEFAULTS.items():
        if out[k] is None:
            out[k] = default
    out["name"] = str(out["name"]).strip()
    out["notes"] = out["notes"] or ""
    out["is_unilateral"] = int(bool(out["is_unilateral"]))
    out["include_base_resistance"] = int(bool(out["include_base_resistance"]))
    out["base_resistance"] = float(out["base_resistance"] or 0)
    out["progression_days"] = int(out["progression_days"])
    out["progression_sessions"] = int(out["progression_sessions"])
    out["progression_review"] = int(bool(out["progression_review"]))
    out["available"] = int(bool(out["available"]))
    return out


def create_exercise(conn, fields: dict, primary: list[int], secondary: list[int] = ()) -> int:
    """Add an exercise to the shared catalog (administrators). Its settings become everyone's defaults."""
    require_admin(conn)
    fields = _normalize_exercise(fields)
    _validate_exercise(fields, primary)
    with conn:
        cur = conn.execute(
            f"INSERT INTO exercises({', '.join(EXERCISE_FIELDS)}) VALUES ({', '.join('?' * len(EXERCISE_FIELDS))})",
            [fields[k] for k in EXERCISE_FIELDS],
        )
        _write_muscles(conn, cur.lastrowid, list(primary), list(secondary))
    return cur.lastrowid


def update_exercise(conn, exercise_id: int, fields: dict, primary: list[int], secondary: list[int] = ()) -> None:
    """Change a shared exercise definition (administrators): name, equipment, type, tracking, default
    targets, notes, muscles. Its equipment/progression fields are saved as the administrator's own
    settings, like anyone's (see ``save_exercise_settings``); other users' settings are never touched."""
    require_admin(conn)
    fields = _normalize_exercise(fields)
    _validate_exercise(fields, primary)
    catalog = [k for k in EXERCISE_FIELDS if k not in USER_FIELDS]
    with conn:
        conn.execute(f"UPDATE exercises SET {', '.join(f'{k} = ?' for k in catalog)} WHERE id = ?",
                     [fields[k] for k in catalog] + [exercise_id])
        _write_muscles(conn, exercise_id, list(primary), list(secondary))
        _upsert_settings(conn, exercise_id, {k: fields[k] for k in USER_FIELDS})


def save_exercise_settings(conn, exercise_id: int, fields: dict) -> None:
    """Save this user's own equipment and progression settings for an exercise. Shared definitions and
    other users' settings are not affected."""
    current = get_exercise(conn, exercise_id)
    if current is None:
        raise ValueError("Exercise not found.")
    merged = _normalize_exercise({**current, **{k: v for k, v in fields.items() if k in USER_FIELDS}})
    _validate_exercise(merged, current["primary_ids"] or [0])
    with conn:
        _upsert_settings(conn, exercise_id, {k: merged[k] for k in USER_FIELDS if k in fields})


def _upsert_settings(conn, exercise_id: int, values: dict) -> None:
    if not values:
        return
    cols = list(values)
    conn.execute(
        f"""INSERT INTO user_exercise_settings(user_id, exercise_id, {', '.join(cols)})
            VALUES (?, ?, {', '.join('?' * len(cols))})
            ON CONFLICT(user_id, exercise_id) DO UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in cols)}""",
        [uid(conn), exercise_id, *values.values()])


def set_exercise_active(conn, exercise_id: int, active: bool) -> None:
    """Archive or restore a shared exercise (administrators)."""
    require_admin(conn)
    with conn:
        conn.execute("UPDATE exercises SET active = ? WHERE id = ?", (int(active), exercise_id))


def set_exercise_available(conn, exercise_id: int, available: bool) -> None:
    """Mark whether this user's gym has the exercise. Never deletes anything; other users are unaffected."""
    with conn:
        _upsert_settings(conn, exercise_id, {"available": int(bool(available))})


def exercise_references(conn, exercise_id: int) -> dict[str, int]:
    """Records that depend on an exercise: recorded workouts, paused workouts (their saved JSON state,
    which has no foreign key) and saved routines."""
    row = conn.execute(
        """SELECT
             (SELECT COUNT(DISTINCT se.session_id) FROM session_exercises se WHERE se.exercise_id = :id) AS workouts,
             (SELECT COUNT(*) FROM workout_sessions s WHERE s.status = 'draft' AND s.draft_state IS NOT NULL
                AND EXISTS (SELECT 1 FROM json_each(s.draft_state, '$.exercises') j
                            WHERE json_extract(j.value, '$.exercise_id') = :id)) AS paused,
             (SELECT COUNT(DISTINCT re.routine_id) FROM routine_exercises re WHERE re.exercise_id = :id) AS routines""",
        {"id": exercise_id},
    ).fetchone()
    return dict(row)


def exercise_is_referenced(conn, exercise_id: int) -> bool:
    return any(exercise_references(conn, exercise_id).values())


def delete_exercise(conn, exercise_id: int) -> None:
    """Permanently delete an exercise nothing depends on (administrators). Exercises used by anyone's workouts
    (recorded or paused) or routines must be archived instead, which keeps every reference intact."""
    require_admin(conn)
    with conn:
        conn.execute("BEGIN IMMEDIATE")  # nothing can start referencing it between the check and the delete
        if exercise_is_referenced(conn, exercise_id):
            raise ValueError("This exercise is used by a workout or routine; archive it instead.")
        conn.execute("DELETE FROM exercises WHERE id = ?", (exercise_id,))


def alternative_exercises(conn, exercise_id: int) -> list[dict]:
    """Active exercises sharing a primary muscle (best substitutes first), excluding the exercise itself."""
    rows = conn.execute(
        """SELECT e.id, e.name, e.equipment, e.tracking_type, COUNT(*) AS shared
           FROM exercises e
           JOIN exercise_muscles x ON x.exercise_id = e.id AND x.involvement = 'primary'
           WHERE e.active = 1 AND e.id != ? AND x.muscle_id IN (
               SELECT muscle_id FROM exercise_muscles WHERE exercise_id = ? AND involvement = 'primary')
           GROUP BY e.id ORDER BY shared DESC, e.name COLLATE NOCASE""",
        (exercise_id, exercise_id),
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Routines
# ---------------------------------------------------------------------------

def list_routines(conn, include_archived: bool = False) -> list[dict]:
    """This user's routines with their exercise count and resistance (non-duration) exercise count."""
    sql = """SELECT r.*, (SELECT COUNT(*) FROM routine_exercises re WHERE re.routine_id = r.id) AS exercise_count,
                    (SELECT COUNT(*) FROM routine_exercises re JOIN exercises e ON e.id = re.exercise_id
                      WHERE re.routine_id = r.id AND e.tracking_type != 'duration') AS resistance_count
             FROM routines r WHERE r.user_id = ? {}
             ORDER BY r.sequence_order IS NULL, r.sequence_order, r.name COLLATE NOCASE"""
    rows = conn.execute(sql.format("" if include_archived else "AND r.active = 1"), (uid(conn),)).fetchall()
    return [dict(r) for r in rows]


def list_templates(conn) -> list[dict]:
    """The shared default routines anyone can copy (read-only)."""
    rows = conn.execute("""SELECT r.*, (SELECT COUNT(*) FROM routine_exercises re WHERE re.routine_id = r.id)
                               AS exercise_count
                           FROM routines r WHERE r.user_id IS NULL AND r.active = 1
                           ORDER BY r.sequence_order IS NULL, r.sequence_order, r.name COLLATE NOCASE""").fetchall()
    return [dict(r) for r in rows]


def get_routine(conn, routine_id: int) -> Optional[dict]:
    """One of this user's routines (None for anyone else's)."""
    row = conn.execute("SELECT * FROM routines WHERE id = ? AND user_id = ?", (routine_id, uid(conn))).fetchone()
    return dict(row) if row else None


def _readable_routine(conn, routine_id: int) -> bool:
    """This user's routine or a shared template."""
    return bool(conn.execute("SELECT 1 FROM routines WHERE id = ? AND (user_id = ? OR user_id IS NULL)",
                             (routine_id, uid(conn))).fetchone())


def _owned_routine(conn, routine_id: int) -> dict:
    routine = get_routine(conn, routine_id)
    if routine is None:
        raise PermissionError("Routine not found.")
    return routine


def get_routine_exercises(conn, routine_id: int) -> list[dict]:
    """A routine's exercises, for this user's routines and the shared templates only."""
    if not _readable_routine(conn, routine_id):
        return []
    rows = conn.execute(
        """SELECT re.*, e.name, e.tracking_type, e.equipment, e.active AS exercise_active
           FROM routine_exercises re JOIN exercises e ON e.id = re.exercise_id
           WHERE re.routine_id = ? ORDER BY re.exercise_order""",
        (routine_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def create_routine(conn, name: str, sequence_order: Optional[int] = None, description: str = "") -> int:
    if not name.strip():
        raise ValueError("Routine name is required.")
    with conn:
        cur = conn.execute("INSERT INTO routines(user_id, name, sequence_order, description) VALUES (?, ?, ?, ?)",
                           (uid(conn), name.strip(), sequence_order, description))
    return cur.lastrowid


def update_routine(conn, routine_id: int, name: str, sequence_order: Optional[int], active: bool,
                   description: str = "") -> None:
    if not name.strip():
        raise ValueError("Routine name is required.")
    _owned_routine(conn, routine_id)
    with conn:
        conn.execute("UPDATE routines SET name = ?, sequence_order = ?, active = ?, description = ? "
                     "WHERE id = ? AND user_id = ?",
                     (name.strip(), sequence_order, int(active), description, routine_id, uid(conn)))


def copy_default_split(conn) -> list[int]:
    """Copy the shared default routines into this user's routines (new names if any are taken)."""
    with conn:
        return _copy_templates(conn, uid(conn))


def _copy_templates(conn, user: int) -> list[int]:
    new = []
    for t in list_templates(conn):
        rid = conn.execute(
            "INSERT INTO routines(user_id, name, sequence_order, description, max_exercises) VALUES (?, ?, ?, ?, ?)",
            (user, _unique_routine_name(conn, t["name"], None, user), t["sequence_order"], t["description"],
             t["max_exercises"])).lastrowid
        items = conn.execute("SELECT * FROM routine_exercises WHERE routine_id = ? ORDER BY exercise_order",
                             (t["id"],)).fetchall()
        _write_routine_items(conn, rid, [dict(i) for i in items])
        new.append(rid)
    return new


def initialize_account(conn, user_id: int) -> None:
    """A new account's own starting data (the caller holds the transaction): its preferences, its own copy of
    the catalog's equipment and progression settings, and a copy of the default routines. History starts
    empty; nothing is shared with any other account."""
    conn.execute("INSERT OR IGNORE INTO user_preferences(user_id) VALUES (?)", (user_id,))
    cols = ", ".join(USER_FIELDS)
    conn.execute(f"INSERT OR IGNORE INTO user_exercise_settings(user_id, exercise_id, {cols}) "
                 f"SELECT ?, id, {cols} FROM exercises", (user_id,))
    _copy_templates(conn, user_id)


def resistance_count(conn, exercise_ids) -> int:
    """How many of these exercise IDs (duplicates counted) are weight or bodyweight exercises."""
    ids = [int(i) for i in exercise_ids]
    if not ids:
        return 0
    kinds = {r[0]: r[1] for r in conn.execute(
        f"SELECT id, tracking_type FROM exercises WHERE id IN ({','.join('?' * len(set(ids)))})", sorted(set(ids)))}
    return sum(1 for i in ids if kinds.get(i) != "duration")


def routine_limit(conn, routine_id: Optional[int]) -> int:
    """The exercise limit for workouts from this routine (yours or a template); the default for custom
    workouts and for anything else."""
    row = conn.execute("SELECT max_exercises FROM routines WHERE id = ? AND (user_id IS ? OR user_id IS NULL)",
                       (routine_id, getattr(conn, "user_id", None))).fetchone() if routine_id else None
    return int(row["max_exercises"]) if row else MAX_EXERCISES


def check_exercise_limit(conn, exercise_ids, limit: int = MAX_EXERCISES, what: str = "A workout") -> None:
    n = resistance_count(conn, exercise_ids)
    if n > limit:
        raise ValueError(f"{what} can have at most {limit} exercises ({n} chosen). "
                         "Cardio and mobility don't count.")


def replace_routine_exercises(conn, routine_id: int, items: list[dict]) -> None:
    """Replace one of your routines' exercise list (within the routine's exercise limit).
    Past sessions keep their own snapshots."""
    _owned_routine(conn, routine_id)
    check_exercise_limit(conn, [item["exercise_id"] for item in items], routine_limit(conn, routine_id),
                         "This routine")
    with conn:
        _write_routine_items(conn, routine_id, items)


def _write_routine_items(conn, routine_id: int, items: list[dict]) -> None:
    """Rewrite a routine's exercise rows (inside the caller's transaction)."""
    for item in items:
        lo, hi = _opt_int(item.get("min_reps")), _opt_int(item.get("max_reps"))
        if lo is not None and hi is not None and hi < lo:
            raise ValueError("Max reps must be at least min reps.")
        if not 1 <= int(item["target_sets"]) <= 20:
            raise ValueError("Sets must be between 1 and 20.")
    conn.execute("DELETE FROM routine_exercises WHERE routine_id = ?", (routine_id,))
    for order, item in enumerate(items, start=1):
        conn.execute(
            """INSERT INTO routine_exercises(routine_id, exercise_id, exercise_order, target_sets,
                   min_reps, max_reps, target_minutes, notes) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (routine_id, int(item["exercise_id"]), order, int(item["target_sets"]),
             _opt_int(item.get("min_reps")), _opt_int(item.get("max_reps")),
             _opt_float(item.get("target_minutes")), item.get("notes") or ""),
        )


def _check_routine_name(conn, name: str, routine_id: Optional[int]) -> str:
    name = (name or "").strip()
    if not name:
        raise ValueError("Routine name is required.")
    clash = conn.execute("SELECT id FROM routines WHERE name = ? AND user_id = ? AND id IS NOT ?",
                         (name, uid(conn), routine_id)).fetchone()
    if clash:
        raise ValueError(f"A routine named '{name}' already exists.")
    return name


def save_routine(conn, routine_id: Optional[int], name: str, items: list[dict],
                 max_exercises: Optional[int] = None) -> int:
    """Create (``routine_id`` None) or update one of your routines: name, exercise limit and exercises, in
    one transaction. ``max_exercises`` None keeps the current limit (the default for a new routine).
    Past workouts keep their own snapshots and are never changed."""
    if routine_id is not None:
        _owned_routine(conn, routine_id)
    name = _check_routine_name(conn, name, routine_id)
    limit = routine_limit(conn, routine_id) if max_exercises is None else int(max_exercises)
    if not LIMIT_RANGE[0] <= limit <= LIMIT_RANGE[1]:
        raise ValueError(f"The exercise limit must be between {LIMIT_RANGE[0]} and {LIMIT_RANGE[1]}.")
    check_exercise_limit(conn, [item["exercise_id"] for item in items], limit, "This routine")
    with conn:
        if routine_id is None:
            routine_id = conn.execute("INSERT INTO routines(user_id, name, max_exercises) VALUES (?, ?, ?)",
                                      (uid(conn), name, limit)).lastrowid
        else:
            conn.execute("UPDATE routines SET name = ?, max_exercises = ? WHERE id = ? AND user_id = ?",
                         (name, limit, routine_id, uid(conn)))
        _write_routine_items(conn, routine_id, items)
    return routine_id


def duplicate_routine(conn, routine_id: int) -> int:
    """Copy one of your routines and its exercises under a new name ("<name> (copy)", "(copy 2)", ...)."""
    src = _owned_routine(conn, routine_id)
    base, n = f"{src['name']} (copy)", 1
    name = base
    while conn.execute("SELECT 1 FROM routines WHERE name = ? AND user_id = ?", (name, uid(conn))).fetchone():
        n += 1
        name = f"{src['name']} (copy {n})"
    with conn:
        new_id = conn.execute("INSERT INTO routines(user_id, name, description, max_exercises) VALUES (?, ?, ?, ?)",
                              (uid(conn), name, src["description"], src["max_exercises"])).lastrowid
        _write_routine_items(conn, new_id, get_routine_exercises(conn, routine_id))
    return new_id


def delete_routine(conn, routine_id: int) -> None:
    """Remove one of your routines. Past workouts are never changed: a routine that recorded workouts point to
    is hidden (archived, renamed so its name can be reused, taken out of rotation) instead of deleted,
    so those workouts keep their routine link and name snapshot."""
    routine = get_routine(conn, routine_id)
    if routine is None:
        return
    used = conn.execute("SELECT 1 FROM workout_sessions WHERE routine_id = ? LIMIT 1", (routine_id,)).fetchone()
    with conn:
        if not used:
            conn.execute("DELETE FROM routines WHERE id = ? AND user_id = ?", (routine_id, uid(conn)))
            return
        name, n = f"{routine['name']} (deleted {today_local().isoformat()})", 1
        while conn.execute("SELECT 1 FROM routines WHERE name = ? AND user_id = ? AND id != ?",
                           (name, uid(conn), routine_id)).fetchone():
            n += 1
            name = f"{routine['name']} (deleted {today_local().isoformat()}, {n})"
        conn.execute("UPDATE routines SET active = 0, sequence_order = NULL, name = ? WHERE id = ? AND user_id = ?",
                     (name, routine_id, uid(conn)))


def next_routine(conn) -> Optional[dict]:
    """Your next routine in the rotation after your latest completed standard (non-custom) session.

    Sessions are ordered by workout date, then ID. Custom workouts never advance the rotation.
    """
    user = uid(conn)
    rotation = conn.execute(
        "SELECT * FROM routines WHERE user_id = ? AND active = 1 AND sequence_order IS NOT NULL "
        "ORDER BY sequence_order, id", (user,)).fetchall()
    if not rotation:
        return None
    last = conn.execute(
        """SELECT r.sequence_order, r.id FROM workout_sessions s JOIN routines r ON r.id = s.routine_id
           WHERE s.user_id = ? AND s.status = 'completed' AND r.sequence_order IS NOT NULL
             AND """ + performed_sql() + """
           ORDER BY s.workout_date DESC, s.id DESC LIMIT 1""", (user,)
    ).fetchone()
    if last is None:
        return dict(rotation[0])
    for r in rotation:
        if (r["sequence_order"], r["id"]) > (last["sequence_order"], last["id"]):
            return dict(r)
    return dict(rotation[0])


# ---------------------------------------------------------------------------
# Workout sessions
# ---------------------------------------------------------------------------

def check_workout_date(workout_date) -> str:
    d = to_date(workout_date)
    if d > today_local():
        raise ValueError("Workout date cannot be in the future.")
    return d.isoformat()


def workout_items(conn, routine_id: Optional[int], item_ids: Optional[list[int]] = None) -> tuple[str, list[dict]]:
    """Name and items (routine order) for a workout started from a routine, or a custom workout.

    ``item_ids`` (routine_exercises IDs) picks which of the routine's exercises to do today. A routine over
    the exercise limit needs such a selection; the routine itself is not changed.
    """
    if routine_id is None:
        return "Custom workout", []
    routine = conn.execute("SELECT name FROM routines WHERE id = ? AND user_id = ?",
                           (routine_id, uid(conn))).fetchone()
    if not routine:
        raise ValueError("Routine not found.")
    name = routine["name"]
    items = get_routine_exercises(conn, routine_id)
    if item_ids is not None:
        items = [i for i in items if i["id"] in set(item_ids)]
    n, limit = resistance_count(conn, [i["exercise_id"] for i in items]), routine_limit(conn, routine_id)
    if n > limit:
        raise ValueError(f"{name} has {n} exercises; choose up to {limit} for this workout.")
    return name, items


def create_session(conn, workout_date, routine_id: Optional[int] = None, notes: str = "",
                   item_ids: Optional[list[int]] = None) -> int:
    """Insert a draft session with the routine's exercises and targets (see ``workout_items``).

    The app itself keeps a workout in memory until it is finished or paused (``finish_workout``,
    ``pause_workout``); this direct insert is for scripts and tests.
    """
    iso = check_workout_date(workout_date)
    now = now_iso()
    name, items = workout_items(conn, routine_id, item_ids)
    with conn:
        cur = conn.execute(
            """INSERT INTO workout_sessions(user_id, routine_id, routine_name, workout_date, created_at, updated_at,
                   notes) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (uid(conn), routine_id, name, iso, now, now, notes),
        )
        session_id = cur.lastrowid
        for order, item in enumerate(items, start=1):
            conn.execute(
                """INSERT INTO session_exercises(session_id, exercise_id, exercise_order, target_sets,
                       min_reps, max_reps, target_minutes, notes) VALUES (?, ?, ?, ?, ?, ?, ?, '')""",
                (session_id, item["exercise_id"], order, item["target_sets"], item["min_reps"],
                 item["max_reps"], item["target_minutes"]),
            )
    return session_id


def get_session(conn, session_id: int) -> Optional[dict]:
    """One of this user's workouts (None for anyone else's)."""
    row = conn.execute("SELECT * FROM workout_sessions WHERE id = ? AND user_id = ?",
                       (session_id, uid(conn))).fetchone()
    if not row:
        return None
    session = dict(row)
    exercises = conn.execute(
        """SELECT se.*, e.name, e.tracking_type, e.equipment, e.weight_multiplier, e.is_unilateral, e.loading_type
           FROM session_exercises se JOIN exercises e ON e.id = se.exercise_id
           WHERE se.session_id = ? ORDER BY se.exercise_order""",
        (session_id,),
    ).fetchall()
    session["exercises"] = []
    for ex in exercises:
        item = dict(ex)
        item["sets"] = [{**dict(s), "plate_config": plates.loads(s["plate_config"])} for s in conn.execute(
            "SELECT set_number, weight, reps, rir, plate_config FROM set_logs WHERE session_exercise_id = ? "
            "ORDER BY set_number",
            (ex["id"],),
        )]
        act = conn.execute(
            "SELECT duration_minutes, average_heart_rate, notes FROM activity_logs WHERE session_exercise_id = ?",
            (ex["id"],),
        ).fetchone()
        item["activity"] = dict(act) if act else None
        session["exercises"].append(item)
    return session


def valid_set(s: dict) -> bool:
    """A set counts as logged when it has a weight (0 allowed for bodyweight) and at least one rep."""
    return s.get("weight") is not None and s.get("reps") is not None and s["weight"] >= 0 and s["reps"] >= 1


def valid_activity(a: Optional[dict]) -> bool:
    return bool(a) and a.get("duration_minutes") is not None and a["duration_minutes"] > 0


def count_logged(exercises: list[dict]) -> int:
    """Number of valid sets plus activities in a session payload (skipped exercises excluded)."""
    total = 0
    for ex in exercises:
        if ex.get("skipped"):
            continue
        total += sum(1 for s in ex.get("sets") or [] if valid_set(s))
        total += 1 if valid_activity(ex.get("activity")) else 0
    return total


def save_session(conn, session_id: int, workout_date, notes: str, exercises: list[dict],
                 complete: bool = False) -> None:
    """Replace a session's contents in one transaction (idempotent, so reruns never duplicate rows).

    ``exercises`` items: exercise_id, target_sets, min_reps, max_reps, target_minutes, skipped, notes,
    sets [{set_number?, weight, reps, rir, plate_config?}], activity {duration_minutes, average_heart_rate, notes} | None.
    Incomplete sets/activities are not stored. ``complete=True`` marks a draft completed; an already
    completed session stays completed.
    """
    iso = check_workout_date(workout_date)
    _session_status(conn, session_id)  # someone else's workout: PermissionError
    current = conn.execute("SELECT status, completed_at FROM workout_sessions WHERE id = ? AND user_id = ?",
                           (session_id, uid(conn))).fetchone()
    if not current:
        raise ValueError("Session not found.")
    completed = complete or current["status"] == "completed"
    if completed and count_logged(exercises) == 0:
        raise ValueError("Log at least one set or activity before completing the workout.")
    if current["status"] == "draft" and complete:  # recorded history is never blocked from being edited
        routine = conn.execute("SELECT routine_id FROM workout_sessions WHERE id = ?", (session_id,)).fetchone()
        check_exercise_limit(conn, [ex["exercise_id"] for ex in exercises if not ex.get("skipped")],
                             routine_limit(conn, routine["routine_id"]))
    now = now_iso()
    with conn:
        conn.execute(
            """UPDATE workout_sessions SET workout_date = ?, notes = ?, updated_at = ?, status = ?,
                   completed_at = ?, draft_state = NULL WHERE id = ? AND user_id = ?""",
            (iso, notes or "", now, "completed" if completed else "draft",
             (current["completed_at"] or now) if completed else None, session_id, uid(conn)),
        )
        _write_exercises(conn, session_id, exercises)


def _write_exercises(conn, session_id: int, exercises: list[dict]) -> None:
    """Replace a session's exercises, valid sets and activities (caller holds the transaction)."""
    conn.execute("DELETE FROM session_exercises WHERE session_id = ?", (session_id,))
    for order, ex in enumerate(exercises, start=1):
        cur = conn.execute(
            """INSERT INTO session_exercises(session_id, exercise_id, exercise_order, target_sets, min_reps,
                   max_reps, target_minutes, skipped, notes) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (session_id, int(ex["exercise_id"]), order, max(1, int(ex.get("target_sets") or 1)),
             _opt_int(ex.get("min_reps")), _opt_int(ex.get("max_reps")), _opt_float(ex.get("target_minutes")),
             int(bool(ex.get("skipped"))), ex.get("notes") or ""),
        )
        if ex.get("skipped"):
            continue
        for idx, s in enumerate(ex.get("sets") or [], start=1):
            if valid_set(s):
                conn.execute(
                    """INSERT INTO set_logs(session_exercise_id, set_number, weight, reps, rir, plate_config)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (cur.lastrowid, int(s.get("set_number") or idx), float(s["weight"]), int(s["reps"]),
                     _opt_float(s.get("rir")), plates.dumps(s.get("plate_config"))),
                )
        act = ex.get("activity")
        if valid_activity(act):
            conn.execute(
                """INSERT INTO activity_logs(session_exercise_id, duration_minutes, average_heart_rate, notes)
                   VALUES (?, ?, ?, ?)""",
                (cur.lastrowid, float(act["duration_minutes"]), _opt_int(act.get("average_heart_rate")),
                 act.get("notes") or ""),
            )


def performed_exercises(exercises: list[dict]) -> list[dict]:
    """Exercises in a payload that were actually done: not skipped, with a valid set or activity."""
    return [ex for ex in exercises if not ex.get("skipped")
            and (any(valid_set(s) for s in ex.get("sets") or []) or valid_activity(ex.get("activity")))]


def _session_status(conn, session_id: Optional[int]) -> Optional[str]:
    """Status of one of this user's sessions; None if there is no such session (e.g. deleted). A session that
    belongs to someone else raises PermissionError: it is never read, changed or replaced."""
    if session_id is None:
        return None
    row = conn.execute("SELECT status, user_id FROM workout_sessions WHERE id = ?", (session_id,)).fetchone()
    if row is None:
        return None
    if row["user_id"] != uid(conn):
        raise PermissionError("Workout not found.")
    return row["status"]


def _existing_routine(conn, routine_id: Optional[int]) -> Optional[int]:
    """The routine ID if it is still one of yours (a routine can be deleted while a workout is in memory)."""
    if routine_id and conn.execute("SELECT 1 FROM routines WHERE id = ? AND user_id = ?",
                                   (routine_id, uid(conn))).fetchone():
        return routine_id
    return None


def finish_workout(conn, session_id: Optional[int], workout_date, notes: str, exercises: list[dict],
                   routine_id: Optional[int] = None, routine_name: str = "Custom workout") -> Optional[int]:
    """Complete a workout in one transaction and return its ID.

    Only performed exercises and their valid sets/activities are stored; empty rows and unperformed or
    skipped exercises are dropped. ``session_id`` is None for a workout that was never saved; a paused
    draft (or a completed workout being edited) is updated in place, so finishing again never creates a
    second record. With nothing logged, nothing is saved: a paused draft is deleted and None returned, while
    a completed workout raises instead (delete it from History).
    """
    iso = check_workout_date(workout_date)
    status = _session_status(conn, session_id)
    done = performed_exercises(exercises)
    if not done:
        if status == "completed":
            raise ValueError("A completed workout needs at least one logged set or activity; delete it instead.")
        if status == "draft":
            delete_session(conn, session_id)
        return None
    if status != "completed":  # recorded history is never blocked from being edited
        check_exercise_limit(conn, [ex["exercise_id"] for ex in done], routine_limit(conn, routine_id))
    now = now_iso()
    with conn:
        if status is None:
            session_id = conn.execute(
                """INSERT INTO workout_sessions(user_id, routine_id, routine_name, workout_date, created_at,
                       updated_at, completed_at, status, notes) VALUES (?, ?, ?, ?, ?, ?, ?, 'completed', ?)""",
                (uid(conn), _existing_routine(conn, routine_id), routine_name, iso, now, now, now, notes or ""),
            ).lastrowid
        else:
            conn.execute(
                """UPDATE workout_sessions SET workout_date = ?, notes = ?, updated_at = ?, status = 'completed',
                       completed_at = COALESCE(completed_at, ?), draft_state = NULL WHERE id = ? AND user_id = ?""",
                (iso, notes or "", now, now, session_id, uid(conn)),
            )
        _write_exercises(conn, session_id, done)
    return session_id


def pause_workout(conn, session_id: Optional[int], workout_date, notes: str, state: dict,
                  routine_id: Optional[int] = None, routine_name: str = "Custom workout") -> int:
    """Save an unfinished workout to resume later and return its ID (one transaction).

    ``state`` is the editor's full in-progress workout (see ``editor.draft_state``), stored as JSON so
    unfinished rows and exercises survive. Pausing again updates the same draft. Paused workouts have no
    set records, so they never reach history, analytics or progression.
    """
    iso = check_workout_date(workout_date)
    status = _session_status(conn, session_id)
    if status == "completed":
        raise ValueError("A completed workout cannot be paused.")
    payload = json.dumps(state)
    now = now_iso()
    with conn:
        if status is None:
            session_id = conn.execute(
                """INSERT INTO workout_sessions(user_id, routine_id, routine_name, workout_date, created_at,
                       updated_at, notes, draft_state) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (uid(conn), _existing_routine(conn, routine_id), routine_name, iso, now, now, notes or "", payload),
            ).lastrowid
        else:
            conn.execute("UPDATE workout_sessions SET workout_date = ?, notes = ?, updated_at = ?, draft_state = ? "
                         "WHERE id = ? AND user_id = ?", (iso, notes or "", now, payload, session_id, uid(conn)))
        # Drafts from earlier versions kept rows in session_exercises; the saved state now holds everything.
        conn.execute("DELETE FROM session_exercises WHERE session_id = ?", (session_id,))
    return session_id


def get_draft_state(conn, session_id: int) -> Optional[dict]:
    row = conn.execute("SELECT draft_state FROM workout_sessions WHERE id = ? AND user_id = ? AND status = 'draft'",
                       (session_id, uid(conn))).fetchone()
    return json.loads(row["draft_state"]) if row and row["draft_state"] else None


def draft_progress(state: dict) -> tuple[int, int]:
    """(exercises with something logged, logged sets + activities) in a paused workout's state."""
    exercises = logged = 0
    for ex in state.get("exercises") or []:
        if ex.get("skipped"):
            continue
        act = ex.get("activity") or {}
        n = sum(1 for r in ex.get("rows") or [] if valid_set(r))
        n += 1 if ex.get("tracking_type") == "duration" and act.get("done") and \
            valid_activity({"duration_minutes": act.get("minutes")}) else 0
        exercises += 1 if n else 0
        logged += n
    return exercises, logged


def list_paused(conn) -> list[dict]:
    """Paused (draft) workouts, newest first, with how many exercises and sets have been logged."""
    rows = conn.execute(
        """SELECT s.id, s.routine_id, s.routine_name, s.workout_date, s.updated_at, s.draft_state,
             (SELECT COUNT(DISTINCT se.id) FROM session_exercises se WHERE se.session_id = s.id
                AND (EXISTS (SELECT 1 FROM set_logs l WHERE l.session_exercise_id = se.id)
                     OR EXISTS (SELECT 1 FROM activity_logs a WHERE a.session_exercise_id = se.id))) AS ex_rows,
             (SELECT COUNT(*) FROM set_logs l JOIN session_exercises se ON se.id = l.session_exercise_id
                WHERE se.session_id = s.id)
             + (SELECT COUNT(*) FROM activity_logs a JOIN session_exercises se ON se.id = a.session_exercise_id
                WHERE se.session_id = s.id) AS logged_rows
           FROM workout_sessions s WHERE s.user_id = ? AND s.status = 'draft'
           ORDER BY s.workout_date DESC, s.id DESC""", (uid(conn),)
    ).fetchall()
    out = []
    for r in rows:
        item = dict(r)
        state = item.pop("draft_state")
        if state:  # saved with Pause & save
            item["exercises_logged"], item["sets_logged"] = draft_progress(json.loads(state))
        else:  # draft left by an earlier version, stored as rows
            item["exercises_logged"], item["sets_logged"] = item["ex_rows"], item["logged_rows"]
        del item["ex_rows"], item["logged_rows"]
        out.append(item)
    return out


def performed_sql(alias: str = "s") -> str:
    """SQL condition: the session has at least one logged set or activity. Completed workouts without one
    (left by earlier versions) are kept in the database but excluded from history and statistics."""
    return f"""(EXISTS (SELECT 1 FROM session_exercises pe JOIN set_logs pl ON pl.session_exercise_id = pe.id
                        WHERE pe.session_id = {alias}.id)
             OR EXISTS (SELECT 1 FROM session_exercises pe JOIN activity_logs pa ON pa.session_exercise_id = pe.id
                        WHERE pe.session_id = {alias}.id))"""


def empty_sessions(conn) -> list[dict]:
    """Records with nothing logged that earlier versions created: completed workouts without sets or
    activities, and drafts auto-saved when a workout was started. Workouts saved with Pause & save are
    not included (they may be legitimately empty), nor is anything with a logged set or activity."""
    rows = conn.execute(
        f"""SELECT s.id, s.routine_name, s.workout_date, s.status FROM workout_sessions s
            WHERE s.user_id = ? AND NOT {performed_sql()} AND (s.status = 'completed' OR s.draft_state IS NULL)
            ORDER BY s.workout_date, s.id""", (uid(conn),)
    ).fetchall()
    return [dict(r) for r in rows]


def delete_empty_sessions(conn, session_ids: list[int]) -> int:
    """Delete the given sessions that are still empty (checked again inside the transaction)."""
    with conn:
        empty = {r["id"] for r in empty_sessions(conn)}
        targets = [i for i in session_ids if i in empty]
        conn.executemany("DELETE FROM workout_sessions WHERE id = ? AND user_id = ?", [(i, uid(conn)) for i in targets])
    return len(targets)


def delete_session(conn, session_id: int) -> None:
    """Delete one of your sessions; its exercises, sets and activities cascade. Nothing else is touched."""
    _session_status(conn, session_id)  # someone else's workout: PermissionError
    with conn:
        conn.execute("DELETE FROM workout_sessions WHERE id = ? AND user_id = ?", (session_id, uid(conn)))


def list_sessions(conn, start=None, end=None, routine_id=None, exercise_id=None, status: Optional[str] = "completed",
                  custom_only: bool = False) -> list[dict]:
    """Your sessions newest first with set/activity counts. Filters combine with AND."""
    where, params = ["s.user_id = ?"], [uid(conn)]
    if status:
        where.append("s.status = ?")
        params.append(status)
    if status == "completed":
        where.append(performed_sql())
    if start:
        where.append("s.workout_date >= ?")
        params.append(to_date(start).isoformat())
    if end:
        where.append("s.workout_date <= ?")
        params.append(to_date(end).isoformat())
    if custom_only:
        where.append("s.routine_id IS NULL")
    elif routine_id:
        where.append("s.routine_id = ?")
        params.append(routine_id)
    if exercise_id:
        where.append("EXISTS (SELECT 1 FROM session_exercises x WHERE x.session_id = s.id AND x.exercise_id = ?)")
        params.append(exercise_id)
    sql = f"""
        SELECT s.*,
          (SELECT COUNT(*) FROM set_logs l JOIN session_exercises se ON se.id = l.session_exercise_id
            WHERE se.session_id = s.id) AS set_count,
          (SELECT COUNT(*) FROM activity_logs a JOIN session_exercises se ON se.id = a.session_exercise_id
            WHERE se.session_id = s.id) AS activity_count,
          (SELECT COUNT(*) FROM session_exercises se WHERE se.session_id = s.id) AS exercise_count
        FROM workout_sessions s
        {"WHERE " + " AND ".join(where) if where else ""}
        ORDER BY s.workout_date DESC, s.id DESC"""
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def latest_completed_session(conn) -> Optional[dict]:
    rows = list_sessions(conn)
    return rows[0] if rows else None


# ---------------------------------------------------------------------------
# Bodyweight
# ---------------------------------------------------------------------------

def log_bodyweight(conn, log_date, weight: float, notes: str = "") -> None:
    iso = to_date(log_date).isoformat()
    if to_date(iso) > today_local():
        raise ValueError("Date cannot be in the future.")
    with conn:
        conn.execute(
            """INSERT INTO bodyweight_logs(user_id, log_date, weight, notes) VALUES (?, ?, ?, ?)
               ON CONFLICT(user_id, log_date) DO UPDATE SET weight = excluded.weight, notes = excluded.notes""",
            (uid(conn), iso, float(weight), notes),
        )


def list_bodyweight(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM bodyweight_logs WHERE user_id = ? ORDER BY log_date",
                                          (uid(conn),))]


def delete_bodyweight(conn, log_id: int) -> None:
    with conn:
        conn.execute("DELETE FROM bodyweight_logs WHERE id = ? AND user_id = ?", (log_id, uid(conn)))


# ---------------------------------------------------------------------------
# Backup and restore
# ---------------------------------------------------------------------------

def backup_to_bytes(db_path: Optional[Path] = None) -> bytes:
    """Consistent snapshot of the live database via the SQLite online backup API."""
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "backup.db"
        with connect(db_path) as src:
            dst = sqlite3.connect(str(target))
            try:
                src.backup(dst)
            finally:
                dst.close()
        return target.read_bytes()


def backup_to_file(target: Path, db_path: Optional[Path] = None) -> Path:
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(backup_to_bytes(db_path))
    return target


def validate_backup(path: Path) -> tuple[bool, str]:
    """Check that a file is a healthy SQLite database with this app's schema."""
    path = Path(path)
    with open(path, "rb") as fh:
        if fh.read(16) != b"SQLite format 3\x00":
            return False, "Not a SQLite database file."
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            result = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if result != "ok":
                return False, f"Integrity check failed: {result}"
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            missing = sorted(set(REQUIRED_SCHEMA) - tables)
            if missing:
                return False, "Missing tables: " + ", ".join(missing)
            for table, cols in REQUIRED_SCHEMA.items():
                have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
                if cols - have:
                    return False, f"Table {table} is missing columns: {', '.join(sorted(cols - have))}"
            if conn.execute("PRAGMA foreign_key_check").fetchone():
                return False, "Foreign key check failed."
            sessions = conn.execute("SELECT COUNT(*) FROM workout_sessions").fetchone()[0]
            exercises = conn.execute("SELECT COUNT(*) FROM exercises").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        return False, f"Could not read database: {exc}"
    return True, f"Valid backup: {exercises} exercises, {sessions} sessions."


def restore_from_bytes(data: bytes, db_path: Optional[Path] = None, backup_dir: Optional[Path] = None) -> Path:
    """Validate an uploaded backup, save a pre-restore copy, then replace the live database.

    Returns the pre-restore backup path. Raises ValueError (live DB untouched) if validation fails.
    """
    db_path = Path(db_path or get_db_path())
    backup_dir = Path(backup_dir or db_path.parent / "backups")
    with tempfile.TemporaryDirectory() as tmp:
        candidate = Path(tmp) / "upload.db"
        candidate.write_bytes(data)
        ok, message = validate_backup(candidate)
        if not ok:
            raise ValueError(message)

        stamp = datetime.now(TZ).strftime("%Y%m%d-%H%M%S")
        pre_restore = backup_dir / f"pre-restore-{stamp}.db"
        if db_path.exists():
            backup_to_file(pre_restore, db_path)

        # Copy into the live file through the backup API: atomic from SQLite's point of view.
        src = sqlite3.connect(str(candidate))
        try:
            with connect(db_path) as dst:
                src.backup(dst)
        finally:
            src.close()
    init_db(db_path)  # adds any tables introduced after the backup was taken
    return pre_restore


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _opt_int(value) -> Optional[int]:
    if value is None or value == "" or (isinstance(value, float) and value != value):
        return None
    return int(value)


def _opt_float(value) -> Optional[float]:
    if value is None or value == "" or (isinstance(value, float) and value != value):
        return None
    return float(value)


def table_counts(conn) -> dict[str, int]:
    """Row counts for the whole database (all users); for administration and tests."""
    names = ["exercises", "routines", "workout_sessions", "set_logs", "activity_logs", "bodyweight_logs"]
    return {n: conn.execute(f"SELECT COUNT(*) FROM {n}").fetchone()[0] for n in names}


def user_counts(conn) -> dict[str, int]:
    """This user's completed workouts and logged sets."""
    user = uid(conn)
    return {
        "workouts": conn.execute(f"SELECT COUNT(*) FROM workout_sessions s WHERE s.user_id = ? "
                                 f"AND s.status = 'completed' AND {performed_sql()}", (user,)).fetchone()[0],
        "sets": conn.execute("SELECT COUNT(*) FROM set_logs l "
                             "JOIN session_exercises se ON se.id = l.session_exercise_id "
                             "JOIN workout_sessions s ON s.id = se.session_id "
                             "WHERE s.user_id = ? AND s.status = 'completed'", (user,)).fetchone()[0],
    }
