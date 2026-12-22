"""Routines: build your own from the exercise library, edit, replace, reorder, duplicate, delete.

Past workouts keep their own snapshots, so nothing here changes recorded history.
"""
import uuid

import streamlit as st

from utils import database as db
from utils import editor
from utils.ui import connect, flash, prescription, request_workout, setup_page, show_flash

setup_page()
ST = st.session_state
MODEL = "rt_model"  # routine being edited: {"id", "items": [...]}; the name lives in ST["rt_name"]
PICK = "rt_pick"    # picker target: an item uid (replace) or "add"


def _item(ex: dict, targets: dict | None = None) -> dict:
    """Routine item for an exercise; ``targets`` keeps sets/reps of the slot it replaces when compatible."""
    t = targets if targets and targets["tracking_type"] == ex["tracking_type"] else {}
    return {"uid": uuid.uuid4().hex[:10], "exercise_id": ex["id"], "name": ex["name"],
            "tracking_type": ex["tracking_type"],
            "target_sets": t.get("target_sets") or ex.get("default_sets") or 3,
            "min_reps": t.get("min_reps") or ex.get("min_reps"), "max_reps": t.get("max_reps") or ex.get("max_reps"),
            "target_minutes": t.get("target_minutes") or ex.get("default_minutes"), "notes": t.get("notes", "")}


def _limit() -> int:
    """The exercise limit typed in the editor (the default while the field is blank or invalid)."""
    value, err = editor.parse_reps(ST.get("rt_max", ""))
    return value if value and not err and db.LIMIT_RANGE[0] <= value <= db.LIMIT_RANGE[1] else db.MAX_EXERCISES


def _limit_reached(items: list[dict]) -> bool:
    return sum(1 for i in items if i["tracking_type"] != "duration") >= _limit()


# ---------------------------------------------------------------------------
# Callbacks
# ---------------------------------------------------------------------------

def cb_open(routine_id) -> None:
    items = []
    name, limit = "", db.MAX_EXERCISES
    if routine_id is not None:
        with connect() as conn:
            routine = db.get_routine(conn, routine_id)
            name, limit = routine["name"], routine["max_exercises"]
            for it in db.get_routine_exercises(conn, routine_id):
                items.append({**it, "uid": uuid.uuid4().hex[:10]})
    ST[MODEL] = {"id": routine_id, "items": items}
    ST["rt_name"] = name
    ST["rt_max"] = str(limit)
    ST.pop(PICK, None)


def cb_duplicate(routine_id: int) -> None:
    """Copy the saved routine and open the copy (unsaved edits are left behind)."""
    with connect() as conn:
        new_id = db.duplicate_routine(conn, routine_id)
        new_name = db.get_routine(conn, new_id)["name"]
    cb_open(new_id)
    flash(f"Created {new_name}. Edit it below.")


def cb_copy_split() -> None:
    with connect() as conn:
        n = len(db.copy_default_split(conn))
    flash(f"Copied {n} routines. They're yours to edit.")


def cb_close() -> None:
    ST.pop(MODEL, None)
    ST.pop(PICK, None)


def sync(model: dict) -> list[str]:
    """Copy the sets/reps fields into the model; returns validation messages."""
    errors = []
    value, err = editor.parse_reps(ST.get("rt_max", ""))
    if err or value is None or not db.LIMIT_RANGE[0] <= value <= db.LIMIT_RANGE[1]:
        errors.append(f"Exercise limit must be a whole number from {db.LIMIT_RANGE[0]} to {db.LIMIT_RANGE[1]}")
    for n, it in enumerate(model["items"], start=1):
        u = it["uid"]
        if it["tracking_type"] == "duration":
            fields = (("rs", "target_sets"), ("rmin", "target_minutes"))
        else:
            fields = (("rs", "target_sets"), ("rlo", "min_reps"), ("rhi", "max_reps"))
        for prefix, field in fields:
            key = f"{prefix}-{u}"
            if key not in ST:
                continue
            raw = str(ST[key]).strip()
            if field == "target_minutes":
                value, err = editor.parse_weight(raw)
                err = "minutes must be a number" if err else None
            else:
                value, err = editor.parse_reps(raw)
                err = err.replace("reps", "sets" if field == "target_sets" else "reps") if err else None
            if err:
                errors.append(f"{n}. {it['name']}: {err}")
            elif value is None and field == "target_sets":
                errors.append(f"{n}. {it['name']}: sets are required")
            else:
                it[field] = value
        if it["min_reps"] and it["max_reps"] and it["max_reps"] < it["min_reps"]:
            errors.append(f"{n}. {it['name']}: max reps is below min reps")
    return errors


