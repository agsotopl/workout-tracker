"""Exercise library: the shared catalog, with your own equipment, progression and availability settings.

Everyone sees the same exercises. Each person's loading, progression, volume multiplier and "at my gym"
settings are their own. Only administrators create, rename, archive or delete catalog exercises; exercises in
use are archived, never deleted."""
import pandas as pd
import streamlit as st

from utils import database as db
from utils import plates
from utils.progression import RULE_LABELS
from utils.ui import EDITOR_KEY, connect, flash, setup_page, show_flash

user = setup_page()
ADMIN = user["is_admin"]
st.title("Exercise Library")
show_flash()
ST = st.session_state

with connect() as conn:
    muscles = db.list_muscle_groups(conn)
m_names = {m["id"]: m["name"] for m in muscles}

with st.expander("Filters", icon=":material/filter_list:", expanded=True):
    search = st.text_input("Search", placeholder="e.g. press, curl", key="lib_search")
    c1, c2, c3 = st.columns(3)
    region = c1.selectbox("Body region", db.BODY_REGIONS, index=None, placeholder="Any", key="lib_region")
    muscle = c2.selectbox("Muscle", list(m_names), index=None, format_func=m_names.get, placeholder="Any",
                          key="lib_muscle")
    equipment = c3.selectbox("Equipment", db.EQUIPMENT, index=None, placeholder="Any", key="lib_equipment")
    availability = st.segmented_control("At my gym", ["Available", "Unavailable"], key="lib_avail",
                                        help="Leave unselected to show both.")
    show_archived = st.toggle("Include archived", key="lib_archived")

with connect() as conn:
    rows = db.list_exercises(conn, include_archived=show_archived, region=region, muscle_id=muscle,
                             equipment=equipment, search=search,
                             available=None if availability is None else availability == "Available")

st.caption(f"{len(rows)} exercise(s). Tick **At gym** to mark what your gym has; routine builders show "
           "those by default. Unavailable exercises and their history are always kept.")
if rows:
    for r in rows:
        rule = db.progression_rule(r)
        r["progression"] = RULE_LABELS[rule] + {
            "time": f" · {r['progression_days']} d", "sessions": f" · {r['progression_sessions']} sessions",
            "manual": f" · review {r['progression_days']} d" if r["progression_review"] else ""}[rule]
    columns = ["name", "available", "equipment", "loading_type", "primary_muscles", "secondary_muscles",
               "tracking_type", "progression", "weight_increment", "weight_multiplier", "active"]
    table = pd.DataFrame(rows)[columns].astype({"available": bool})
    ids = [r["id"] for r in rows]
    # Keyed by the rows shown so edits can never land on a different exercise after filtering.
    edited = st.data_editor(
        table, hide_index=True, width="stretch", disabled=[c for c in columns if c != "available"],
        key=f"lib_table-{ST.setdefault('lib_table_ver', 0)}-{hash(tuple(ids))}",
        column_config={
            "name": "Exercise", "available": st.column_config.CheckboxColumn("At gym"),
            "equipment": "Equipment", "primary_muscles": "Primary",
            "secondary_muscles": "Secondary", "tracking_type": "Tracking", "loading_type": "Loading",
            "progression": "Progression",
            "weight_increment": st.column_config.NumberColumn("Increase (lb)", format="%g"),
            "weight_multiplier": st.column_config.NumberColumn("Volume ×", format="%g"),
            "active": st.column_config.CheckboxColumn("Active"),
        },
    )
    changed = [(ex_id, bool(new)) for ex_id, old, new in zip(ids, table["available"], edited["available"])
               if bool(old) != bool(new)]
    if changed:
        with connect() as conn:
            for ex_id, available in changed:
                db.set_exercise_available(conn, ex_id, available)
        ST["lib_table_ver"] += 1
        st.rerun()

st.markdown(
    "<small>**Conventions:** dumbbell loads are per dumbbell; barbell loads are total including the bar; "
    "machine/cable loads are the stack or total plates. Unilateral exercises log reps per side. "
    "Volume = weight × reps × multiplier (2 for a pair of dumbbells or a per-side unilateral movement). "
    "Plate-loaded machines record the plates loaded (machine resistance only if configured). "
    "Progression defaults by equipment: dumbbells +5 lb every 7 days; fixed EZ bars +10 lb every 14 days "
    "(20 lb steps: manual, review every 14 days); selectorized machines and cables +7.5 lb every 3 sessions; "
    "plate-loaded machines and barbells and bodyweight movements manual. Increase 0 turns off automatic "
    "increases.</small>",
    unsafe_allow_html=True,
)


