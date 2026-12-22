"""Settings: your data summary, plates, empty-record cleanup; for administrators, backup and restore of the
whole database (it holds every account, so nobody else can download or replace it)."""
from datetime import datetime

import streamlit as st

from utils import database as db
from utils import plates
from utils.ui import EDITOR_KEY, close_editor, connect, flash, setup_page, show_flash

user = setup_page()
st.title("Settings")
show_flash()

path = db.get_db_path()
with connect() as conn:
    counts = db.user_counts(conn)

st.subheader("Your data")
st.markdown("Time zone: America/Puerto_Rico · Units: pounds")
c1, c2 = st.columns(2)
c1.metric("Workouts", counts["workouts"])
c2.metric("Logged sets", counts["sets"])

st.subheader("Empty workouts")
with connect() as conn:
    empty = db.empty_sessions(conn)
if not empty:
    st.caption("No empty workout records. Workouts with a logged set, cardio or mobility activity are never "
               "listed here.")
else:
    st.caption("Earlier versions saved a workout as soon as it was started, so some records have nothing logged. "
               "They are already left out of history, statistics and progression. Deleting them is optional; "
               "a backup is saved first. Workouts with any logged set, cardio or mobility activity, and workouts "
               "you paused, are never listed here.")
    labels = {e["id"]: f"{e['routine_name']} · {e['workout_date']} · "
                       f"{'completed, nothing logged' if e['status'] == 'completed' else 'unfinished, nothing logged'}"
              for e in empty}
    chosen = st.multiselect("Records to delete", list(labels), default=list(labels), format_func=labels.get,
                            key="empty_pick")
    if st.button(f"Delete {len(chosen)} empty record{'s' if len(chosen) != 1 else ''}", key="empty_delete",
                 disabled=not chosen, icon=":material/delete:"):
        pre = db.backup_to_file(path.parent / "backups" /
                                f"pre-cleanup-{datetime.now(db.TZ).strftime('%Y%m%d-%H%M%S')}.db", path)
        with connect() as conn:
            n = db.delete_empty_sessions(conn, chosen)
        active = st.session_state.get(EDITOR_KEY)
        if active and active["session_id"] in chosen:
            active["session_id"] = None  # still open in memory; saved as new if paused or finished
        st.session_state.pop("empty_pick", None)
        flash(f"Deleted {n} empty record{'s' if n != 1 else ''}. Backup saved to {pre}.")
        st.rerun()

st.subheader("Plates")
with connect() as conn:
    current_plates = db.get_plate_denominations(conn)
with st.form("plates-form", border=False):
    text = st.text_input("Plate weights available at your gym (lb, comma-separated)",
                         value=", ".join(f"{p:g}" for p in current_plates))
    if st.form_submit_button("Save plates"):
        try:
            values = plates.parse_denominations(text)
            with connect() as conn:
                db.set_plate_denominations(conn, values)
            flash("Plate weights saved.")
            st.rerun()
        except ValueError as exc:
            st.error(str(exc))
st.caption("Used for your plate-loaded exercises.")

if not user["is_admin"]:
    st.stop()

st.subheader("Database (administrators)")
st.markdown(f"Database: `{path}`")
st.caption(f"Set `{db.DB_PATH_ENV}` to store the database elsewhere. Backups contain every account's data and "
           "password hashes: keep them private.")

st.subheader("Backup")
st.caption("Downloads a consistent snapshot made with SQLite's backup API. On Streamlit Community Cloud the "
           "filesystem can be wiped at any time (restarts, sleeps, redeploys), so download a backup after each "
           "workout there.")
stamp = datetime.now(db.TZ).strftime("%Y%m%d-%H%M")
st.download_button("Download backup (.db)", data=lambda: db.backup_to_bytes(path),
                   file_name=f"workouts-backup-{stamp}.db", mime="application/x-sqlite3",
                   icon=":material/download:", width="stretch", on_click="ignore")

st.subheader("Restore")
st.caption("Replaces **all** current data with the uploaded backup. The file is checked for integrity and schema "
           "first, and the current database is saved to a pre-restore backup before anything is replaced.")
upload = st.file_uploader("Backup file", type=["db", "sqlite", "sqlite3"], key="restore_file")
if upload is not None:
    confirm = st.text_input("Type RESTORE to confirm", key="restore_confirm")
    if st.button("Restore backup", type="primary", disabled=confirm.strip() != "RESTORE"):
        try:
            pre = db.restore_from_bytes(upload.getvalue(), path)
        except ValueError as exc:
            st.error(f"Restore refused, current data unchanged: {exc}")
        else:
            close_editor()
            for k in ("restore_confirm", "restore_file"):
                st.session_state.pop(k, None)
            flash(f"Backup restored. Previous data saved to {pre}.")
            st.rerun()

st.subheader("Security")
st.info("Accounts are password-protected and every page checks the session. Serve the app only over HTTPS so "
        "passwords and session cookies are encrypted in transit. See README → Deployment.", icon=":material/lock:")
