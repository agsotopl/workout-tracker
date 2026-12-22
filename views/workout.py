"""Workout logging: start or resume a workout, log sets or minutes, then finish, pause or discard it.

The active workout lives in session state only. The database is written when the workout is finished,
paused (Pause & save) or a paused draft is discarded; never while sets are being entered.
"""
import sqlite3

import streamlit as st

from utils import database as db
from utils import editor
from utils import social
from utils.progression import last_session_weights, recommend
from utils.ui import (EDITOR_KEY, close_editor, connect, flash, fmt_lb, fmt_num, friend_text, last_session_text,
                      open_editor, prescription, run_pending, setup_page, show_flash, start_workout)

setup_page()
ST = st.session_state
CUSTOM = "custom"


def bind(key: str, value) -> str:
    """Seed a widget's state from the model the first time it renders (or after navigation)."""
    if key not in ST:
        ST[key] = value
    return key


# ---------------------------------------------------------------------------
# Callbacks (run before the next script pass, so they may reset widget state)
# ---------------------------------------------------------------------------

def cb_start() -> None:
    choice = ST.get("start_routine")
    picked = ST.get(f"start_items-{choice}")  # only set for routines over the exercise limit
    try:
        if picked is not None:  # cardio/mobility items in the routine always come along
            with connect() as conn:
                picked = list(picked) + [i["id"] for i in db.get_routine_exercises(conn, choice)
                                         if i["tracking_type"] == "duration"]
        start_workout(None if choice == CUSTOM else choice, ST.get("start_date"), picked)
    except ValueError as exc:
        flash(str(exc), "error")


def cb_resume(session_id: int) -> None:
    open_editor(session_id)


def cb_move(uid: str, delta: int) -> None:
    editor.move(ST[EDITOR_KEY], uid, delta)


def cb_remove(uid: str) -> None:
    editor.remove(ST[EDITOR_KEY], uid)


def cb_substitute(uid: str) -> None:
    new_id = ST.get(f"sub-{uid}")
    if new_id:
        with connect() as conn:
            editor.substitute(conn, ST[EDITOR_KEY], uid, new_id)


def cb_add() -> None:
    ex_id = ST.get("add_ex")
    if not ex_id:
        return
    model = ST[EDITOR_KEY]
    with connect() as conn:
        entry = editor.new_entry(conn, ex_id, model["date"], model["session_id"])
    if entry["tracking_type"] != "duration" and not editor.can_add(model):
        flash(f"This workout can have at most {editor.limit(model)} exercises.", "warning")
    else:
        model["exercises"].append(entry)
    ST["add_ex"] = None


def cb_add_set(uid: str) -> None:
    model = ST[EDITOR_KEY]
    sync_from_widgets(model)
    entry = next(e for e in model["exercises"] if e["uid"] == uid)
    row = editor.add_row(entry)
    i = len(entry["rows"]) - 1
    ST[f"w-{uid}-{i}"] = editor.fmt_input(row["weight"])  # replaces stale state from a removed row
    ST[f"r-{uid}-{i}"] = ""
    ST[f"n-{uid}"] = len(entry["rows"])  # keep the menu's set count in step


def cb_save_routine(routine_id) -> None:
    """Explicitly save this workout's exercises and targets to a routine (new or the one it came from)."""
    model = ST[EDITOR_KEY]
    sync_from_widgets(model)
    items = [{"exercise_id": e["exercise_id"], "target_sets": max(1, len(e["rows"]) or e["target_sets"] or 1),
              "min_reps": e["min_reps"], "max_reps": e["max_reps"], "target_minutes": e["target_minutes"]}
             for e in model["exercises"]]
    try:
        with connect() as conn:
            if routine_id is None:
                db.save_routine(conn, None, ST.get("save_routine_name", ""), items)
                flash(f"Saved as routine {ST.get('save_routine_name', '').strip()}.")
            else:
                db.save_routine(conn, routine_id, db.get_routine(conn, routine_id)["name"], items)
                flash("Routine updated with this workout's exercises.")
    except (ValueError, KeyError, TypeError) as exc:
        flash(f"Could not save routine: {exc}", "error")