def cb_move(uid: str, delta: int) -> None:
    items = ST[MODEL]["items"]
    sync(ST[MODEL])
    i = next(k for k, it in enumerate(items) if it["uid"] == uid)
    if 0 <= i + delta < len(items):
        items[i], items[i + delta] = items[i + delta], items[i]


def cb_remove(uid: str) -> None:
    sync(ST[MODEL])
    ST[MODEL]["items"] = [it for it in ST[MODEL]["items"] if it["uid"] != uid]
    if ST.get(PICK) == uid:
        ST.pop(PICK)


def cb_pick_for(target: str) -> None:
    sync(ST[MODEL])
    ST[PICK] = None if ST.get(PICK) == target else target


def cb_picked() -> None:
    """An exercise was chosen in the picker: replace in place, or add at the end."""
    ex_id, target = ST.get("rt_choice"), ST.get(PICK)
    ST["rt_choice"] = None
    if not ex_id or not target:
        return
    model = ST[MODEL]
    sync(model)
    with connect() as conn:
        ex = db.get_exercise(conn, ex_id)
    if target == "add":
        if ex["tracking_type"] != "duration" and _limit_reached(model["items"]):
            flash(f"This routine's limit is {_limit()} exercises. Raise it to add more.", "warning")
        else:
            model["items"].append(_item(ex))
    else:
        for k, it in enumerate(model["items"]):
            if it["uid"] == target:
                model["items"][k] = _item(ex, it)
    ST.pop(PICK, None)


# ---------------------------------------------------------------------------
# Exercise picker
# ---------------------------------------------------------------------------

def picker(title: str) -> None:
    with st.container(border=True, key="rt-picker"):
        st.markdown(f"**{title}**")
        with connect() as conn:
            muscles = {m["id"]: m["name"] for m in db.list_muscle_groups(conn)}
        with st.container(horizontal=True, wrap=False, gap="small"):
            muscle = st.selectbox("Muscle", list(muscles), index=None, format_func=muscles.get,
                                  placeholder="Any", key="rt_muscle")
            equipment = st.selectbox("Equipment", db.EQUIPMENT, index=None, placeholder="Any", key="rt_equipment")
        show_all = st.toggle("Include exercises not available at my gym", key="rt_all")
        with connect() as conn:
            found = db.list_exercises(conn, muscle_id=muscle, equipment=equipment,
                                      available=None if show_all else True)
        labels = {e["id"]: e["name"] + ("" if e["available"] else " (unavailable)") for e in found}
        st.selectbox(f"Exercise ({len(found)})", list(labels), index=None, key="rt_choice", format_func=labels.get,
                     placeholder="Search by name…", on_change=cb_picked)
        st.button("Cancel", key="rt-pick-cancel", type="tertiary", on_click=cb_pick_for, args=(ST[PICK],))


# ---------------------------------------------------------------------------
# Screens
# ---------------------------------------------------------------------------

@st.dialog("Delete this routine?")
def confirm_delete(routine_id: int, name: str) -> None:
    st.write(f"**{name}** will be removed. Workouts you've already logged with it are kept unchanged.")
    with st.container(horizontal=True, wrap=False, gap="small"):
        confirm = st.button("Delete", type="primary", width="stretch")
        cancel = st.button("Cancel", width="stretch")
    if confirm:
        with connect() as conn:
            db.delete_routine(conn, routine_id)
        cb_close()
        flash(f"Deleted {name}.")
        st.rerun()
    if cancel:
        st.rerun()


def list_screen() -> None:
    st.title("Routines")
    show_flash()
    st.button("Create routine", type="primary", icon=":material/add:", width="stretch", on_click=cb_open,
              args=(None,))
    with connect() as conn:
        routines = db.list_routines(conn)
        details = {r["id"]: db.get_routine_exercises(conn, r["id"]) for r in routines}
    if not routines:
        st.info("No routines yet. Create one, or start from the default five-day split and change it as you like.")
        st.button("Copy the default split", key="rt-copy-split", width="stretch", on_click=cb_copy_split)
    for r in routines:
        items = details[r["id"]]
        with st.container(border=True, gap="xsmall", key=f"rt-{r['id']}"):
            count = f"{len(items)} exercise{'s' if len(items) != 1 else ''}"
            st.markdown(f"**{r['name']}**  \n<small>{count}</small>", unsafe_allow_html=True)
            if r["resistance_count"] > r["max_exercises"]:
                st.caption(f":orange[More than its limit of {r['max_exercises']} exercises. Edit to choose which "
                           "to keep or raise the limit.]")
            if items:
                st.markdown("  \n".join(f"<small>{it['name']} · {prescription(it)}</small>" for it in items),
                            unsafe_allow_html=True)
            with st.container(horizontal=True, wrap=False, gap="small"):
                st.button("Edit", key=f"edit-{r['id']}", icon=":material/edit:", width="stretch",
                          on_click=cb_open, args=(r["id"],))
                if st.button("Start workout", key=f"start-{r['id']}", icon=":material/play_arrow:",
                             width="stretch", type="primary", disabled=not items):
                    # Over-limit routines open the start screen to choose today's exercises. An active
                    # workout is never replaced: the Workout page asks what to do with it first.
                    request_workout({"kind": "start", "routine_id": r["id"], "label": f"start {r['name']}"})
                    st.switch_page("views/workout.py")


