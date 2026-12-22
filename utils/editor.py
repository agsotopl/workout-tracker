"""In-memory model for the workout editor (kept in st.session_state).

An active workout lives only here: starting one, typing sets, adding, substituting or reordering never
writes to the database. Writes happen only on Finish (``finish``), Pause & save (``pause``) or discarding
a paused draft. ``session_id`` is None until the workout is first paused or finished.

The model is plain dicts so it survives Streamlit reruns and can be unit-tested:
    {"user_id", "session_id", "status", "routine_id", "routine_name", "max_exercises", "date" (ISO), "notes",
     "exercises": [entry]}
``user_id`` is the owner; a model is only ever shown to and saved by that user (utils/ui.py).
    entry = {"uid", "exercise_id", "name", "tracking_type", "equipment", "is_unilateral", "target_sets",
             "min_reps", "max_reps", "target_minutes", "skipped", "notes",
             "rows": [{"weight", "reps", "rir", "plates"}], "activity": {"done", "minutes", "hr", "notes"},
             "loader": plate cfg | None}   # loader only for plate-loaded exercises (see utils/plates.py)

Weights are typed directly in the workout screen. New rows never carry plates; a set that was logged
with plates (plate-calculator era) keeps them while its weight is unchanged, and editing the weight
saves it as a manual entry. ``loader``/``apply_loader`` remain for programmatic use and are None for
entries built here.
"""
from __future__ import annotations

import copy
import uuid
from typing import Optional

from utils import database as db
from utils import plates
from utils.progression import last_plate_config, recommend


def _uid() -> str:
    return uuid.uuid4().hex[:10]


def default_weight(conn, exercise: dict, as_of, session_id: Optional[int]) -> Optional[float]:
    """Prefill for a new set row: the recommendation, 0 for bodyweight baselines, else blank."""
    rec = recommend(conn, exercise["id"], as_of, session_id)
    if rec.recommended_load is not None:
        return rec.recommended_load
    return 0.0 if exercise["tracking_type"] == "bodyweight_reps" else None


def blank_row(weight: Optional[float], cfg: Optional[dict] = None) -> dict:
    return {"weight": weight, "reps": None, "rir": None, "plates": copy.deepcopy(cfg) if cfg else None}


def initial_loader(conn, exercise: dict, as_of, session_id: Optional[int],
                   current: Optional[dict] = None) -> Optional[dict]:
    """Loader for a plate-loaded exercise: ``current`` (plates already logged in this session) or the
    most recently recorded configuration, under the exercise's current layout and machine settings."""
    if exercise.get("loading_type") != "plate_loaded":
        return None
    cfg = current or last_plate_config(conn, exercise["id"], as_of, session_id)
    return plates.with_exercise_settings(cfg, exercise["plate_layout"], exercise["base_resistance"],
                                         bool(exercise["include_base_resistance"]))


def loader_row(loader: Optional[dict], fallback: Optional[float]) -> dict:
    """New unperformed set: plates from the loader when it holds weight, else the fallback weight."""
    if plates.has_load(loader):
        return blank_row(plates.recorded_weight(loader), loader)
    return blank_row(fallback)


def apply_loader(entry: dict, cfg: dict) -> list[int]:
    """Set the loader and push it to every set without reps. Returns the indices of updated rows."""
    entry["loader"] = cfg
    changed = []
    for i, row in enumerate(entry["rows"]):
        if row["reps"] is None:
            if plates.has_load(cfg):
                row["weight"], row["plates"] = plates.recorded_weight(cfg), copy.deepcopy(cfg)
            else:
                row["weight"], row["plates"] = None, None
            changed.append(i)
    return changed


def _plate_fields(ex: dict) -> dict:
    return {"loading_type": ex["loading_type"], "plate_layout": ex["plate_layout"],
            "base_resistance": ex["base_resistance"], "include_base": bool(ex["include_base_resistance"])}


def new_entry(conn, exercise_id: int, as_of, session_id: Optional[int], targets: Optional[dict] = None) -> dict:
    """Entry for an exercise added (or substituted) in the editor. ``targets`` keeps a slot's targets."""
    ex = db.get_exercise(conn, exercise_id)
    if ex is None:
        raise ValueError("Exercise not found.")
    t = targets if targets and targets.get("tracking_type") == ex["tracking_type"] else None
    sets = (t or {}).get("target_sets") or ex["default_sets"]
    minutes = (t or {}).get("target_minutes") or ex["default_minutes"]
    weight = default_weight(conn, ex, as_of, session_id) if ex["tracking_type"] != "duration" else None
    loader = None
    return {**_plate_fields(ex), "loader": loader,
        "uid": _uid(), "exercise_id": ex["id"], "name": ex["name"], "tracking_type": ex["tracking_type"],
        "equipment": ex["equipment"], "is_unilateral": bool(ex["is_unilateral"]),
        "target_sets": sets,
        "min_reps": (t or {}).get("min_reps") or ex["min_reps"],
        "max_reps": (t or {}).get("max_reps") or ex["max_reps"],
        "target_minutes": minutes, "skipped": False, "notes": "",
        "rows": [loader_row(loader, weight) for _ in range(sets)] if ex["tracking_type"] != "duration" else [],
        "activity": {"done": False, "minutes": minutes, "hr": None, "notes": ""},
    }


