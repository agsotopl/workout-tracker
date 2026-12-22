"""Friends: find people by username, send and answer requests, remove friends, and choose whether your
best sets are shared with them."""
import streamlit as st

from utils import database as db
from utils import social
from utils.ui import connect, flash, safe, setup_page, show_flash

setup_page()
st.title("Friends")
show_flash()


def act(func, *args, message: str = "") -> None:
    try:
        with connect() as conn:
            func(conn, *args)
    except (ValueError, PermissionError) as exc:
        flash(str(exc), "error")
    else:
        if message:
            flash(message)


def cb_share() -> None:
    on = st.session_state["fr_share"]
    with connect() as conn:
        db.set_preferences(conn, share_performance=int(on))
    flash("Your best sets are shared with your friends." if on else "Sharing is off.")


with connect() as conn:
    sharing = bool(db.get_preferences(conn)["share_performance"])
    friends = social.list_friends(conn)
    requests = social.list_requests(conn)

st.session_state["fr_share"] = sharing
st.toggle("Share my best sets with friends", key="fr_share", on_change=cb_share,
          help="Friends see your best set per exercise (weight × reps and date) on their workout cards and "
               "Leaderboards. Notes, workouts and settings are never shared. Off by default.")

if requests["incoming"]:
    st.subheader("Requests")
    for r in requests["incoming"]:
        with st.container(horizontal=True, wrap=False, vertical_alignment="center", key=f"in-{r['id']}"):
            st.markdown(f"**{safe(r['display_name'])}**  \n<small>@{safe(r['username'])}</small>",
                        unsafe_allow_html=True)
            st.button("Accept", key=f"accept-{r['id']}", type="primary",
                      on_click=act, args=(social.respond, r["id"], True),
                      kwargs={"message": f"You and {safe(r['display_name'])} are now friends."})
            st.button("Decline", key=f"decline-{r['id']}", on_click=act, args=(social.respond, r["id"], False))

st.subheader("Your friends")
if not friends:
    st.caption("No friends yet. Find someone by username below.")
for f in friends:
    shared = "shares best sets" if f["sharing"] else "not sharing"
    with st.container(horizontal=True, wrap=False, vertical_alignment="center", key=f"fr-{f['id']}"):
        st.markdown(f"**{safe(f['display_name'])}**  \n<small>@{safe(f['username'])} · {shared}</small>",
                    unsafe_allow_html=True)
        st.button("Remove", key=f"remove-{f['id']}", type="tertiary",
                  on_click=act, args=(social.remove_friend, f["id"]),
                  kwargs={"message": f"Removed {safe(f['display_name'])}."})

if requests["outgoing"]:
    st.caption("Waiting for an answer:")
    for r in requests["outgoing"]:
        with st.container(horizontal=True, wrap=False, vertical_alignment="center", key=f"out-{r['id']}"):
            st.markdown(f"<small>{safe(r['display_name'])} (@{safe(r['username'])})</small>", unsafe_allow_html=True)
            st.button("Cancel", key=f"cancel-{r['id']}", type="tertiary",
                      on_click=act, args=(social.cancel_request, r["id"]))

st.subheader("Add a friend")
query = st.text_input("Username", key="fr_search", placeholder="At least 3 characters", max_chars=32)
with connect() as conn:
    found = social.search_users(conn, query)
if query and len(query.strip()) >= 3 and not found:
    st.caption("No one with a username starting with that.")
for u in found:
    with st.container(horizontal=True, wrap=False, vertical_alignment="center", key=f"found-{u['id']}"):
        st.markdown(f"**{safe(u['display_name'])}**  \n<small>@{safe(u['username'])}</small>",
                    unsafe_allow_html=True)
        if u["friendship"] == "accepted":
            st.caption("Friends")
        elif u["friendship"] == "pending":
            st.caption("Request pending")
        else:
            st.button("Add", key=f"add-{u['id']}", icon=":material/person_add:",
                      on_click=act, args=(social.send_request, u["id"]),
                      kwargs={"message": f"Request sent to {safe(u['display_name'])}."})