def exercise_form(prefix: str, ex: dict | None) -> tuple[dict, list[int], list[int], bool]:
    """The catalog definition (editable by administrators only) and your own settings (always editable)."""
    ex = ex or {}
    shared = not ADMIN  # read-only for everyone else
    if shared:
        st.caption("The exercise itself is shared by everyone; an administrator maintains it. Loading, "
                   "progression, volume multiplier and availability below are yours alone.")
    name = st.text_input("Name", value=ex.get("name", ""), key=f"{prefix}-name", disabled=shared)
    c1, c2, c3 = st.columns(3)
    equipment = c1.selectbox("Equipment", db.EQUIPMENT, key=f"{prefix}-eq", disabled=shared,
                             index=db.EQUIPMENT.index(ex.get("equipment", "dumbbell")))
    ex_type = c2.selectbox("Type", db.EXERCISE_TYPES, key=f"{prefix}-type", disabled=shared,
                           index=db.EXERCISE_TYPES.index(ex.get("exercise_type", "isolation")))
    tracking = c3.selectbox("Tracking", db.TRACKING_TYPES, key=f"{prefix}-track", disabled=shared,
                            index=db.TRACKING_TYPES.index(ex.get("tracking_type", "weight_reps")),
                            help="weight_reps: load × reps. bodyweight_reps: reps with optional added load. "
                                 "duration: minutes.")
    primary = st.multiselect("Primary muscles", list(m_names), default=ex.get("primary_ids", []),
                             format_func=m_names.get, key=f"{prefix}-prim", disabled=shared)
    secondary = st.multiselect("Secondary muscles", list(m_names), default=ex.get("secondary_ids", []),
                               format_func=m_names.get, key=f"{prefix}-sec", disabled=shared)
    unilateral = st.toggle("Unilateral (reps per side)", value=bool(ex.get("is_unilateral", 0)), key=f"{prefix}-uni",
                           disabled=shared)
    c1, c2, c3, c4 = st.columns(4)
    sets = c1.number_input("Default sets", min_value=1, max_value=20, step=1, value=int(ex.get("default_sets", 3)),
                           key=f"{prefix}-sets", disabled=shared)
    lo = c2.number_input("Min reps", min_value=1, max_value=100, step=1, value=ex.get("min_reps"), key=f"{prefix}-lo",
                         disabled=shared)
    hi = c3.number_input("Max reps", min_value=1, max_value=100, step=1, value=ex.get("max_reps"), key=f"{prefix}-hi",
                         disabled=shared)
    minutes = c4.number_input("Default min", min_value=1.0, max_value=600.0, step=1.0, format="%g",
                              value=ex.get("default_minutes"), key=f"{prefix}-min", disabled=shared)
    notes = st.text_input("Notes", value=ex.get("notes", ""), key=f"{prefix}-notes", disabled=shared)

    st.markdown("**Your loading and progression**")
    multiplier = st.number_input("Volume multiplier", min_value=0.5, max_value=10.0, step=0.5, format="%g",
                                 value=float(ex.get("weight_multiplier", 1.0)), key=f"{prefix}-mult",
                                 help="2 when you log one dumbbell of a pair, or reps per side.")
    seed = {"rule": db.progression_rule(ex) if ex else "time", "inc": float(ex.get("weight_increment", 5.0)),
            "pdays": int(ex.get("progression_days", 7)), "psess": int(ex.get("progression_sessions", 3)),
            "review": bool(ex.get("progression_review", 0))}
    for suffix, value in seed.items():
        ST.setdefault(f"{prefix}-{suffix}", value)
    loading = st.selectbox(
        "Loading", db.LOADING_TYPES, key=f"{prefix}-load",
        index=db.LOADING_TYPES.index(ex.get("loading_type", "standard")),
        format_func={"standard": "Standard (dumbbell, fixed bar, stack)", "plate_loaded": "Plate-loaded"}.get,
        on_change=_loading_changed, args=(prefix, name, equipment, tracking),
        help="Plate-loaded: you log the total weight of the plates loaded.")
    layout, base, include_base = ex.get("plate_layout", "symmetric"), float(ex.get("base_resistance", 0)), \
        bool(ex.get("include_base_resistance", 0))
    if loading == "plate_loaded":
        layout = st.radio("Loading points", plates.LAYOUTS, index=plates.LAYOUTS.index(layout),
                          format_func=plates.LAYOUT_LABELS.get, key=f"{prefix}-layout",
                          on_change=_layout_changed, args=(prefix,),
                          help="Sets the default increase: 10 lb for two loading points (a 5 lb plate each), "
                               "5 lb for a single point.")
        c1, c2 = st.columns(2)
        base = c1.number_input("Unloaded machine resistance (lb)", min_value=0.0, max_value=1000.0, step=5.0,
                               format="%g", value=base, key=f"{prefix}-base",
                               help="Optional. Sled or lever weight with no plates.")
        include_base = c2.toggle("Count machine resistance in recorded weight", value=include_base,
                                 key=f"{prefix}-incbase",
                                 help="Off by default: recorded weight is plates only. Changing this later makes "
                                      "old and new loads not directly comparable.")
        if layout != ex.get("plate_layout", layout) and ex.get("id"):
            st.caption("Past records keep their plates; new sets use the new loading points.")

    st.selectbox("Equipment defaults", list(db.PROGRESSION_PRESETS), index=None, key=f"{prefix}-preset",
                 format_func=lambda k: db.PROGRESSION_PRESETS[k][0], placeholder="Fill in from equipment type…",
                 on_change=_apply_preset, args=(prefix,),
                 help="Fills the progression fields below; you can still change each one.")
    rule = st.segmented_control("Progression mode", db.PROGRESSION_RULES, key=f"{prefix}-rule", required=True,
                                format_func=RULE_LABELS.get)
    c1, c2 = st.columns(2)
    increment = c1.number_input("Increase (lb)", min_value=0.0, max_value=100.0, step=0.5, format="%g",
                                key=f"{prefix}-inc",
                                help="Added once the interval is reached (also shown as the next available "
                                     "weight). 0 turns off automatic increases.")
    if rule == "time":
        c2.number_input("Days at a weight before increasing", min_value=1, max_value=60, step=1,
                        key=f"{prefix}-pdays")
    elif rule == "sessions":
        c2.number_input("Sessions at a weight before increasing", min_value=1, max_value=20, step=1,
                        key=f"{prefix}-psess",
                        help="Completed workouts that included this exercise at its current working weight.")
    else:
        review = c2.toggle("Review reminder", key=f"{prefix}-review",
                           help="Flags the exercise after a number of days at the same weight. Never changes the "
                                "recommendation.")
        if review:
            c2.number_input("Review after (days)", min_value=1, max_value=60, step=1, key=f"{prefix}-pdays")
    st.caption({"time": "Recommends one increase once the weight has been unchanged for the interval.",
                "sessions": "Counts completed sessions at the current working weight; a different weight "
                            "restarts the count at 1.",
                "manual": "Always recommends the last working weight; you decide when to go up."}[rule])

    available = st.toggle("Available at my gym", value=bool(ex.get("available", 1)), key=f"{prefix}-avail",
                          help="Routine builders list available exercises by default.")
    active = st.toggle("Active", value=bool(ex.get("active", 1)), key=f"{prefix}-active", disabled=shared,
                       help="Archived exercises are hidden from everyone's pickers but kept in history "
                            "(administrators).")
    fields = dict(name=name, equipment=equipment, exercise_type=ex_type, tracking_type=tracking,
                  weight_increment=increment, default_sets=sets, min_reps=lo, max_reps=hi, default_minutes=minutes,
                  weight_multiplier=multiplier, is_unilateral=unilateral, notes=notes, loading_type=loading,
                  plate_layout=layout, base_resistance=base, include_base_resistance=include_base,
                  progression_mode="manual" if rule == "manual" else "auto",
                  progression_basis="sessions" if rule == "sessions" else "days",
                  progression_days=ST.get(f"{prefix}-pdays", seed["pdays"]),
                  progression_sessions=ST.get(f"{prefix}-psess", seed["psess"]),
                  progression_review=rule == "manual" and ST.get(f"{prefix}-review", seed["review"]),
                  available=available)
    return fields, primary, secondary, active