def sync_from_widgets(model: dict) -> None:
    """Copy current widget values into the model (callbacks run before widgets re-render)."""
    if "wk_date" in ST:
        model["date"] = ST["wk_date"].isoformat()
    model["notes"] = ST.get("wk_notes", model["notes"])
    for ex in model["exercises"]:
        uid = ex["uid"]
        ex["skipped"] = ST.get(f"sk-{uid}", ex["skipped"])
        ex["notes"] = ST.get(f"nt-{uid}", ex["notes"])
        for i, row in enumerate(ex["rows"]):
            if f"w-{uid}-{i}" in ST:
                row["weight"] = editor.parse_weight(ST[f"w-{uid}-{i}"])[0]
            if f"r-{uid}-{i}" in ST:
                row["reps"] = editor.parse_reps(ST[f"r-{uid}-{i}"])[0]
        act = ex["activity"]
        act["done"] = ST.get(f"ad-{uid}", act["done"])
        act["minutes"] = ST.get(f"am-{uid}", act["minutes"])
        act["hr"] = ST.get(f"ah-{uid}", act["hr"])


def _closed(message: str, kind: str = "success") -> None:
    flash(message, kind)
    close_editor()
    run_pending()  # a workout that was waiting for this one to close (see utils/ui.request_workout)


def cb_finish() -> None:
    if EDITOR_KEY not in ST:  # a repeated tap after the workout already closed
        return
    model = ST[EDITOR_KEY]
    sync_from_widgets(model)
    editing = model["status"] == "completed"
    try:
        with connect() as conn:
            sid = editor.finish(conn, model)
    except (ValueError, sqlite3.Error) as exc:  # nothing was written; the workout stays open as it was
        flash(f"Could not save the workout: {exc}", "error")
        return
    if sid is None:
        _closed("Nothing was logged, so the workout was discarded.", "info")
    else:
        n = editor.logged_count(model)
        verb = "Saved changes to" if editing else "Finished"
        _closed(f"{verb} {model['routine_name']} ({model['date']}) · {n} logged.")


def cb_pause() -> None:
    if EDITOR_KEY not in ST:
        return
    model = ST[EDITOR_KEY]
    sync_from_widgets(model)
    try:
        with connect() as conn:
            editor.pause(conn, model)
    except (ValueError, sqlite3.Error) as exc:
        flash(f"Could not pause the workout: {exc}", "error")
        return
    _closed(f"Paused {model['routine_name']}. Resume it here whenever you're ready.")


def discard_workout(model: dict) -> None:
    with connect() as conn:
        editor.discard(conn, model)
    _closed("Workout discarded.", "info")


def cb_discard() -> None:
    """Discard straight away when nothing has been logged; otherwise ask first (see editor_screen)."""
    if EDITOR_KEY not in ST:
        return
    model = ST[EDITOR_KEY]
    sync_from_widgets(model)
    if editor.logged_count(model):
        ST["wk_confirm_discard"] = True
    else:
        discard_workout(model)


def cb_keep_current() -> None:
    ST.pop("wk_pending", None)


def cb_cancel_edit() -> None:
    """Leave a completed workout unchanged (nothing was written while editing it)."""
    _closed("No changes saved.", "info")


def cb_discard_paused(session_id: int) -> None:
    with connect() as conn:
        db.delete_session(conn, session_id)
    flash("Paused workout discarded.", "info")