def editor_screen() -> None:
    model = ST[MODEL]
    st.title("New routine" if model["id"] is None else "Edit routine")
    show_flash()
    st.text_input("Routine name", key="rt_name", placeholder="e.g. Push A")
    with st.container(horizontal=True, wrap=False, gap="small", vertical_alignment="bottom", key="rt-limit"):
        st.text_input("Exercise limit", key="rt_max", width=120)
        items = model["items"]
        lifts = sum(1 for i in items if i["tracking_type"] != "duration")
        limit = _limit()
        st.caption(f"{lifts} of {limit} exercises" + (" · cardio and mobility don't count"
                                                     if lifts != len(items) else ""))
    if lifts > limit:
        st.warning(f"This routine has {lifts} exercises. Remove {lifts - limit} or raise the limit to save it; "
                   "you choose which to keep.")

    for n, it in enumerate(items):
        u = it["uid"]
        with st.container(border=True, gap="xsmall", key=f"rti-{u}"):
            with st.container(horizontal=True, wrap=False, gap="small", vertical_alignment="center",
                              key=f"rth-{u}"):
                st.markdown(f"**{n + 1}. {it['name']}**", width="stretch")
                st.button("", key=f"up-{u}", icon=":material/arrow_upward:", on_click=cb_move, args=(u, -1),
                          disabled=n == 0)
                st.button("", key=f"dn-{u}", icon=":material/arrow_downward:", on_click=cb_move, args=(u, 1),
                          disabled=n == len(items) - 1)
            with st.container(horizontal=True, wrap=False, gap="small", key=f"rtt-{u}"):
                st.text_input("Sets", key=f"rs-{u}", value=editor.fmt_input(it["target_sets"]))
                if it["tracking_type"] == "duration":
                    st.text_input("Minutes", key=f"rmin-{u}", value=editor.fmt_input(it["target_minutes"]))
                else:
                    st.text_input("Min reps", key=f"rlo-{u}", value=editor.fmt_input(it["min_reps"]))
                    st.text_input("Max reps", key=f"rhi-{u}", value=editor.fmt_input(it["max_reps"]))
            with st.container(horizontal=True, wrap=False, gap="small", key=f"rta-{u}"):
                st.button("Swap", key=f"swap-{u}", icon=":material/swap_horiz:", width="stretch",
                          on_click=cb_pick_for, args=(u,))
                st.button("Remove", key=f"rm-{u}", icon=":material/close:", width="stretch",
                          on_click=cb_remove, args=(u,))
            if ST.get(PICK) == u:
                picker(f"Replace {it['name']}")

    if ST.get(PICK) == "add":
        picker("Add an exercise")
    elif not _limit_reached(items):
        st.button("Add exercise", icon=":material/add:", width="stretch", on_click=cb_pick_for, args=("add",))

    errors = sync(model)
    if errors:
        st.caption(":red[" + "; ".join(errors) + "]")
    with st.container(horizontal=True, wrap=False, gap="small"):
        save = st.button("Save routine", type="primary", width="stretch",
                         disabled=bool(errors) or lifts > limit)
        st.button("Cancel", width="stretch", on_click=cb_close)
    if save:
        try:
            with connect() as conn:
                db.save_routine(conn, model["id"], ST.get("rt_name", ""), items, limit)
            flash(f"Saved {ST['rt_name'].strip()}.")
            cb_close()
            st.rerun()
        except ValueError as exc:
            st.error(str(exc))

    if model["id"] is not None:
        with st.container(horizontal=True, wrap=False, gap="small"):
            st.button("Duplicate", icon=":material/content_copy:", width="stretch", on_click=cb_duplicate,
                      args=(model["id"],))
            if st.button("Delete", icon=":material/delete:", width="stretch"):
                with connect() as conn:
                    confirm_delete(model["id"], db.get_routine(conn, model["id"])["name"])
    st.caption("Changing a routine never changes workouts you've already logged.")


if MODEL in ST:
    editor_screen()
else:
    list_screen()
