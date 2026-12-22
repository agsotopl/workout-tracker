"""Leaderboards: your best set for an exercise next to your friends' who share theirs."""
import pandas as pd
import streamlit as st

from utils import database as db
from utils import social
from utils.ui import connect, setup_page

setup_page()
st.title("Leaderboards")

PERIODS = {"All time": None, "Last 30 days": 30, "Last 90 days": 90}

with connect() as conn:
    exercises = [e for e in db.list_exercises(conn) if e["tracking_type"] != "duration"]
    friends = social.sharing_friend_ids(conn)
names = {e["id"]: e["name"] for e in exercises}
equipment = {e["id"]: e["equipment"] for e in exercises}
tracking = {e["id"]: e["tracking_type"] for e in exercises}

c1, c2 = st.columns([3, 2])
exercise = c1.selectbox("Exercise", list(names), index=None, format_func=names.get, key="lb_exercise",
                        placeholder="Choose an exercise…")
period = c2.segmented_control("Period", list(PERIODS), default="All time", key="lb_period", required=True)
if not friends:
    st.caption("None of your friends share their best sets yet, so only yours appear. Add friends on the "
               "Friends page; each of them chooses whether to share.")

if exercise:
    with connect() as conn:
        rows = social.leaderboard(conn, exercise, PERIODS[period])
    if not rows:
        st.info("No completed sets for this exercise in this period.")
    else:
        table = pd.DataFrame([{
            "#": str(r["rank"]) if r["rank"] else "–",
            "Name": "You" if r["me"] else r["display_name"],
            "lb": "BW" if tracking[exercise] == "bodyweight_reps" and not r["weight"] else f"{r['weight']:g}",
            "Reps": str(r["reps"]),
            "Date": (lambda d: f"{d:%b} {d.day}, {d:%y}")(pd.Timestamp(r["date"])),
        } for r in rows])
        mine = [i for i, r in enumerate(rows) if r["me"]]
        styled = (table.style.hide(axis="index")
                  .apply(lambda row: ["font-weight: 700; background-color: rgba(42, 120, 214, 0.14)"
                                      if row.name in mine else "" for _ in row], axis=1))
        st.table(styled)  # static and compact: fits a phone without sideways scrolling
        notes = ["Each person's single best set: heaviest weight, then most reps at that weight. "
                 "BW: bodyweight."]
        if any(r["rank"] is None for r in rows):
            notes.append("“–”: logs this exercise differently from you (plates vs. stack, or per dumbbell vs. "
                         "both), so it isn't ranked against yours.")
        if equipment[exercise] in ("machine", "cable"):
            notes.append("Machine and cable weights are as shown on each person's machine and may not be "
                         "equivalent between gyms.")
        st.caption(" ".join(notes))
