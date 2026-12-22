-- Hypertrophy Tracker schema (SQLite).
-- Every statement is idempotent so it can run on each launch without touching data.
-- Weights are pounds. Dates are ISO 'YYYY-MM-DD' in America/Puerto_Rico local time.
--
-- Ownership: routines, workout_sessions and bodyweight_logs carry user_id; session_exercises, set_logs and
-- activity_logs belong to their session's user. The exercise catalog and muscle groups are shared, and each
-- user's equipment/progression settings live in user_exercise_settings. Indexes on columns added to older
-- databases are created after migrations (utils/database.py POST_MIGRATION_INDEXES).

CREATE TABLE IF NOT EXISTS app_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Accounts, created only by the administrator (there is no registration). Role: is_admin (one administrator,
-- enforced by idx_users_one_admin); everyone else is a regular user. Status: active, disabled (can't sign in,
-- records kept) or unclaimed (the owner of data recorded before accounts existed, until manage.py init-admin).
-- Passwords are Argon2id hashes (PHC strings); password_hash is NULL only while unclaimed.
CREATE TABLE IF NOT EXISTS users (
    id                  INTEGER PRIMARY KEY,
    username            TEXT NOT NULL UNIQUE COLLATE NOCASE
        CHECK (length(username) BETWEEN 3 AND 32 AND username NOT GLOB '*[^A-Za-z0-9_.-]*'),
    display_name        TEXT NOT NULL CHECK (length(trim(display_name)) BETWEEN 1 AND 40),
    password_hash       TEXT,
    is_admin            INTEGER NOT NULL DEFAULT 0 CHECK (is_admin IN (0, 1)),
    status              TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'unclaimed', 'disabled')),
    created_at          TEXT NOT NULL,
    password_changed_at TEXT,
    last_login_at       TEXT,
    CHECK ((status = 'unclaimed') = (password_hash IS NULL))
);

-- Signed-in sessions. Only a SHA-256 digest of the random session token is stored.
CREATE TABLE IF NOT EXISTS auth_sessions (
    id           INTEGER PRIMARY KEY,
    user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash   TEXT NOT NULL UNIQUE,
    created_at   TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_auth_sessions_user ON auth_sessions(user_id);

-- Sign-in attempts, for throttling repeated failures by username and by client address.
CREATE TABLE IF NOT EXISTS login_attempts (
    id           INTEGER PRIMARY KEY,
    username     TEXT NOT NULL COLLATE NOCASE,
    ip           TEXT,
    attempted_at TEXT NOT NULL,
    success      INTEGER NOT NULL CHECK (success IN (0, 1))
);
CREATE INDEX IF NOT EXISTS idx_login_attempts_user ON login_attempts(username, attempted_at);
CREATE INDEX IF NOT EXISTS idx_login_attempts_ip ON login_attempts(ip, attempted_at);

-- Mutually accepted friendships: one row per pair, whoever asked first.
CREATE TABLE IF NOT EXISTS friendships (
    id           INTEGER PRIMARY KEY,
    requester_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    addressee_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    status       TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'accepted')),
    created_at   TEXT NOT NULL,
    responded_at TEXT,
    CHECK (requester_id != addressee_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_friendships_pair
    ON friendships(min(requester_id, addressee_id), max(requester_id, addressee_id));
CREATE INDEX IF NOT EXISTS idx_friendships_addressee ON friendships(addressee_id, status);

CREATE TABLE IF NOT EXISTS user_preferences (
    user_id             INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    -- Let accepted friends see your best sets (workout cards, Leaderboards). Off until you turn it on.
    share_performance   INTEGER NOT NULL DEFAULT 0 CHECK (share_performance IN (0, 1)),
    plate_denominations TEXT CHECK (plate_denominations IS NULL OR json_valid(plate_denominations)),
    -- Your training goals in your own words (used by the AI Workout Planner when you ask it for workouts).
    training_goals      TEXT NOT NULL DEFAULT ''
);

-- AI Workout Planner (utils/planner/). Kept apart from workout records: planning never writes workouts.
-- Who may use it besides the administrator (who always may); granted by the administrator.
CREATE TABLE IF NOT EXISTS ai_access (
    user_id    INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    granted_at TEXT NOT NULL
);

-- One row per request to the Anthropic API: who, when, which model, how it ended, and the token counts
-- Anthropic reported. Prompts and responses are not stored.
CREATE TABLE IF NOT EXISTS ai_usage (
    id                    INTEGER PRIMARY KEY,
    user_id               INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    requested_at          TEXT NOT NULL,            -- UTC
    local_date            TEXT NOT NULL,            -- America/Puerto_Rico date, for daily limits
    model                 TEXT NOT NULL,
    status                TEXT NOT NULL CHECK (status IN ('pending', 'success', 'invalid_response', 'refused',
                              'truncated', 'rate_limited', 'timeout', 'auth_error', 'billing', 'model_error',
                              'bad_request', 'unavailable', 'error')),
    input_tokens          INTEGER,
    output_tokens         INTEGER,
    cache_creation_tokens INTEGER,
    cache_read_tokens     INTEGER,
    finished_at           TEXT
);
CREATE INDEX IF NOT EXISTS idx_ai_usage_user_date ON ai_usage(user_id, local_date);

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
    -- Columns below were added after v1; utils/database.py COLUMN_MIGRATIONS adds them to older DBs
    -- with identical definitions.
    -- standard: dumbbells, fixed bars, selectorized stacks. plate_loaded: load built from plates.
    loading_type            TEXT NOT NULL DEFAULT 'standard' CHECK (loading_type IN ('standard', 'plate_loaded')),
    -- symmetric: two loading points mirrored. independent: two points loaded separately. single: one point.
    plate_layout            TEXT NOT NULL DEFAULT 'symmetric'
        CHECK (plate_layout IN ('symmetric', 'independent', 'single')),
    -- Resistance of the unloaded machine (sled/lever). Only part of the recorded weight when included.
    base_resistance         REAL NOT NULL DEFAULT 0 CHECK (base_resistance >= 0 AND base_resistance <= 1000),
    include_base_resistance INTEGER NOT NULL DEFAULT 0 CHECK (include_base_resistance IN (0, 1)),
    -- auto: add one increment once the interval below is reached. manual: recommendation repeats the
    -- established load (with an optional review reminder).
    progression_mode        TEXT NOT NULL DEFAULT 'auto' CHECK (progression_mode IN ('auto', 'manual')),
    progression_days        INTEGER NOT NULL DEFAULT 7 CHECK (progression_days BETWEEN 1 AND 60),
    -- days: interval is progression_days since the load changed. sessions: progression_sessions completed
    -- sessions at the current load.
    progression_basis       TEXT NOT NULL DEFAULT 'days' CHECK (progression_basis IN ('days', 'sessions')),
    progression_sessions    INTEGER NOT NULL DEFAULT 3 CHECK (progression_sessions BETWEEN 1 AND 20),
    -- Manual mode only: flag the exercise for review once progression_days have passed.
    progression_review      INTEGER NOT NULL DEFAULT 0 CHECK (progression_review IN (0, 1)),
    -- Whether the user's gym has this exercise's equipment. Routine pickers show available ones by default.
    available               INTEGER NOT NULL DEFAULT 1 CHECK (available IN (0, 1)),
    CHECK (min_reps IS NULL OR max_reps IS NULL OR max_reps >= min_reps)
);