def new_model(conn, routine_id: Optional[int], workout_date, item_ids: Optional[list[int]] = None) -> dict:
    """A workout started from a routine (or a custom one), in memory only: nothing is written."""
    iso = db.check_workout_date(workout_date)
    name, items = db.workout_items(conn, routine_id, item_ids)
    return {"user_id": db.uid(conn), "session_id": None, "status": "draft", "routine_id": routine_id,
            "routine_name": name, "date": iso,
            "max_exercises": db.routine_limit(conn, routine_id), "notes": "",
            "exercises": [new_entry(conn, i["exercise_id"], iso, None, targets=i) for i in items]}


def draft_state(model: dict) -> dict:
    """Everything needed to resume a paused workout exactly: exercises, order, targets and every row."""
    return {"version": 1, "exercises": [{k: v for k, v in e.items() if k != "uid"} for e in model["exercises"]]}


def build_model(conn, session_id: int) -> dict:
    """Load a session from the DB into an editor model: a paused workout from its saved state, otherwise
    from its logged rows, prefilling unlogged set rows."""
    state = db.get_draft_state(conn, session_id)  # this user's drafts only
    if state is not None:
        row = conn.execute("SELECT * FROM workout_sessions WHERE id = ? AND user_id = ?",
                           (session_id, db.uid(conn))).fetchone()
        known = db.get_exercises_by_id(conn, [e["exercise_id"] for e in state["exercises"]])
        return {"user_id": db.uid(conn), "session_id": row["id"], "status": "draft", "routine_id": row["routine_id"],
                "routine_name": row["routine_name"], "date": row["workout_date"], "notes": row["notes"],
                "max_exercises": db.routine_limit(conn, row["routine_id"]),
                # Fresh uids so no widget state from before the pause can attach to these rows.
                "exercises": [{**e, "uid": _uid()} for e in state["exercises"] if e["exercise_id"] in known]}
    s = db.get_session(conn, session_id)
    if s is None:
        raise ValueError("Session not found.")
    exercises = []
    for ex in s["exercises"]:
        logged = {x["set_number"]: x for x in ex["sets"]}
        n = max(ex["target_sets"], max(logged, default=0))
        rows, last_weight = [], None
        prefill = None
        info = db.get_exercise(conn, ex["exercise_id"])
        if ex["tracking_type"] != "duration":
            prefill = default_weight(conn, info, s["workout_date"], session_id)
        loader = None
        for i in range(1, n + 1):
            if i in logged:  # logged RIR and plates are kept as recorded
                row = {"weight": logged[i]["weight"], "reps": logged[i]["reps"], "rir": logged[i]["rir"],
                       "plates": logged[i]["plate_config"]}
                last_weight = row["weight"]
            else:
                row = blank_row(last_weight if last_weight is not None else prefill)
            rows.append(row)
        if ex["tracking_type"] == "duration":
            rows = []
        act = ex["activity"]
        default_minutes = ex["target_minutes"] or info["default_minutes"]
        exercises.append({**_plate_fields(info), "loader": loader,
            "uid": _uid(), "exercise_id": ex["exercise_id"], "name": ex["name"],
            "tracking_type": ex["tracking_type"], "equipment": ex["equipment"],
            "is_unilateral": bool(ex["is_unilateral"]), "target_sets": ex["target_sets"],
            "min_reps": ex["min_reps"], "max_reps": ex["max_reps"], "target_minutes": ex["target_minutes"],
            "skipped": bool(ex["skipped"]), "notes": ex["notes"], "rows": rows,
            "activity": {"done": bool(act), "minutes": act["duration_minutes"] if act else default_minutes,
                         "hr": act["average_heart_rate"] if act else None, "notes": act["notes"] if act else ""},
        })
    return {"user_id": db.uid(conn), "session_id": s["id"], "status": s["status"], "routine_id": s["routine_id"],
            "routine_name": s["routine_name"], "date": s["workout_date"], "notes": s["notes"],
            "max_exercises": db.routine_limit(conn, s["routine_id"]),
            "exercises": exercises}


def to_payload(model: dict) -> list[dict]:
    """Convert the editor model to the ``save_session`` exercise payload."""
    out = []
    for e in model["exercises"]:
        act = e["activity"]
        out.append({
            "exercise_id": e["exercise_id"], "target_sets": max(1, len(e["rows"]) or e["target_sets"] or 1),
            "min_reps": e["min_reps"], "max_reps": e["max_reps"], "target_minutes": e["target_minutes"],
            "skipped": e["skipped"], "notes": e["notes"],
            "sets": [{"set_number": i, "weight": r["weight"], "reps": r["reps"], "rir": r["rir"],
                      "plate_config": _row_plates(r)} for i, r in enumerate(e["rows"], start=1)],
            "activity": ({"duration_minutes": act["minutes"], "average_heart_rate": act["hr"], "notes": act["notes"]}
                         if e["tracking_type"] == "duration" and act["done"] else None),
        })
    return out