@st.dialog("Discard this workout?")
def confirm_discard(label: str, logged: int, session_id=None) -> None:
    """``session_id`` set: a paused workout from the start screen; otherwise the active workout."""
    st.write(f"**{label}** and the {logged} set{'s' if logged != 1 else ''} you entered will be permanently "
             "deleted.")
    with st.container(horizontal=True, wrap=False, gap="small"):
        keep = st.button("Continue workout", width="stretch", key="dlg-keep")
        drop = st.button("Discard workout", type="primary", width="stretch", key="dlg-discard")
    if drop:
        if session_id is not None:
            cb_discard_paused(session_id)
        elif EDITOR_KEY in ST:
            discard_workout(ST[EDITOR_KEY])
        st.rerun()
    if keep:
        st.rerun()


# ---------------------------------------------------------------------------
# Start screen
# ---------------------------------------------------------------------------

def start_screen() -> None:
    st.title("Workout")
    show_flash()
    today = db.today_local()
    with connect() as conn:
        paused = db.list_paused(conn)
        routines = db.list_routines(conn)
        nxt = db.next_routine(conn)

    if paused:
        st.subheader("Paused workouts")
        for d in paused:
            done = f"{d['exercises_logged']} exercise{'s' if d['exercises_logged'] != 1 else ''} · " \
                   f"{d['sets_logged']} set{'s' if d['sets_logged'] != 1 else ''} done"
            with st.container(border=True, gap="xsmall", key=f"paused-{d['id']}"):
                st.markdown(f"**{d['routine_name']}** · {d['workout_date']}  \n<small>{done}</small>",
                            unsafe_allow_html=True)
                with st.container(horizontal=True, wrap=False, gap="small"):
                    st.button("Resume", key=f"resume-{d['id']}", on_click=cb_resume, args=(d["id"],),
                              icon=":material/play_arrow:", type="primary", width="stretch")
                    if d["sets_logged"]:
                        if st.button("Discard", key=f"drop-{d['id']}", icon=":material/delete:", width="stretch"):
                            confirm_discard(f"{d['routine_name']} ({d['workout_date']})", d["sets_logged"], d["id"])
                    else:
                        st.button("Discard", key=f"drop-{d['id']}", icon=":material/delete:", width="stretch",
                                  on_click=cb_discard_paused, args=(d["id"],))
        st.divider()

    st.subheader("Start a workout")
    if not routines:
        st.caption("No routines yet: log a custom workout, or copy the default split on the Routines page.")
    options = [r["id"] for r in routines] + [CUSTOM]
    names = {r["id"]: r["name"] for r in routines}
    pending = ST.pop("start_routine_pending", None)  # "Start" from the Routines page
    if pending in options:
        ST["start_routine"] = pending
    if "start_routine" not in ST or ST["start_routine"] not in options:
        ST["start_routine"] = nxt["id"] if nxt else (options[0] if options else CUSTOM)
    choice = st.selectbox("Routine", options, key="start_routine",
                          format_func=lambda o: "Custom workout (build it as you go)" if o == CUSTOM else names[o])
    ready = True
    if choice != CUSTOM:
        with connect() as conn:
            items = db.get_routine_exercises(conn, choice)
            limit = db.routine_limit(conn, choice)
        lifts = [i for i in items if i["tracking_type"] != "duration"]
        if len(lifts) > limit:
            labels = {i["id"]: f"{i['name']} · {prescription(i)}" for i in lifts}
            picked = st.multiselect(
                f"Choose up to {limit} exercises for today", list(labels), key=f"start_items-{choice}",
                format_func=labels.get, max_selections=limit, placeholder="Tap to choose…")
            st.caption(f"This routine has {len(lifts)} exercises but a limit of {limit}. Edit it on the Routines "
                       "page to change either.")
            ready = bool(picked)
    st.date_input("Date", value=today, max_value=today, key="start_date", format="YYYY-MM-DD")
    st.button("Start workout", type="primary", on_click=cb_start, width="stretch", disabled=not ready)


# ---------------------------------------------------------------------------
# Editor
# ---------------------------------------------------------------------------

