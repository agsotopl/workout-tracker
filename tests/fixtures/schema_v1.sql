-- Personal Hypertrophy Tracker schema (SQLite).
-- Every statement is idempotent so it can run on each launch without touching data.
-- Weights are pounds. Dates are ISO 'YYYY-MM-DD' in America/Puerto_Rico local time.

CREATE TABLE IF NOT EXISTS app_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS muscle_groups (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE COLLATE NOCASE,
    body_region TEXT NOT NULL
        CHECK (body_region IN ('Chest', 'Back', 'Shoulders', 'Arms', 'Legs', 'Core', 'Conditioning'))
);

CREATE TABLE IF NOT EXISTS exercises (
    id                INTEGER PRIMARY KEY,
    name              TEXT NOT NULL UNIQUE COLLATE NOCASE CHECK (length(trim(name)) > 0),
    equipment         TEXT NOT NULL
        CHECK (equipment IN ('barbell', 'dumbbell', 'machine', 'cable', 'bodyweight', 'other')),
    exercise_type     TEXT NOT NULL CHECK (exercise_type IN ('compound', 'isolation', 'cardio', 'mobility')),
    -- weight_reps: external load x reps. bodyweight_reps: reps with optional added load.
    -- duration: minutes (cardio, mobility, holds).
    tracking_type     TEXT NOT NULL CHECK (tracking_type IN ('weight_reps', 'bodyweight_reps', 'duration')),
    -- Load added per progression step, in the same convention the load is logged
    -- (per dumbbell, barbell total, machine/cable stack). 0 disables auto-progression.
    weight_increment  REAL NOT NULL DEFAULT 5 CHECK (weight_increment >= 0 AND weight_increment <= 100),
    default_sets      INTEGER NOT NULL DEFAULT 3 CHECK (default_sets BETWEEN 1 AND 20),
    min_reps          INTEGER CHECK (min_reps IS NULL OR min_reps >= 1),
    max_reps          INTEGER CHECK (max_reps IS NULL OR max_reps >= 1),
    default_minutes   REAL CHECK (default_minutes IS NULL OR default_minutes > 0),
    -- Volume = weight x reps x weight_multiplier (e.g. 2 for a pair of dumbbells, or
    -- for unilateral work where reps are logged per side).
    weight_multiplier REAL NOT NULL DEFAULT 1 CHECK (weight_multiplier > 0 AND weight_multiplier <= 10),
    is_unilateral     INTEGER NOT NULL DEFAULT 0 CHECK (is_unilateral IN (0, 1)),
    notes             TEXT NOT NULL DEFAULT '',
    active            INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    CHECK (min_reps IS NULL OR max_reps IS NULL OR max_reps >= min_reps)
);

CREATE TABLE IF NOT EXISTS exercise_muscles (
    exercise_id INTEGER NOT NULL REFERENCES exercises(id) ON DELETE CASCADE,
    muscle_id   INTEGER NOT NULL REFERENCES muscle_groups(id) ON DELETE RESTRICT,
    involvement TEXT NOT NULL CHECK (involvement IN ('primary', 'secondary')),
    PRIMARY KEY (exercise_id, muscle_id)
);
CREATE INDEX IF NOT EXISTS idx_exercise_muscles_muscle ON exercise_muscles(muscle_id, involvement);

CREATE TABLE IF NOT EXISTS routines (
    id             INTEGER PRIMARY KEY,
    name           TEXT NOT NULL UNIQUE COLLATE NOCASE CHECK (length(trim(name)) > 0),
    -- Position in the rotation. NULL keeps an active routine selectable but out of rotation.
    sequence_order INTEGER CHECK (sequence_order IS NULL OR sequence_order >= 1),
    description    TEXT NOT NULL DEFAULT '',
    active         INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1))
);