def _row_plates(row: dict) -> Optional[dict]:
    """A row's plates are saved only while they still produce its weight (manual entry clears them)."""
    cfg = row.get("plates")
    if cfg and row["weight"] is not None and abs(plates.recorded_weight(cfg) - float(row["weight"])) < 0.01:
        return cfg
    return None


def logged_count(model: dict) -> int:
    """Valid sets plus completed activities; a prefilled weight without reps is not a set."""
    return db.count_logged(to_payload(model))


def _check_owner(conn, model: dict) -> None:
    """A workout is only ever saved by the user it belongs to."""
    if model.get("user_id") not in (None, db.uid(conn)):
        raise PermissionError("This workout belongs to another account.")


def finish(conn, model: dict) -> Optional[int]:
    """Complete the workout (one transaction). Returns its ID, or None when nothing was logged, in which
    case nothing is saved and a paused draft of it is deleted. The ID is kept in the model, so finishing
    again updates the same record instead of creating another."""
    _check_owner(conn, model)
    sid = db.finish_workout(conn, model["session_id"], model["date"], model["notes"], to_payload(model),
                            model["routine_id"], model["routine_name"])
    model["session_id"], model["status"] = sid, "completed" if sid else "discarded"
    return sid


def pause(conn, model: dict) -> int:
    """Save the whole unfinished workout to resume later; pausing again updates the same draft."""
    _check_owner(conn, model)
    model["session_id"] = db.pause_workout(conn, model["session_id"], model["date"], model["notes"],
                                           draft_state(model), model["routine_id"], model["routine_name"])
    return model["session_id"]


def discard(conn, model: dict) -> None:
    """Drop the workout. A paused draft is deleted from the database; an unsaved one needs no write."""
    _check_owner(conn, model)
    if model["session_id"] is not None and model["status"] == "draft":
        db.delete_session(conn, model["session_id"])


def parse_weight(text) -> tuple[Optional[float], Optional[str]]:
    """Typed weight -> (value, error). Blank is no value; decimals like 97.5 (or 97,5) are fine."""
    if text is None or str(text).strip() == "":
        return None, None
    try:
        value = float(str(text).strip().replace(",", "."))
    except ValueError:
        return None, "weight must be a number"
    if not 0 <= value <= 2000 or value != value:
        return None, "weight must be 0–2000 lb"
    return value, None


def parse_reps(text) -> tuple[Optional[int], Optional[str]]:
    """Typed reps -> (value, error). Whole numbers 1–200."""
    if text is None or str(text).strip() == "":
        return None, None
    raw = str(text).strip()
    if not raw.isdigit():
        return None, "reps must be a whole number"
    value = int(raw)
    if not 1 <= value <= 200:
        return None, "reps must be 1–200"
    return value, None


def fmt_input(value) -> str:
    """Model value -> text shown in an input (97.5 -> "97.5", 100.0 -> "100", None -> "")."""
    if value is None:
        return ""
    return f"{float(value):g}"


def add_row(entry: dict) -> dict:
    """Append a set, prefilled with the weight of the last set that has one."""
    prev = next((r["weight"] for r in reversed(entry["rows"]) if r["weight"] is not None), None)
    entry["rows"].append(blank_row(prev))
    return entry["rows"][-1]


def resistance_count(model: dict, exclude_skipped: bool = False) -> int:
    """Weight/bodyweight exercises in the workout (duration exercises don't count toward the limit)."""
    return sum(1 for e in model["exercises"]
               if e["tracking_type"] != "duration" and not (exclude_skipped and e["skipped"]))


def limit(model: dict) -> int:
    """Most weight/bodyweight exercises this workout may hold (its routine's limit)."""
    return model.get("max_exercises") or db.MAX_EXERCISES


def can_add(model: dict) -> bool:
    return resistance_count(model) < limit(model)


def move(model: dict, uid: str, delta: int) -> None:
    ex = model["exercises"]
    i = next(k for k, e in enumerate(ex) if e["uid"] == uid)
    j = i + delta
    if 0 <= j < len(ex):
        ex[i], ex[j] = ex[j], ex[i]


def remove(model: dict, uid: str) -> None:
    model["exercises"] = [e for e in model["exercises"] if e["uid"] != uid]


def substitute(conn, model: dict, uid: str, new_exercise_id: int) -> None:
    """Swap the exercise in a slot, keeping the slot's targets when the tracking type matches."""
    for k, e in enumerate(model["exercises"]):
        if e["uid"] == uid:
            model["exercises"][k] = new_entry(conn, new_exercise_id, model["date"], model["session_id"], targets=e)
            return