def render_sets(ex: dict) -> None:
    """One no-wrap row per set: small set number, weight, reps (labels on the first row only).
    Plain text fields: no steppers, typed directly; the phone shows a number keypad (utils/ui.py)."""
    uid = ex["uid"]
    errors = []
    for i, row in enumerate(ex["rows"]):
        show = "visible" if i == 0 else "collapsed"
        with st.container(horizontal=True, wrap=False, gap="small", vertical_alignment="bottom",
                          key=f"set-{uid}-{i}"):
            st.markdown(f"<small>{i + 1}</small>", width=14, unsafe_allow_html=True)
            weight_text = st.text_input("Weight (lb)", key=bind(f"w-{uid}-{i}", editor.fmt_input(row["weight"])),
                                        label_visibility=show, placeholder="lb")
            reps_text = st.text_input("Reps", key=bind(f"r-{uid}-{i}", editor.fmt_input(row["reps"])),
                                      label_visibility=show, placeholder="reps")
        row["weight"], w_err = editor.parse_weight(weight_text)
        row["reps"], r_err = editor.parse_reps(reps_text)
        errors += [f"Set {i + 1}: {e}" for e in (w_err, r_err) if e]
    if errors:
        st.caption(":red[" + "; ".join(errors) + "]")
    st.button("Add set", key=f"add-set-{uid}", icon=":material/add:", type="tertiary",
              on_click=cb_add_set, args=(uid,))


def render_activity(ex: dict) -> None:
    uid = ex["uid"]
    act = ex["activity"]
    with st.container(horizontal=True, wrap=False, gap="small", vertical_alignment="bottom", key=f"act-{uid}"):
        act["done"] = st.checkbox("Done", key=bind(f"ad-{uid}", act["done"]), width="content")
        act["minutes"] = st.number_input(
            "Minutes", min_value=0.0, max_value=600.0, step=1.0, format="%g", value=None,
            key=bind(f"am-{uid}", None if act["minutes"] is None else float(act["minutes"])))
        act["hr"] = st.number_input(
            "Avg HR", min_value=30, max_value=250, step=1, value=None, placeholder="optional",
            key=bind(f"ah-{uid}", act["hr"]))


def render_exercise(conn, idx: int, ex: dict, total: int, model: dict, last: dict, leaders: dict) -> None:
    """``last``: weights from each exercise's previous session (``last_session_weights``), a history
    reference shown under the name; ``leaders``: a sharing friend's best set when it beats yours
    (``social.friend_leaders``), at most one line. Progression recommendations are a separate line below
    and never use friends' records."""
    uid = ex["uid"]
    with st.container(border=True, gap="xsmall", key=f"card-{uid}"):
        with st.container(horizontal=True, wrap=False, vertical_alignment="center", key=f"head-{uid}"):
            history = "" if ex["tracking_type"] == "duration" else \
                f"<small>:gray[{last_session_text(last.get(ex['exercise_id']), ex['tracking_type'])}]</small>  \n"
            leader = leaders.get(ex["exercise_id"])
            if leader and ex["tracking_type"] != "duration":
                history += f"<small>:blue[{friend_text(leader, ex['tracking_type'])}]</small>  \n"
            st.markdown(f"**{ex['name']}**  \n{history}<small>{prescription(ex)}</small>", unsafe_allow_html=True)
            menu = st.popover("", icon=":material/more_vert:", help="Sets, skip, notes, substitute, reorder")

        with menu:
            if ex["tracking_type"] != "duration":
                n = st.number_input("Sets", min_value=1, max_value=20, step=1, key=bind(f"n-{uid}", len(ex["rows"])))
                resize_rows(ex, int(n))
            ex["skipped"] = st.toggle("Skip this exercise", key=bind(f"sk-{uid}", ex["skipped"]))
            ex["notes"] = st.text_input("Exercise notes", key=bind(f"nt-{uid}", ex["notes"]))
            alts = db.alternative_exercises(conn, ex["exercise_id"])
            st.selectbox("Substitute with", [a["id"] for a in alts], index=None, key=f"sub-{uid}",
                         format_func=lambda i, m={a["id"]: a["name"] for a in alts}: m[i],
                         placeholder="Same primary muscle…", on_change=cb_substitute, args=(uid,))
            with st.container(horizontal=True, wrap=False, gap="small"):
                st.button("Up", key=f"up-{uid}", on_click=cb_move, args=(uid, -1), disabled=idx == 0,
                          icon=":material/arrow_upward:", width="stretch")
                st.button("Down", key=f"dn-{uid}", on_click=cb_move, args=(uid, 1), disabled=idx == total - 1,
                          icon=":material/arrow_downward:", width="stretch")
                st.button("Remove", key=f"rm-{uid}", on_click=cb_remove, args=(uid,),
                          icon=":material/delete:", width="stretch")

        if ex["skipped"]:
            st.caption("Skipped.")
        elif ex["tracking_type"] == "duration":
            render_activity(ex)
        else:
            # Progression runs in the background; it only speaks up when an increase is due.
            rec = recommend(conn, ex["exercise_id"], model["date"], model["session_id"])
            if rec.status == "increase":
                st.caption(f"Recommended: {fmt_lb(rec.recommended_load)} (+{fmt_num(rec.increment)} lb)")
            render_sets(ex)
        if ex["notes"]:
            st.caption(f"Note: {ex['notes']}")