def _fill(prefix: str, fields: dict) -> None:
    """Put progression field values into the form's widgets."""
    if "progression_mode" in fields:
        ST[f"{prefix}-rule"] = db.progression_rule(fields)
    for field, suffix, cast in (("weight_increment", "inc", float), ("progression_days", "pdays", int),
                                ("progression_sessions", "psess", int), ("progression_review", "review", bool)):
        if field in fields:
            ST[f"{prefix}-{suffix}"] = cast(fields[field])


def _loading_changed(prefix: str, name: str, equipment: str, tracking: str) -> None:
    """Plate-loaded exercises default to manual progression; standard ones to their equipment default."""
    loading = ST[f"{prefix}-load"]
    key = db.default_preset({"name": name, "equipment": equipment, "tracking_type": tracking,
                             "loading_type": loading, "plate_layout": ST.get(f"{prefix}-layout", "symmetric")})
    _fill(prefix, db.preset_fields(key, {"plate_layout": ST.get(f"{prefix}-layout", "symmetric")}) if key
          else {"progression_mode": "auto", "progression_basis": "days"})


def _layout_changed(prefix: str) -> None:
    ST[f"{prefix}-inc"] = db.plate_increment(ST[f"{prefix}-layout"])


def _apply_preset(prefix: str) -> None:
    key = ST[f"{prefix}-preset"]
    if key:
        _fill(prefix, db.preset_fields(key, {"plate_layout": ST.get(f"{prefix}-layout", "symmetric")}))


