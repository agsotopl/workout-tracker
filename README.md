# Hypertrophy Tracker

A phone-friendly workout log for a small private group of friends, built with Streamlit, SQLite, pandas and Plotly. Each person has their own account, routines, equipment settings and history. It comes with a default five-day split (plus a cardio and mobility routine) that anyone can copy. It logs sets or minutes, recommends load increases from your own history using equipment-specific rules, and shows progress analytics. Friends who choose to share can compare best sets on their workout cards and on a Leaderboards page. Everything is stored in one SQLite file. An optional AI Workout Planner uses Anthropic's Claude API; without an API key it is simply off and nothing else depends on it.

## Quick start

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
streamlit run app.py
```

Use Python 3.10 or newer (it was developed on 3.13). On first launch the app creates `data/workouts.db` and seeds the exercise library and the default routines. Later launches never reset or re-seed existing records.

Then set up the administrator account on the server (see [Accounts and security](#accounts-and-security)). It asks for the password without showing it:

```bash
python manage.py init-admin    # andressoto / Andres; takes over the data recorded before accounts
```

Sign in, and create an account for each friend on the **User Management** page. There is no public registration.

To open it on your phone over the same Wi‑Fi, use the "Network URL" that Streamlit prints.

### Tests

```bash
pip install -r requirements-dev.txt   # adds pytest
pytest
```

Each test uses a temporary database. The suite covers initialization, seeding, the five-day split and its upgrade migration (`tests/test_personal_split.py`), custom workouts, the workout lifecycle (`tests/test_workout_lifecycle.py` checks that logging issues no INSERT, UPDATE or DELETE, and covers finish, pause, resume and discard), logging, progression rules, rotation, history edits and deletes, filtering, analytics, backup/restore, and headless Streamlit smoke tests that run every page through `streamlit.testing`.

`tests/test_multiuser.py` uses three accounts with different histories, paused workouts, routines and equipment settings. It covers:

- **Accounts:** Argon2id storage, sign-in, throttling, session expiry, and password changes. `tests/test_accounts.py` covers administrator-managed accounts: no registration, one administrator, creating, editing, resetting and disabling accounts, and `init-admin`.
- **Isolation:** that no one can read, change, resume or delete someone else's records, and that settings, progression and routines are independent.
- **Friends:** requests, sharing permissions, and best-set pairing and comparability.
- **Leaderboards:** periods, and that incomplete workouts are excluded.
- **Pages and concurrency:** signed-out visitors see only the sign-in screen, accounts are isolated after signing out on the same browser, and saves from concurrent users all land.

`tests/test_planner.py` covers the AI planner with the real `anthropic` SDK sending to a fake HTTP transport: no network and no API credits. It checks:

- **Requests:** client set-up, a missing key, model switching, the request shape (structured output, caching, fallbacks), and what data is and isn't sent.
- **Responses:** parsing and every validation rule, truncation and refusal.
- **Errors:** rate limits, timeouts and server errors are retried, and bad keys, unknown models and credit errors are not.
- **Limits and access:** daily limits, duplicate requests, access by role, and cross-user isolation.
- **Usage and workouts:** usage records, and that a chosen plan opens in the workout editor without being saved. The browser suite does the same against a local stand-in for the API.

`tests/test_browser.py` runs the real app in headless Google Chrome (via Playwright) at phone widths of 320, 375, 390 and 430 px, each on a throwaway database. It checks the workout card (weight and reps on one row, no steppers, keypad types, input sizes, touch targets, the Pause & save and Discard controls, and the pinned Finish button), the Routines page and editor layout, building, replacing, reordering, starting and deleting a routine, data surviving reruns and navigation, pausing then resuming after a reload, the discard and delete dialogs, signing in and staying signed in across a reload, signing out, and two accounts on one browser (a friend's best set on the workout card and the Leaderboards page). Screenshots are written to `tests/artifacts/screenshots/` (change with `SCREENSHOT_DIR`). If Chrome isn't installed these tests are skipped; run `pytest -m "not browser"` to skip them deliberately.

### Configuration

| Setting | How |
|---|---|
| Database path | Environment variable `WORKOUT_DB_PATH` (default `data/workouts.db`) |
| Sign-in on/off | `TRACKER_AUTH` (environment or `.streamlit/secrets.toml`). Sign-in is **on** unless it is set to `off`; see [Turning sign-in off](#turning-sign-in-off). |
| Session lifetime | `TRACKER_SESSION_DAYS` (default 14): signed-in sessions end after this many days |
| Idle sign-out | `TRACKER_SESSION_IDLE_DAYS` (default 7): sessions not used for this long end |
| AI planner key | `ANTHROPIC_API_KEY` (environment or `.streamlit/secrets.toml`). Optional: without it the planner is off. Never stored in the database or shown in the app. |
| AI planner defaults | `ANTHROPIC_MODEL` (default `claude-sonnet-5-5`), `ANTHROPIC_MAX_TOKENS` (default 16000), `ANTHROPIC_TIMEOUT` (seconds per attempt, default 120). The administrator can override them in **AI Settings**. |
| Time zone | `America/Puerto_Rico` (`utils/database.py`, `TZ`) |
| Units | Pounds everywhere |

No other secret is needed: session tokens are random per sign-in and the server stores only their digests.

## Using it

- **Sign in** first. Pages show the sign-in screen until you do, and the page you opened appears afterwards. Your display name in the navigation opens **Account** (display name, password, sharing) and **Sign out**, plus **User Management** for the administrator.
- **Home**: the workout in progress or your paused workouts, a Start button, and your latest workout. New accounts can copy the default split here or on the Routines page.
- **Workout**: pick any saved routine or **Custom workout** and a date (today or earlier), then log.
  - **Exercise cards:** each card shows only the exercise name, its ⋮ menu, a small **Last session** line, the prescription (e.g. "4 sets × 8–12 reps"), one **Weight (lb)** and **Reps** row per set, and **Add set**.
  - **Last session:** the weights you logged for that exercise (by its ID, in any routine) in the most recent completed workout before this one where you actually did it, e.g. "Last session: 60, 65 lb", or "No history". Weights are shown as logged (per dumbbell, plate total, stack weight). Paused, discarded and empty workouts and the current one never count. It is history only; the recommendation is the separate "Recommended" line.
  - **Entering values:** weight and reps are plain text fields: type the number and the phone shows a number keypad (decimal for weight, so 97.5 works). There are no steppers.
  - **Prefilled weights:** weights come prefilled with the recommended working weight, so usually you only type reps. When an increase is due, one line says so (e.g. "Recommended: 75 lb (+5 lb)"). Just log; there's nothing to confirm.
  - **The ⋮ menu:** change the set count, skip the exercise, add a note, substitute another exercise, move it up or down, or remove it.
  - **Cardio and mobility:** tick **Done** and adjust minutes or average heart rate.
  - **Exercise limit:** each routine has its own limit (4 by default, 7 for Legs; cardio and mobility don't count). A custom workout holds 4. If a routine has more exercises than its limit, the start screen asks you which ones to do today. You never have to do them all.
  - **Saving changes to a routine:** substitutions and other changes affect only that workout. Under *Notes and routine* you can explicitly update the routine or save the workout as a new routine.
  - **Finish, Pause & save, Discard:** see [The workout lifecycle](#the-workout-lifecycle).
- **History**: filter by date range, routine (or custom only) and exercise. Open a workout to see its details, **Edit** it in the workout editor, or **Delete** it after confirming.
- **Progress**: per-exercise load, reps, sets, volume, estimated 1RM, and personal records. Also weekly sets by muscle, workout frequency, recovery intervals and bodyweight.
- **Routines**: your routines, each with its exercises, sets × reps, **Edit** and **Start workout** buttons. See [Routines](#routines).
- **Friends**: find people by username, send, accept or decline requests, remove friends, and turn **Share my best sets with friends** on or off (off by default).
- **Leaderboards**: pick an exercise and a period (all time, 30 or 90 days) to rank your best set against your sharing friends' (see [Friends and leaderboards](#friends-and-leaderboards)).
- **Exercise Library**: the catalog is shared by everyone; your loading, progression, volume multiplier and availability settings are your own. Filter by body region, muscle, equipment, text or **availability at your gym**. Tick **At gym** in the table, or use the edit form, to mark what your gym has. You can create and edit exercises, including availability, progression mode, interval, increase, loading points, volume multiplier and defaults. An exercise used by a recorded or paused workout or a routine can't be deleted. Turn off **Active** to archive it: it leaves the exercise pickers, but history, routines and paused workouts keep it. Turn **Active** back on to restore it. Only an exercise nothing depends on can be deleted permanently.
- **Settings**: your workout totals, your gym's plates, and cleanup of empty records. Administrators also see the database location, backup download and restore (a backup holds everyone's data).

## The workout lifecycle

A workout you start is kept **in memory** (Streamlit session state) while you log it. Typing weights and reps, adding or removing sets and exercises, substituting, reordering and changing the date never write to the database. It is written only when you choose one of these:

- **Finish workout** (pinned to the bottom of the screen) works at any point. Only performed work is saved, in one transaction: sets with both a weight and reps, and cardio or mobility marked done. Empty rows, a prefilled weight without reps, and exercises you didn't do are left out. If nothing was logged, nothing is saved, and a paused copy is deleted.
- **Pause & save** (top of the workout) saves the whole unfinished workout, with every exercise, its order, substitutions, entered rows (including half-filled ones), date and notes, so you can come back later, even after closing the browser. It's allowed with nothing logged. Paused workouts appear under **Paused workouts** on the Workout page, showing exercises and sets done, with **Resume** and **Discard** buttons. Resuming reads the saved copy back and continues in memory. Pausing again or finishing updates that same record.
- **Discard** (top of the workout) drops it. With nothing logged it happens straight away; otherwise a dialog offers **Continue workout** or **Discard workout**. A paused copy is deleted completely; a workout that was never saved needs no database change at all.

You can switch to other pages while a workout is active and come back to it as you left it. Starting another workout (from Routines) or editing an old one (from History) never replaces the active workout. The Workout page instead asks you to **continue**, **finish**, **pause** or **discard** the current one first.

**Unsaved entries live in the browser session.** Closing the tab, reloading, or the server restarting loses entries made since the last Pause & save. The workout screen says so; nothing is autosaved.

Paused workouts never count anywhere: history, workout counts and frequency, volume, personal records, charts, and time- or session-based progression use only completed workouts with at least one logged set or activity.

**Empty records from earlier versions.** Earlier versions saved a workout as soon as it was started, which could leave records with nothing logged. They are kept but excluded from history and statistics. A record that was only auto-saved at start still shows under Paused workouts, where you can resume or discard it. **Settings → Empty workouts** lists completed workouts with nothing logged and auto-saved drafts with nothing logged, and deletes the ones you choose after saving a backup to `data/backups/pre-cleanup-<timestamp>.db`. Workouts with any logged set, cardio or mobility activity, and workouts you paused yourself, are never listed.

## Routines

The Routines page is a routine builder:

- **Create routine:** start from scratch with a name, then **Add exercise** from the full library.
- **The exercise picker:** search by name, filter by muscle and equipment, and show only exercises available at your gym. Toggle *Include exercises not available at my gym* to see the full catalog.
- **Per exercise:** edit sets and the rep range (or minutes), move it up or down, **Swap** (replace) it in the same position (any exercise, any muscle or equipment; its sets and reps carry over), or **Remove** it.
- **Rename, Duplicate or Delete** a routine from its editor.
  - Deleting never touches recorded workouts. A routine that logged workouts point to is hidden and renamed instead of removed, so those workouts keep their link and name.
- **Exercise limit:** each routine has an **Exercise limit** field in its editor (1–20, default 4); cardio and mobility don't count toward it. Add exercise disappears at the limit; raise the limit to add more. A routine over its limit is flagged on the list, and nothing is removed automatically.
- **History is never affected:** saving, replacing or deleting never changes past workouts, which store their own snapshot. Progression follows the exercise, whatever routine it's in.

Rotation is no longer shown or enforced. The start screen preselects a routine, but you can pick any one, any day.

The default routines, a five-day split (templates, not weekdays: start any of them on any date), all editable:

| # | Routine | Limit | Exercises (sets × reps) |
|---|---|---|---|
| 1 | Chest & Back (Machines) | 4 | Iso-lateral chest press 4×8–12, Iso-lateral back row 4×8–12, Seated cable row 3×8–12 |
| 2 | Arms | 4 | Cable T-bar curl 4×8–12, Cable T-bar triceps pushdown 4×10–15, EZ-bar curl 3×8–12 |
| 3 | Shoulders | 4 | Seated DB shoulder press 4×6–10, EZ-bar upright row 3×10–12, Cable face pull 4×12–20 |
| 4 | Chest & Back (Dumbbells) | 4 | Incline DB press 4×6–10, DB pullover 3×10–12 (one dumbbell), Single-arm DB row 4×8–12 (per dumbbell, reps per arm) |
| 5 | Legs | 7 | Machine hip abduction 3×12–15, Machine hip adduction 3×12–15, Leg press 4×8–12, Machine hip thrust 3×8–12, Standing calf raise 3×12–20, Seated hamstring curl 3×10–15, Leg extension 3×10–15 |
| – | Cardio & Mobility | 4 | Incline treadmill 40 min (bike/elliptical alternatives), Hip, Shoulder, Thoracic and Ankle mobility 5 min each, General flexibility 10 min |

### Equipment in the split

| Exercise | Loading | Progression |
|---|---|---|
| Iso-lateral chest press, Iso-lateral back row | Plate-loaded, arms loaded separately (log the total) | Manual |
| Leg press, Machine hip thrust, Standing calf raise | Plate-loaded | Manual |
| Seated cable row | Weight stack | +15 lb every 3 sessions |
| Cable T-bar curl, Cable T-bar triceps pushdown, Cable face pull | Weight stack | +7.5 lb every 3 sessions |
| EZ-bar curl, EZ-bar upright row | Fixed-weight EZ bars | +10 lb every 14 days |
| Seated DB shoulder press, Incline DB press, DB pullover, Single-arm DB row | Fixed dumbbells | +5 lb (per dumbbell) every 7 days |
| Hip abduction, Hip adduction, Seated hamstring curl, Leg extension | Weight stack | Not confirmed yet: the machine default (+7.5 lb every 3 sessions). Change it in the Exercise Library. |

Plates available for plate-loaded machines: 45, 35, 25, 10 and 5 lb (Settings). Weights are always typed directly on the workout screen; the plate and equipment settings live in the Exercise Library. A recommendation is only a prefill: type any weight, and the count starts again from it. Missed increases never pile up; an overdue exercise is recommended one step up.

### Upgrading to the split

On first launch with this version, `personal_split_v1` runs once, after a backup to `data/backups/pre-migration-<timestamp>.db`:

- **Exercises:** existing records are reused where they are the same movement (EZ-bar curl, leg press, face pull and others). *Close-Grip Seated Row* is renamed *Seated Cable Row*, keeping its ID and history. Six exercises are added: Iso-Lateral Chest Press, Iso-Lateral Back Row, Cable T-Bar Curl, Cable T-Bar Triceps Pushdown, EZ-Bar Upright Row and Machine Hip Adduction. So are two muscle groups, Hip Abductors (now primary for hip abduction, with glutes secondary) and Hip Adductors.
- **Old templates:** the five original resistance templates are archived and renamed "… (previous default)". Nothing is deleted, and workouts logged with them keep their link and name.
- **Your routines:** your own routines are untouched. If one already uses a split name (e.g. "Arms"), it keeps it and the new routine is called "Arms 2".
- **Cardio & Mobility** stays selectable.

Later launches never touch routines or exercises again.

All sets are working sets.

## Progression

This is simple linear progression. It is **not** double progression, and reps and RIR never affect the recommendation.

### Rules

1. **Each exercise progresses on its own.** DB incline press and machine incline press are tracked separately.
2. **The working weight is the first set.** A session's working weight for an exercise is the weight of the **first logged set** (lowest set number). *If you use different weights across sets, only the first set's weight drives progression.*
3. **Completed sessions are read in order** (workout date, then session ID):
   - The first working weight is the **baseline**.
   - **Any change** in weight (up or down) becomes the new established weight and **restarts** the count.
   - The **same** weight continues the count.
4. **Each exercise uses one of three modes:**
   - **Time-based:** once the weight has been unchanged for the interval (e.g. 7 days), the recommendation is the established weight **plus one increase**.
   - **Session-based:** counts distinct **completed workouts that included the exercise** at its current working weight.
     - Several sets in one workout count once. Workouts without the exercise, skipped exercises and drafts don't count.
     - The first session at a new weight is session 1. Example with a 3-session interval: 90, 90, 90 → the 4th session recommends 97.5.
   - **Manual:** always recommends the last working weight. An optional review reminder flags the exercise after a number of days at the same weight, and shows the next available weight to consider. It never changes the recommendation.
5. **Increases never stack.** After a long gap you still get only one increase.
6. **Holding keeps the offer open.** If you stay at the same weight after becoming eligible, the increase stays recommended.
7. **First workout:** there is no recommendation for an exercise's first workout; you enter a baseline weight.
8. **It's only a suggestion.** The recommendation never changes stored data, and you can always type any weight. Only completed workouts count.
9. **Nothing is cached.** A recommendation for a session uses only completed sessions **before it**: an earlier date, or the same date with a smaller session ID. Backdated workouts never see the future, and edits or deletes (including changing a past weight) take effect immediately.

### Defaults by equipment

Every rule can be changed per exercise in the **Exercise Library**, under Loading and progression. The *Equipment defaults* picker fills the fields from this table.

| Equipment | Increase | Mode and interval |
|---|---|---|
| Dumbbells | 5 lb per dumbbell | Time-based, 7 days |
| Fixed EZ bars, 10 lb steps (EZ-bar curl, EZ-bar skull crusher) | 10 lb | Time-based, 14 days |
| Fixed EZ bars, 20 lb steps | 20 lb | Manual, review after 14 days |
| Selectorized machines and cable stacks | 7.5 lb | Session-based, 3 sessions |
| Plate-loaded machines | 10 lb (two mirrored or independent points), 5 lb (single point) | Manual |
| Plate-loaded barbells | 10 lb (one 5 lb plate per side) | Manual |
| Bodyweight | 0 lb added (set your own) | Manual |

- Plate increments apply only if you switch that exercise to an automatic mode. Changing an exercise's loading points in the library resets its increase to 10 or 5 lb.
- An increase of **0** turns off automatic increases.

### Where it shows

Progression runs in the background. Weights are prefilled with the recommendation, and the workout card adds one short line only when an increase is due. The Progress page shows the details: the mode and interval, and progress such as "5 of 7 days" or "2 of 3 sessions".

### Upgrading an existing database

Upgrading applies the equipment defaults once. It only changes exercises still on the old universal rule (automatic, 7 days, 5 lb, or 0 lb for bodyweight). Rules you changed yourself, plate-loaded machines and all history are left as they were. A backup is saved first.

### Cable face pulls

Cable face pulls are the primary rear-delt exercise.
- **Muscles:** rear delts primary; traps, rhomboids and external rotators secondary.
- **Prescription:** 3×12–20, session-based progression (7.5 lb every 3 sessions).
- **Templates:** they replaced the reverse pec deck in *Shoulders & Arms (Machines)* (now a retired template) and are part of *Shoulders*.
- **Catalog:** the reverse pec deck and bent-over rear delt raise stay as alternatives.
- **Existing databases:** the former "Face Pull" exercise is renamed in place, so its ID and history are kept.

## Plate-loaded machines

These are classified as plate-loaded: Incline and Flat Machine Chest Press, Leg Press, Standing and Seated Calf Raise, and Machine Hip Thrust. Any exercise can be switched in the **Exercise Library** (Loading → Plate-loaded) without code changes.

- **Workout screen:** you type the weight directly, as for any other exercise; there is no plate calculator on the workout screen. The equipment configuration below stays in the Exercise Library.
- **Loading points** are set per exercise:
  - *Symmetric:* two loading points, mirrored. You load one side and it is doubled.
  - *Independent:* left and right are loaded separately.
  - *Single:* one loading point. The calf raises default to this.
- **Recorded weight** is the total of the plates. Unloaded machine resistance (sled or lever weight) can be entered per exercise, but it is only added to the recorded weight if you turn on "Count machine resistance".
- **History:** sets logged with the earlier plate calculator keep their plate snapshot, and History shows it. Re-editing such a workout keeps the plates unless you change that set's weight. New sets are saved with the typed weight only.
- **RIR:** no longer entered. RIR values you logged earlier are kept and preserved when you edit those workouts.

## Load, reps and volume conventions

| Equipment | Log the weight as | Volume multiplier |
|---|---|---|
| Dumbbell pair (e.g. DB press, lateral raise) | weight of **one** dumbbell | 2 |
| Single dumbbell held in both hands (goblet squat, overhead extension, pullover) | that dumbbell | 1 |
| Unilateral (single-arm row, split squat, lunges, cable lateral raise) | per dumbbell/handle, **reps per side** | 2 |
| Barbell / EZ-bar | **total** including the bar | 1 |
| Selectorized machine / cable | stack shown | 1 (set 2 if you log per side) |
| Plate-loaded machine | total plates on all loading points (+ machine only if configured) | 1 |
| Bodyweight | added load only (0 = bodyweight) | 1 |

- **Volume** = weight × reps × multiplier (lb). Bodyweight sets with no added load have zero volume, so look at reps for those.
- **Estimated 1RM** uses the Epley formula, weight × (1 + reps/30). It is an estimate, shown only for weighted exercises, in the same per-dumbbell convention as the logged load.
- **Muscle set counts** credit each working set once to every *primary* muscle of its exercise. Secondary involvement is shown in a separate column and never added to the primary count. The 7- and 30-day windows include today.
- **Bodyweight** has a 7-day rolling mean over the entries you actually logged. Missing days are never filled in.

## Data and persistence

- The database is SQLite (`data/workouts.db`). Foreign keys are enforced on every connection, every query is parameterized, and each save runs in one transaction. Finishing or pausing a workout that already has a record updates it, so reruns and repeated taps can't create duplicates. A failed save leaves the workout open with your entries.
- A paused workout is a `workout_sessions` row with `status = 'draft'` and its full state as JSON in `draft_state`. It has no set rows, so nothing reads it except the Paused workouts list.
- **Upgrades are applied in place.** On launch, missing columns are added with `ALTER TABLE`, and one-time data migrations run (tracked in `app_meta`). Before a migration touches an existing database (even one without workouts yet), a copy is saved to `data/backups/pre-migration-<timestamp>.db`. IDs, history and templates are never rewritten. A migration never re-runs, so your later edits stick.
- Each session stores a snapshot of its exercises and targets. Editing a template later never changes past workouts.
- Exercises used by workouts (recorded or paused) or routines are archived, not deleted. Paused workouts store exercises in JSON without a foreign key, so the delete check reads their saved state too. Deleting a workout removes only that workout's exercises, sets and activities.
- `data/*.db`, `data/backups/` and `.streamlit/secrets.toml` are git-ignored.

### Backup and restore

On **Settings**:

- **Download backup** makes a consistent snapshot with the SQLite online backup API.
- **Restore** works in four steps:
  1. You upload a `.db` file.
  2. The app checks its SQLite header, runs `PRAGMA integrity_check` and a foreign-key check, and verifies the required tables and columns.
  3. You type `RESTORE` to confirm.
  4. The app saves the current database to `data/backups/pre-restore-<timestamp>.db`, then copies the backup in through the backup API.

  If validation fails, your current data is left untouched.

## Accounts and security

- **Passwords:** hashed with **Argon2id** (`argon2-cffi`, library defaults per RFC 9106). They're rehashed on sign-in if the parameters change and are never stored or logged in plain text. Passwords are 10–128 characters.
- **Sessions:**
  - Signing in creates a random 256-bit token (`secrets`). The browser keeps it in the `tracker_session` cookie (`SameSite=Strict`, `Secure` on HTTPS). The server stores only its SHA-256 digest, so a copy of the database can't be used to sign in.
  - Sessions end after 14 days, after 7 days unused, on sign-out, or when the password changes (other devices).
  - The sign-in screen has only username and password; you stay signed in on that device until the session ends or you sign out (do sign out on shared devices).
  - Streamlit can't set `HttpOnly` cookies, so the cookie is written by a script on the page. Every user-provided name is escaped before display, to keep injected scripts from reaching it.
- **Throttling:** after 5 failed sign-ins for a username, or 20 from one address, in 15 minutes, further attempts are refused until the window passes. Unknown usernames, wrong passwords and disabled accounts get the same message and take the same time.
- **No registration; one administrator.** There is no sign-up anywhere, in the pages or in the code: creating an account needs an administrator connection (`auth.create_user`) and always makes a **regular user**. Nothing in the app can grant the administrator role, and the database refuses a second administrator (a unique index). Regular users can't create accounts, list them, or open User Management: it isn't in their navigation or even registered for them, and every account function checks the role again.
- **User Management (administrator):**
  - **Table:** username, display name, status, created, last sign-in.
  - **Create user:** username, display name, password, confirm. The new account gets its own preferences, its own copy of every equipment and progression setting, its own copy of the default routines, and an empty history.
  - **Edit and reset:** edit usernames and display names, or reset passwords. Passwords are never shown or retrievable, and a reset ends that account's sessions.
  - **Disable or reactivate:** a disabled account can't sign in and its sessions end; its records are kept. The administrator account can't be disabled, and there's no account deletion.
- **Authorization lives in the data layer.** Each database connection acts for the signed-in user. Every query on routines, workouts, sets, activities, paused workouts, bodyweight, equipment settings and preferences filters by that user, and touching another account's record raises `PermissionError`. Pages never filter on their own. Only administrators can create, rename, archive or delete catalog exercises.
- **Active workouts never leak between accounts.** The in-memory workout is tied to its owner. Signing out clears the whole browser session, and if a workout is in progress you're asked to finish, pause & save, discard, or cancel first. A different account signing in on the same browser starts empty.
- **Queries:** all SQL is parameterized. Every page runs the same sign-in check, and visitors who aren't signed in only ever see the sign-in screen.

### Turning sign-in off

`TRACKER_AUTH = "off"` (environment, or Streamlit secrets, e.g. in Streamlit Community Cloud → App settings → Secrets) skips sign-in entirely: everyone who opens the app *is the administrator*.

- **Your account:** the existing administrator is reused, and its password isn't changed. It works again as soon as sign-in is back on.
- **Empty database:** on a database with no administrator, such as a fresh Community Cloud deployment, one is created (`andressoto` / Andres) with a random password nobody knows. Turning sign-in back on therefore never leaves an account anyone can sign into until you set a password with `manage.py reset-password`.
- **Reminders:** Home and Account show a warning the whole time, and Sign out is hidden.

**Only use this where you alone can reach the app.** Anyone with the link can read and change everything, manage accounts, and use the AI planner on your Anthropic key; the daily limit still caps the requests. On Streamlit Community Cloud, check who can view the app in its sharing settings. Delete the setting to turn sign-in back on.

### Your existing data

The first launch of this version runs `multiuser_v1`, after a backup to `data/backups/pre-migration-<timestamp>.db`:

- **Ownership:** everything recorded so far (history, paused workouts, routines, bodyweight, equipment settings, plates) is assigned to an **unclaimed owner** account that nobody can sign in as.
- **Templates:** the default routines are added as shared, read-only templates that new accounts can copy.
- **Tables:** two tables are rebuilt so routine names and bodyweight dates are unique per person. Every row is copied, and the foreign-key check must pass before anything is committed.

`python manage.py init-admin` on the server turns it into your administrator account (`andressoto`, display name *Andres*, the password you type), with all of that data. If the account already exists, it's updated instead: there's never a second one, and records aren't touched. On a new database it simply creates the administrator. App launches never change credentials; only running `init-admin` or a password reset does.

New users start with an empty history and their own copy of the default routines. Your routines and equipment settings are never shared. Your equipment settings at the time of the upgrade also remain the catalog's starting defaults for new users, as a copy: later changes on either side affect only that person.

## Friends and leaderboards

- **Friends:** friendships are mutual and one per pair. Only the recipient accepts a request; asking someone who already asked you accepts theirs. You can't add yourself, and either side can remove the friendship.
- **Sharing:** **Share my best sets with friends** is off by default. Your friends see your best set per exercise (weight × reps and date) only while you share. Workouts, notes, routines and settings are never shared.
- **Workout card:** under *Last session*, one line shows the best set of a friend who shares, when it beats your own best (or when you have none), e.g. "Marcos: 75 lb × 10 reps". When several friends are ahead, the highest weight wins, with reps as the tiebreaker. No pop-ups or notifications.
- **Leaderboards:** one row per person for the chosen exercise and period: rank, name, heaviest completed weight, reps at that weight, and date. Your row is highlighted.
- **What's compared:**
  - Same exercise only.
  - Completed workouts only: paused, discarded, empty and in-progress workouts, and skipped exercises, never count.
  - Weight and reps always come from the same real set.
  - People who log the exercise differently aren't ranked against you; they're shown with "–". That means plate-loaded vs. stack or dumbbells, or a different volume multiplier (e.g. one dumbbell vs. both).
  - Plate loads that include the machine's own resistance are compared without it.
  - Machine and cable weights are nominal: they're as shown on each person's machine.
- **Progression ignores friends.** Your recommendations only ever use your own history.

## AI Workout Planner

**AI Planner** (in the navigation for whoever has access) asks a few questions, then one request to Claude returns two workouts:

- **Recommended:** follows your goals, split, recent history and recovery.
- **Your preference:** follows what you want to train today, your equipment preference, energy and time.

**Start this workout** opens either one in the normal workout screen, in memory: last session weights, friends' lines, substitutions and recommended weights all work as usual. Nothing is saved until you Finish or Pause & save.

### Setting it up

1. Get an API key in the [Anthropic Console](https://console.anthropic.com/) and give the app access to it, either way:
   - **Environment:** export `ANTHROPIC_API_KEY=sk-ant-...` before `streamlit run app.py` (see `.env.example`).
   - **Secrets file:** copy `.streamlit/secrets.toml.example` to `.streamlit/secrets.toml` and fill it in.

   Both files are git-ignored; the examples contain placeholders only.
2. Restart the app and open **AI Settings** (administrator). It shows whether a key is configured, never the key itself.
3. Recommended model: **Claude Sonnet 5.5** (`claude-sonnet-5-5`), the default. To switch, pick Claude Haiku 5.5 (faster and cheaper) or Claude Opus 5.5 (most capable) in AI Settings, or enter any other current model ID. Nothing else changes.
4. Optionally enter each model's prices (US$ per million tokens, from Anthropic's pricing page) to see estimated costs. No prices are built in.

### Settings and access (administrator)

- **AI Settings page:**
  - Turn the planner on or off.
  - Choose the model, max tokens, timeout, and requests per user per day (default 5).
  - Grant access per user.
- **Access:** at first only you can use it. Other users use your API key and limits, never their own. They can't change settings or their own access, and only see the page once you grant it.
- **AI usage:**
  - Totals, per user, daily and monthly.
  - Input, output, cache-write and cache-read tokens, from what Anthropic reports for each request.
  - Estimated cost, if you entered prices.
  - The log (`ai_usage`) keeps who, when, model, outcome and token counts. It never stores prompts or responses, and it's separate from workout records.

### How a request works

- **One request per planning session:** nothing is sent while you answer; **Generate workouts** sends everything at once.
- **No duplicates:** repeated taps, reruns, or a second tab can't send a second request, because each request is reserved in the database first. The daily limit is checked in the same step.
- **What's sent:** your own data only:
  - Goals (Account → Training goals), routines and their exercise limits.
  - Your last 10 workouts from the past 30 days (exercises, weights and reps).
  - Sets per muscle and days since each was trained, recent volume, and frequently used exercises.
  - The catalog of exercises available at your gym, and today's answers.
- **What's never sent:** names, notes, passwords or hashes, tokens, keys, or anyone else's records. The page says data goes to Anthropic before you generate.
- **Prompt:** a fixed system prompt (cacheable) sets the rules. Your data goes in the message, and your typed notes are marked as preferences that can't override them.
- **Structured output:** Claude returns JSON constrained to a schema (`output_config.format`), with no tools and no database access. The app checks the stop reason, validates with Pydantic, then checks the plan against your data:
  - every exercise is in your available catalog, and none repeats;
  - the exercise limit from your own routines (here: upper body 4, legs 7);
  - sets and rep ranges are sensible;
  - nothing trains a muscle you asked to avoid, and there's no cardio unless asked.

  A plan that breaks a rule is rejected, not patched. Nothing in a response is ever executed.
- **Weights:** Claude never sets weights. They come from your progression rules, as for any workout. A "light" plan uses one increment below your recommended weight.
- **Errors:** retries come from the SDK, at most twice, with exponential backoff, for rate limits, overload, server errors, timeouts and connection problems. Invalid keys, unknown models, insufficient credits and invalid requests aren't retried.
  - Users see a short message and keep their answers.
  - The administrator also sees a technical reason.
  - Refused, truncated and invalid responses are reported as such.
- **Refusal fallback:** on Sonnet 5.5 and Opus 5.5, server-side refusal fallback (`fallbacks: "default"`) is enabled. If a safety classifier declines in a category it covers, the API retries on another model.

## Deployment

The app is meant for a small private group. **Don't expose it to the internet until you've run `init-admin`, signed in, and checked that a test account you create sees nothing of yours.**

1. **HTTPS is required.** Passwords and session cookies must never travel over plain HTTP. Put the app behind a TLS-terminating reverse proxy (Caddy, nginx, a tunnel such as Cloudflare Tunnel or Tailscale Funnel) or use a host that provides HTTPS.
2. **Persistent storage.** SQLite needs a real, persistent disk. Point `WORKOUT_DB_PATH` at it. The `-wal` and `-shm` files next to the database are part of it, so keep them together. Ephemeral filesystems, such as **Streamlit Community Cloud** and most container platforms without a volume, can lose the database on any restart or redeploy; don't use them without a persistent volume. A small VPS, a home server or a container with a mounted volume works.
3. **Environment:** `WORKOUT_DB_PATH`, and optionally `TRACKER_SESSION_DAYS`, `TRACKER_SESSION_IDLE_DAYS` and the `ANTHROPIC_*` variables (see [Configuration](#configuration)). The Anthropic key is the only secret; keep it in the environment or `.streamlit/secrets.toml`. Passwords are typed into `init-admin` or User Management and stored only as Argon2id hashes, never in files or the repository.
4. **Accounts:** on the server, `python manage.py init-admin`. Then create each friend's account on User Management and give them their password privately.
5. **Run:** `streamlit run app.py --server.headless true --server.port 8501` (as a service, e.g. systemd), behind the proxy. Streamlit itself keeps no secrets.
6. **Backups:** administrators can download a consistent snapshot from Settings. On the server, copy it safely with `sqlite3 data/workouts.db ".backup /backups/workouts-$(date +%F).db"` (cron), or keep the automatic `data/backups/` copies made before migrations, restores and cleanups. Backups contain every account's data and password hashes: store them privately.
7. **Never commit data.** `data/*.db`, `-wal`, `-shm`, `data/backups/`, `.env` and `.streamlit/secrets.toml` are git-ignored. Don't serve the `data/` folder over HTTP.

SQLite is enough for a group of friends: WAL lets reads continue while someone saves, writes wait up to 5 seconds (`busy_timeout`) instead of failing, and no transaction stays open while anyone is logging a workout (workouts are only written when finished, paused or discarded).

## Project layout

```
app.py                  entry point, navigation (sign-in gate), Home page
manage.py               server-side administration: init-admin, reset-password, list-users
views/                  workout, history, progress, routines, exercise_library, friends, leaderboards,
                        settings, account, logout, users (User Management, administrator only),
                        planner (AI Planner), ai_admin (AI Settings, administrator only)
                        (deliberately not named pages/: Streamlit would auto-register that folder and
                        direct URLs such as /workout would bypass app.py and st.navigation)
utils/database.py       schema init, migrations, seeding, CRUD with per-user ownership, backup/restore
utils/auth.py           accounts (administrator-managed), Argon2id passwords, sessions, throttling, init-admin
utils/login.py          the sign-in screen (username and password only)
utils/social.py         friends, sharing, best-set comparisons, leaderboards
utils/planner/          AI Workout Planner (Anthropic SDK): config, usage, schema, context, prompts,
                        validate, client, workout
utils/progression.py    time / session / manual progression (pure functions over history)
utils/plates.py         plate-loading math and JSON snapshots
utils/analytics.py      pandas analytics (volume, e1RM, PRs, muscle sets, frequency, recovery, bodyweight)
utils/editor.py         workout-editor model (session state <-> DB), unit-testable
utils/ui.py             sign-in gate and user-bound connections, shared Streamlit helpers, keypad script
sql/schema.sql          idempotent schema
data/seed.json          muscles, 79 exercises, Cardio & Mobility (the split is added by a migration)
tests/                  pytest suite (temporary databases; fixtures/ holds the v1 schema for migration tests)
.streamlit/config.toml  theme and server settings
```