CREATE TABLE IF NOT EXISTS routine_exercises (
    id             INTEGER PRIMARY KEY,
    routine_id     INTEGER NOT NULL REFERENCES routines(id) ON DELETE CASCADE,
    exercise_id    INTEGER NOT NULL REFERENCES exercises(id) ON DELETE RESTRICT,
    exercise_order INTEGER NOT NULL CHECK (exercise_order >= 1),
    target_sets    INTEGER NOT NULL CHECK (target_sets BETWEEN 1 AND 20),
    min_reps       INTEGER CHECK (min_reps IS NULL OR min_reps >= 1),
    max_reps       INTEGER CHECK (max_reps IS NULL OR max_reps >= 1),
    target_minutes REAL CHECK (target_minutes IS NULL OR target_minutes > 0),
    notes          TEXT NOT NULL DEFAULT '',
    UNIQUE (routine_id, exercise_order),
    CHECK (min_reps IS NULL OR max_reps IS NULL OR max_reps >= min_reps)
);
CREATE INDEX IF NOT EXISTS idx_routine_exercises_exercise ON routine_exercises(exercise_id);

CREATE TABLE IF NOT EXISTS workout_sessions (
    id           INTEGER PRIMARY KEY,
    -- NULL means a custom workout (does not advance the rotation).
    routine_id   INTEGER REFERENCES routines(id) ON DELETE SET NULL,
    -- Snapshot of the routine name so history reads correctly after renames.
    routine_name TEXT NOT NULL DEFAULT 'Custom workout',
    workout_date TEXT NOT NULL
        CHECK (workout_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]' AND date(workout_date) IS workout_date),
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    completed_at TEXT,
    status       TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'completed')),
    notes        TEXT NOT NULL DEFAULT '',
    CHECK ((status = 'completed') = (completed_at IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS idx_sessions_date ON workout_sessions(workout_date, id);
CREATE INDEX IF NOT EXISTS idx_sessions_status_date ON workout_sessions(status, workout_date, id);
CREATE INDEX IF NOT EXISTS idx_sessions_routine ON workout_sessions(routine_id);

CREATE TABLE IF NOT EXISTS session_exercises (
    id             INTEGER PRIMARY KEY,
    session_id     INTEGER NOT NULL REFERENCES workout_sessions(id) ON DELETE CASCADE,
    exercise_id    INTEGER NOT NULL REFERENCES exercises(id) ON DELETE RESTRICT,
    exercise_order INTEGER NOT NULL CHECK (exercise_order >= 1),
    -- Snapshot of targets at the time of the workout (templates may change later).
    target_sets    INTEGER NOT NULL CHECK (target_sets BETWEEN 1 AND 20),
    min_reps       INTEGER CHECK (min_reps IS NULL OR min_reps >= 1),
    max_reps       INTEGER CHECK (max_reps IS NULL OR max_reps >= 1),
    target_minutes REAL CHECK (target_minutes IS NULL OR target_minutes > 0),
    skipped        INTEGER NOT NULL DEFAULT 0 CHECK (skipped IN (0, 1)),
    notes          TEXT NOT NULL DEFAULT '',
    UNIQUE (session_id, exercise_order)
);
CREATE INDEX IF NOT EXISTS idx_session_exercises_exercise ON session_exercises(exercise_id, session_id);

CREATE TABLE IF NOT EXISTS set_logs (
    id                  INTEGER PRIMARY KEY,
    session_exercise_id INTEGER NOT NULL REFERENCES session_exercises(id) ON DELETE CASCADE,
    set_number          INTEGER NOT NULL CHECK (set_number BETWEEN 1 AND 50),
    weight              REAL NOT NULL CHECK (weight >= 0 AND weight <= 2000),
    reps                INTEGER NOT NULL CHECK (reps BETWEEN 1 AND 200),
    rir                 REAL CHECK (rir IS NULL OR (rir >= 0 AND rir <= 10)),
    UNIQUE (session_exercise_id, set_number)
);

CREATE TABLE IF NOT EXISTS activity_logs (
    id                  INTEGER PRIMARY KEY,
    session_exercise_id INTEGER NOT NULL UNIQUE REFERENCES session_exercises(id) ON DELETE CASCADE,
    duration_minutes    REAL NOT NULL CHECK (duration_minutes > 0 AND duration_minutes <= 600),
    average_heart_rate  INTEGER CHECK (average_heart_rate IS NULL OR average_heart_rate BETWEEN 30 AND 250),
    notes               TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS bodyweight_logs (
    id       INTEGER PRIMARY KEY,
    log_date TEXT NOT NULL UNIQUE
        CHECK (log_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]' AND date(log_date) IS log_date),
    weight   REAL NOT NULL CHECK (weight > 0 AND weight < 1000),
    notes    TEXT NOT NULL DEFAULT ''
);