-- A user's own equipment and progression settings for a shared exercise. NULL columns fall back to the
-- exercise's catalog default, so a row only needs the settings that user changed.
CREATE TABLE IF NOT EXISTS user_exercise_settings (
    user_id                 INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    exercise_id             INTEGER NOT NULL REFERENCES exercises(id) ON DELETE CASCADE,
    weight_increment        REAL CHECK (weight_increment IS NULL OR weight_increment >= 0),
    weight_multiplier       REAL CHECK (weight_multiplier IS NULL OR weight_multiplier > 0),
    loading_type            TEXT CHECK (loading_type IS NULL OR loading_type IN ('standard', 'plate_loaded')),
    plate_layout            TEXT CHECK (plate_layout IS NULL OR plate_layout IN ('symmetric', 'independent', 'single')),
    base_resistance         REAL CHECK (base_resistance IS NULL OR (base_resistance >= 0 AND base_resistance <= 1000)),
    include_base_resistance INTEGER CHECK (include_base_resistance IS NULL OR include_base_resistance IN (0, 1)),
    progression_mode        TEXT CHECK (progression_mode IS NULL OR progression_mode IN ('auto', 'manual')),
    progression_basis       TEXT CHECK (progression_basis IS NULL OR progression_basis IN ('days', 'sessions')),
    progression_days        INTEGER CHECK (progression_days IS NULL OR progression_days BETWEEN 1 AND 60),
    progression_sessions    INTEGER CHECK (progression_sessions IS NULL OR progression_sessions BETWEEN 1 AND 20),
    progression_review      INTEGER CHECK (progression_review IS NULL OR progression_review IN (0, 1)),
    available               INTEGER CHECK (available IS NULL OR available IN (0, 1)),
    PRIMARY KEY (user_id, exercise_id)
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
    -- Owner. NULL marks a shared default template, which users copy and never edit.
    user_id        INTEGER REFERENCES users(id) ON DELETE CASCADE,
    name           TEXT NOT NULL COLLATE NOCASE CHECK (length(trim(name)) > 0),
    -- Position in the rotation. NULL keeps an active routine selectable but out of rotation.
    sequence_order INTEGER CHECK (sequence_order IS NULL OR sequence_order >= 1),
    description    TEXT NOT NULL DEFAULT '',
    active         INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    -- Most weight/bodyweight exercises a workout from this routine may hold (cardio and mobility don't count).
    max_exercises  INTEGER NOT NULL DEFAULT 4 CHECK (max_exercises BETWEEN 1 AND 20),
    UNIQUE (user_id, name)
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
    user_id      INTEGER REFERENCES users(id) ON DELETE CASCADE,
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
    -- A paused workout (status 'draft') keeps its whole in-progress state here as JSON: exercises, order,
    -- targets and every entered row, including unfinished ones. NULL for completed workouts.
    draft_state  TEXT CHECK (draft_state IS NULL OR json_valid(draft_state)),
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
    -- JSON snapshot of the plates that produced `weight` (plate-loaded exercises only; NULL for
    -- manual entries and for records logged before plate tracking existed). See utils/plates.py.
    plate_config        TEXT CHECK (plate_config IS NULL OR json_valid(plate_config)),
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
    user_id  INTEGER REFERENCES users(id) ON DELETE CASCADE,
    log_date TEXT NOT NULL
        CHECK (log_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]' AND date(log_date) IS log_date),
    weight   REAL NOT NULL CHECK (weight > 0 AND weight < 1000),
    notes    TEXT NOT NULL DEFAULT '',
    UNIQUE (user_id, log_date)
);