def resize_rows(ex: dict, n: int) -> None:
    rows = ex["rows"]
    while len(rows) > n:
        rows.pop()
    while len(rows) < n:
        editor.add_row(ex)
        i = len(rows) - 1
        # Overwrite any stale widget state left from a previously removed row at this index.
        ST[f"w-{ex['uid']}-{i}"] = editor.fmt_input(rows[-1]["weight"])
        ST[f"r-{ex['uid']}-{i}"] = ""


@st.dialog("Delete this workout?")
def confirm_delete(session_id: int, label: str) -> None:
    st.write(f"**{label}** and all its logged sets will be permanently deleted.")
    with st.container(horizontal=True, wrap=False, gap="small"):
        confirm = st.button("Delete", type="primary", width="stretch")
        cancel = st.button("Cancel", width="stretch")
    if confirm:
        with connect() as conn:
            db.delete_session(conn, session_id)
        _closed("Workout deleted.")
        st.rerun()
    if cancel:
        st.rerun()


def controls(model: dict) -> None:
    """Pause & save and Discard at the top of the workout; Finish is pinned to the bottom of the screen."""
    pending = ST.get("wk_pending")
    if pending:  # another workout was requested while this one is active
        with st.container(border=True, key="pending-box"):
            st.markdown(f"**{model['routine_name']}** is still in progress. Finish, pause or discard it to "
                        f"{pending['label']}.")
            st.button("Continue current workout", key="keep-current", on_click=cb_keep_current, width="stretch")
    with st.container(horizontal=True, wrap=False, gap="small", key="wk-controls"):
        st.button("Pause & save", key="pause", on_click=cb_pause, icon=":material/pause:", width="stretch")
        st.button("Discard", key="discard", on_click=cb_discard, icon=":material/delete:", width="stretch")
    saved = "Paused copy saved; newer entries aren't." if model["session_id"] else "Not saved yet."
    st.caption(f"{saved} Use Pause & save before closing the app to keep your entries.")