st.divider()
modes = ["Edit exercise", "New exercise"] if ADMIN else ["Edit exercise"]
mode = st.segmented_control("Manage", modes, default="Edit exercise", key="lib_mode")

if mode == "New exercise":
    ver = ST.setdefault("lib_new_ver", 0)
    with st.container(border=True):
        fields, primary, secondary, _ = exercise_form(f"new{ver}", None)
        if st.button("Create exercise", type="primary"):
            try:
                with connect() as conn:
                    db.create_exercise(conn, fields, primary, secondary)
                ST["lib_new_ver"] += 1  # fresh, empty form
                flash(f"Created {fields['name']}.")
                st.rerun()
            except Exception as exc:
                st.error(f"Could not create: {exc}")
elif mode == "Edit exercise":
    with connect() as conn:
        everything = db.list_exercises(conn, include_archived=True)
    names = {e["id"]: e["name"] + ("" if e["active"] else " (archived)") for e in everything}
    ex_id = st.selectbox("Exercise", list(names), index=None, format_func=names.get,
                         placeholder="Choose an exercise to edit", key="lib_edit")
    if ex_id:
        with connect() as conn:
            ex = db.get_exercise(conn, ex_id)
            refs = db.exercise_references(conn, ex_id)
        # The workout open in this session isn't saved yet, but it still depends on the exercise.
        active_workout = st.session_state.get(EDITOR_KEY)
        refs["open"] = int(bool(active_workout) and any(e["exercise_id"] == ex_id
                                                        for e in active_workout["exercises"]))
        with st.container(border=True):
            fields, primary, secondary, active = exercise_form(f"edit-{ex_id}", ex)
            if st.button("Save changes", type="primary"):
                try:
                    with connect() as conn:
                        if ADMIN:  # the shared definition, plus your own settings
                            db.update_exercise(conn, ex_id, fields, primary, secondary)
                            db.set_exercise_active(conn, ex_id, active)
                        else:      # only your own settings; the shared definition is untouched
                            db.save_exercise_settings(conn, ex_id, {k: fields[k] for k in db.USER_FIELDS})
                    flash(f"Saved {fields['name']}. Recommendations use the new progression rule from now on.")
                    st.rerun()
                except Exception as exc:
                    st.error(f"Could not save: {exc}")
        uses = [f"{n} {label}{'s' if n != 1 else ''}" for n, label in (
            (refs["workouts"], "recorded workout"), (refs["paused"], "paused workout"),
            (refs["routines"], "routine"), (refs["open"], "open workout")) if n]
        if not ADMIN:
            pass  # archiving and deleting shared exercises is for administrators
        elif uses:
            st.caption(f"Used by {', '.join(uses)}, so it can't be deleted. Turn off **Active** to archive it: "
                       "it disappears from exercise pickers, while history, routines and paused workouts keep it. "
                       "Turn **Active** back on to restore it.")
        elif st.button("Delete exercise permanently", icon=":material/delete:", key="lib_delete"):
            try:
                with connect() as conn:
                    db.delete_exercise(conn, ex_id)
            except ValueError as exc:
                st.error(str(exc))
            else:
                st.session_state.pop("lib_edit", None)
                flash("Exercise deleted.")
                st.rerun()