def editor_screen() -> None:
    model = ST[EDITOR_KEY]
    sync_from_widgets(model)  # so the controls at the top act on this run's entries
    editing_completed = model["status"] == "completed"
    st.title(model["routine_name"])
    show_flash()
    if editing_completed:
        st.info("Editing a completed workout. Changes are saved only when you press **Save changes**.")
    else:
        controls(model)
        if ST.pop("wk_confirm_discard", False):
            confirm_discard(f"{model['routine_name']} ({model['date']})", editor.logged_count(model))

    today = db.today_local()
    picked = st.date_input("Date", max_value=today, key=bind("wk_date", db.to_date(model["date"])),
                           format="YYYY-MM-DD")
    model["date"] = picked.isoformat()

    with connect() as conn:
        exercises = model["exercises"]
        if not exercises:
            st.caption("No exercises yet. Add one below.")
        # One read for the whole workout; recomputed each run, so added or substituted exercises update.
        ids = [e["exercise_id"] for e in exercises]
        last = last_session_weights(conn, ids, model["date"], model["session_id"])
        leaders = social.friend_leaders(conn, ids)
        for idx, ex in enumerate(list(exercises)):
            render_exercise(conn, idx, ex, len(exercises), model, last, leaders)
        available = db.list_exercises(conn, available=True)

    lifts, limit = editor.resistance_count(model), editor.limit(model)
    if editing_completed or lifts < limit:
        names = {e["id"]: e["name"] for e in available}
        with st.container(horizontal=True, wrap=False, vertical_alignment="bottom", gap="small"):
            st.selectbox("Add exercise", list(names), index=None, key="add_ex", format_func=names.get,
                         placeholder="Search exercises…")
            st.button("Add", on_click=cb_add, width="content", icon=":material/add:")
    else:
        st.caption(f"{limit} exercises is the maximum. Use ⋮ to substitute or remove one.")
    if lifts > limit and not editing_completed:
        st.warning(f"This workout has {lifts} exercises. Remove or skip some to keep at most "
                   f"{limit} before finishing.")

    with st.expander("Notes and routine", icon=":material/edit_note:"):
        model["notes"] = st.text_area("Workout notes", key=bind("wk_notes", model["notes"]), height=68)
        if not editing_completed:
            st.caption("Changes here only affect this workout. To keep them, save them to a routine:")
            if model["routine_id"]:
                st.button(f"Update routine “{model['routine_name']}”", key="save-to-routine",
                          on_click=cb_save_routine, args=(model["routine_id"],), width="stretch")
            with st.container(horizontal=True, wrap=False, vertical_alignment="bottom", gap="small"):
                st.text_input("New routine name", key="save_routine_name", placeholder="Name")
                st.button("Save as new", key="save-as-routine", on_click=cb_save_routine, args=(None,))

    logged = editor.logged_count(model)

    if editing_completed:
        with st.container(key="finish-bar" if logged else "finish-idle"):
            st.button("Save changes", type="primary", on_click=cb_finish, width="stretch", disabled=logged == 0)
        with st.container(horizontal=True, wrap=False, gap="small"):
            st.button("Cancel", on_click=cb_cancel_edit, width="stretch")
            if st.button("Delete", width="stretch"):
                confirm_delete(model["session_id"], f"{model['routine_name']} ({model['date']})")
        if logged == 0:
            st.caption("A completed workout needs at least one logged set or activity; delete it instead.")
        return

    # Pinned to the bottom of the screen (see utils/ui.py CSS). Finishing with nothing logged discards.
    with st.container(key="finish-bar"):
        st.button(f"Finish workout · {logged} logged" if logged else "Finish workout", type="primary",
                  on_click=cb_finish, width="stretch", key="finish", icon=":material/check:")


def check_session_still_exists() -> None:
    """A record deleted elsewhere (History, Settings) must not linger: a completed workout being edited
    closes; a paused workout stays open in memory and is saved as new if paused or finished again."""
    model = ST[EDITOR_KEY]
    if model["session_id"] is None:
        return
    with connect() as conn:
        exists = conn.execute("SELECT 1 FROM workout_sessions WHERE id = ? AND user_id = ?",
                              (model["session_id"], db.uid(conn))).fetchone()
    if not exists:
        if model["status"] == "completed":
            close_editor()
        else:
            model["session_id"] = None


if EDITOR_KEY in ST:
    check_session_still_exists()
if EDITOR_KEY in ST:
    editor_screen()
else:
    start_screen()
