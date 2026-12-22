"""Browser tests: the real app in headless Chrome at phone widths, on throwaway databases.

Run with `pytest tests/test_browser.py` (needs `pip install -r requirements-dev.txt` and Google Chrome;
skipped otherwise). Screenshots go to tests/artifacts/screenshots (override with SCREENSHOT_DIR).
"""
from __future__ import annotations

import http.server
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import pytest

playwright_api = pytest.importorskip("playwright.sync_api")

from utils import auth, social  # noqa: E402
from utils import database as db  # noqa: E402
from utils.progression import recommend  # noqa: E402

from browser_support import (LAYOUT_PROBE, MOBILE_WIDTHS, PASSWORD, USERNAME, center, new_page,  # noqa: E402
                             routine_id, scroll_main, seed_history, set_number, sign_in, start_workout,
                             streamlit_server, wait_idle)

pytestmark = pytest.mark.browser
ME = 1  # the browser test account (browser_support.USERNAME), the first account in each test database
SHOTS = Path(os.environ.get("SCREENSHOT_DIR", Path(__file__).parent / "artifacts" / "screenshots"))
# Sub-controls that sit inside a larger tappable field (calendar icon, dropdown arrow).
EMBEDDED_CONTROLS = ("Choose date", "Open")


@pytest.fixture(scope="module")
def browser():
    with playwright_api.sync_playwright() as p:
        try:
            b = p.chromium.launch(channel="chrome")
        except Exception as exc:  # Chrome not installed
            pytest.skip(f"Chrome not available: {exc}")
        yield b
        b.close()


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    """App with some completed history, shared by the read-mostly layout tests."""
    path = tmp_path_factory.mktemp("browser") / "layout.db"
    seed_history(path)
    with streamlit_server(path) as url:
        yield url, path


def shot(page, name: str) -> None:
    SHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SHOTS / f"{name}.png"))


def widget_keys(page, prefix: str) -> list[str]:
    return page.evaluate(
        "p => [...document.querySelectorAll(`[class*='st-key-${p}']`)]"
        ".map(e => [...e.classList].find(c => c.startsWith('st-key-' + p)).slice(7))", prefix)


def navigate(page, title: str) -> None:
    """Use the app's own navigation (keeps the Streamlit session), opening the menu if collapsed."""
    link = page.locator(f"a[data-testid='stSidebarNavLink'], a[data-testid='stTopNavLink']").filter(
        has_text=title)
    box = link.first.bounding_box()
    if not box or box["x"] < 0 or box["x"] + box["width"] > page.viewport_size["width"]:  # collapsed menu
        page.get_by_test_id("stExpandSidebarButton").click()
        page.wait_for_timeout(500)
    link.first.click()
    wait_idle(page)


def uid_of(page, exercise_name: str) -> str:
    """Editor uid of an exercise card, found by its visible name."""
    head = page.locator("[class*='st-key-head-']").filter(has_text=exercise_name).first
    return head.evaluate("e => [...e.classList].find(c => c.startsWith('st-key-head-')).slice(12)")


def no_app_errors(page) -> None:
    assert page.get_by_test_id("stException").count() == 0


# ---------------------------------------------------------------------------
# Mobile layout
# ---------------------------------------------------------------------------




@pytest.mark.parametrize("width", MOBILE_WIDTHS)
def test_workout_layout_on_phone(browser, app, width):
    url, _ = app
    page = new_page(browser, url, width, "workout")
    try:
        if width == 320:
            shot(page, f"start-{width}")
        start_workout(page, "Chest & Back (Machines)")
        scroll_main(page, 0)
        shot(page, f"workout-top-{width}")
        weights = widget_keys(page, "w-")
        set_number(page, weights[0], 97.5)
        set_number(page, weights[0].replace("w-", "r-", 1), 8)
        set_number(page, weights[1], 102.5)

        r = page.evaluate(LAYOUT_PROBE)
        assert r["scrollWidth"] <= r["vw"], "horizontal scrolling"
        assert len(r["rows"]) == 4 + 4 + 3  # every prescribed set has a row
        for row in r["rows"]:
            assert row["sameLine"], f"weight and reps wrapped: {row}"
            assert row["inViewport"], f"set inputs off screen: {row}"
            assert not row["overflow"], f"value clipped: {row}"
            assert row["steppers"] == 0, "steppers or clear buttons on a set row"
            assert row["inputModes"] == ["decimal", "numeric"]
            assert min(row["fontSizes"]) >= 16  # avoids iOS focus zoom
            assert min(row["widths"]) >= 100
        small = [b for b in r["buttons"] if b["h"] < 44 and b["text"] not in EMBEDDED_CONTROLS]
        assert not small, f"touch targets under 44px: {small}"
        assert page.locator(f".st-key-{weights[0]} input").input_value() == "97.5"
        # Nothing but name, menu, prescription, inputs and Add set on a card.
        card = page.locator("[class*='st-key-card-']").first
        text = card.inner_text()
        for clutter in ("RIR", "per side", "Previous", "Session-based", "Manual", "lb total", "Plates"):
            assert clutter not in text, clutter
        assert card.locator("[class*='st-key-plates-'], [class*='st-key-q-']").count() == 0
        assert card.get_by_role("button", name="Add set").count() == 1
        heights = page.evaluate("[...document.querySelectorAll('[class*=\"st-key-card-\"]')]"
                                ".map(c => c.getBoundingClientRect().height)")
        assert max(heights[2:]) < 380, heights  # a 3-set card stays compact

        # Pause & save and Discard sit side by side above the first exercise, labels in full.
        scroll_main(page, 0)
        controls = page.evaluate("""() => {
          const row = document.querySelector('.st-key-wk-controls');
          const card = document.querySelector('[class*="st-key-card-"]');
          return {rowBottom: row.getBoundingClientRect().bottom, cardTop: card.getBoundingClientRect().top,
                  vh: window.innerHeight, vw: document.documentElement.clientWidth,
                  buttons: [...row.querySelectorAll('button')].map(b => { const r = b.getBoundingClientRect();
                    const label = b.querySelector('[data-testid="stMarkdownContainer"]');
                    return {text: b.innerText.trim(), top: Math.round(r.top), h: r.height, left: r.left,
                            right: r.right, clipped: label ? label.scrollWidth > label.clientWidth + 1 : false}; })};
        }""")
        assert [b["text"].split("\n")[-1] for b in controls["buttons"]] == ["Pause & save", "Discard"], controls
        assert len({b["top"] for b in controls["buttons"]}) == 1, controls          # one line
        assert all(b["h"] >= 44 and not b["clipped"] for b in controls["buttons"]), controls
        assert controls["buttons"][-1]["right"] <= controls["vw"] and controls["rowBottom"] < controls["vh"]
        assert controls["rowBottom"] <= controls["cardTop"]                       # above the exercises
        # The Finish button stays reachable at the top, middle and bottom of the workout.
        for y in (0, 900, 100000):
            scroll_main(page, y)
            assert page.evaluate(LAYOUT_PROBE)["completeOnScreen"], f"Finish hidden at scroll {y}"
        page.locator(f".st-key-{weights[0]}").scroll_into_view_if_needed()
        scroll_main(page, max(0, page.evaluate(
            "document.querySelector('[data-testid=\"stMain\"]').scrollTop") - 160))
        shot(page, f"workout-sets-{width}")
        no_app_errors(page)
    finally:
        page.context.close()


@pytest.mark.parametrize("width", MOBILE_WIDTHS)
def test_routines_layout_on_phone(browser, app, width):
    url, path = app
    page = new_page(browser, url, width, "routines")
    try:
        overflow = "(() => { const m = document.querySelector('[data-testid=\"stMain\"]');" \
                   " return Math.max(m.scrollWidth - m.clientWidth, document.documentElement.scrollWidth - innerWidth); })()"
        assert page.evaluate(overflow) <= 0
        shot(page, f"routines-{width}")
        edit = page.locator(f".st-key-edit-{routine_id(path, 'Legs')} button")  # 7 exercises, limit 7
        center(edit)
        edit.click()
        wait_idle(page)
        page.locator(".st-key-rt-limit input").wait_for()
        limit = page.evaluate("""(() => { const row = document.querySelector('.st-key-rt-limit');
            const input = row.querySelector('input'); const r = row.getBoundingClientRect();
            return {value: input.value, mode: input.getAttribute('inputmode'), right: r.right,
                    text: row.innerText}; })()""")
        assert limit["value"] == "7" and limit["mode"] == "numeric" and limit["right"] <= width, limit
        assert "7 of 7 exercises" in limit["text"], limit
        if width == 375:
            scroll_main(page, 0)
            shot(page, "routine-limit-375")
        swap = page.locator("[class*='st-key-swap-'] button").first
        center(swap)
        swap.click()
        wait_idle(page)
        assert page.evaluate(overflow) <= 0
        rows = page.evaluate("""[...document.querySelectorAll('[class*="st-key-rtt-"]')].map(row => {
            const b = [...row.querySelectorAll('input')].map(i => i.getBoundingClientRect());
            return {same: Math.max(...b.map(x => x.top)) - Math.min(...b.map(x => x.top)) < 2,
                    right: Math.max(...b.map(x => x.right)), modes: [...row.querySelectorAll('input')]
                    .map(i => i.getAttribute('inputmode'))}; })""")
        assert rows and all(r["same"] and r["right"] <= width for r in rows), rows
        assert all(r["modes"] == ["numeric"] * 3 for r in rows), rows
        buttons = page.evaluate(LAYOUT_PROBE)["buttons"]
        small = [b for b in buttons if b["h"] < 44 and b["text"] not in EMBEDDED_CONTROLS]
        assert not small, f"touch targets under 44px: {small}"
        assert all(b["w"] >= 40 for b in buttons if b["text"] in ("", "Swap", "Remove")), buttons
        truncated = page.evaluate("""[...document.querySelectorAll('[data-testid="stMain"] button')]
            .filter(b => b.offsetWidth && [...b.querySelectorAll('[data-testid="stMarkdownContainer"], '
                     + '[data-testid="stMarkdownContainer"] *')].some(e => e.scrollWidth > e.clientWidth + 1))
            .map(b => b.innerText)""")
        assert not truncated, f"button labels cut off: {truncated}"
        picker = page.locator(".st-key-rt-picker")
        center(picker)
        shot(page, f"routine-editor-{width}")
        no_app_errors(page)
    finally:
        page.context.close()


def test_inputs_survive_reruns_edits_navigation_and_reload(browser, app):
    url, path = app
    page = new_page(browser, url, 375, "workout")
    try:
        before = snapshot(path)
        start_workout(page, "Shoulders")  # press 4 sets, EZ-bar upright row 3, face pull 4
        first = uid_of(page, "Seated Dumbbell Shoulder Press")
        second = uid_of(page, "EZ-Bar Upright Row")
        set_number(page, f"w-{first}-0", 27.5)
        set_number(page, f"r-{first}-0", 9)
        set_number(page, f"w-{second}-0", 17.5)
        set_number(page, f"r-{second}-0", 15)

        def values():
            return [page.locator(f".st-key-{k} input").input_value()
                    for k in (f"w-{first}-0", f"r-{first}-0", f"w-{second}-0", f"r-{second}-0")]

        expected = ["27.5", "9", "17.5", "15"]
        assert values() == expected

        # Change the set count and move the first exercise down via its menu.
        page.locator(f".st-key-head-{first} [data-testid='stPopoverButton']:visible").click()
        set_number(page, f"n-{first}", 5)
        page.locator(f".st-key-dn-{first} button").click()
        wait_idle(page)
        page.keyboard.press("Escape")
        assert values() == expected
        assert len(widget_keys(page, f"w-{first}-")) == 5
        # Add set (the compact control on the card) copies the last weight and keeps the rest.
        add_set = page.locator(f".st-key-add-set-{second} button")
        center(add_set)
        add_set.click()
        wait_idle(page)
        assert len(widget_keys(page, f"w-{second}-")) == 4
        assert page.locator(f".st-key-w-{second}-3 input").input_value() == "17.5"
        assert values() == expected

        # Add an exercise from the library.
        add = page.get_by_test_id("stSelectbox").filter(has_text="Add exercise")
        center(add)
        add.click()
        page.keyboard.type("Dumbbell Lateral Raise")
        page.keyboard.press("Enter")
        wait_idle(page)
        page.get_by_role("button", name="Add", exact=True).click()
        wait_idle(page)
        assert values() == expected

        # Navigate to another page and back within the same session: the editor is still open.
        navigate(page, "History")
        navigate(page, "Workout")
        assert values() == expected
        assert snapshot(path) == before  # all of that happened in memory only
        # Pause & save, then reload (a new Streamlit session, as after closing the browser) and resume.
        pause = page.get_by_role("button", name="Pause & save")
        center(pause)
        pause.click()
        wait_idle(page)
        with db.connect(path, user_id=ME) as conn:
            paused = db.list_paused(conn)
        assert [(p["routine_name"], p["sets_logged"]) for p in paused] == [("Shoulders", 2)]
        page.reload()
        wait_idle(page)
        assert "2 exercises · 2 sets done" in page.locator(f".st-key-paused-{paused[0]['id']}").inner_text()
        shot(page, "paused-list-375")
        page.locator(f".st-key-resume-{paused[0]['id']} button").click()
        wait_idle(page)
        names = [t.strip() for t in page.locator("[class*='st-key-head-'] strong").all_inner_texts()]
        assert names == ["EZ-Bar Upright Row", "Seated Dumbbell Shoulder Press", "Cable Face Pull",
                         "Dumbbell Lateral Raise"]
        press, lat = uid_of(page, "Seated Dumbbell Shoulder Press"), uid_of(page, "EZ-Bar Upright Row")
        assert page.locator(f".st-key-w-{press}-0 input").input_value() == "27.5"
        assert page.locator(f".st-key-r-{press}-0 input").input_value() == "9"
        assert len(widget_keys(page, f"w-{press}-")) == 5
        assert len(widget_keys(page, f"w-{lat}-")) == 4
        assert page.locator(f".st-key-w-{lat}-0 input").input_value() == "17.5"

        # Starting another routine from the Routines page doesn't replace the active workout.
        navigate(page, "Routines")
        start = page.locator(f".st-key-start-{routine_id(path, 'Cardio & Mobility')} button")
        center(start)
        start.click()
        wait_idle(page)
        box = page.locator(".st-key-pending-box")
        assert "is still in progress" in box.inner_text() and "start Cardio & Mobility" in box.inner_text()
        assert page.locator(f".st-key-w-{press}-0 input").input_value() == "27.5"
        scroll_main(page, 0)
        shot(page, "pending-375")
        page.get_by_role("button", name="Continue current workout").click()
        wait_idle(page)
        assert page.locator(".st-key-pending-box").count() == 0
        assert page.locator(f".st-key-r-{press}-0 input").input_value() == "9"
        no_app_errors(page)
    finally:
        page.context.close()


def test_selection_and_catalog_on_small_phone(browser, app):
    url, _ = app
    page = new_page(browser, url, 320, "exercise_library")
    try:
        main_overflow = "(() => { const m = document.querySelector('[data-testid=\"stMain\"]');" \
                        " return m.scrollWidth - m.clientWidth; })()"
        assert page.evaluate(main_overflow) <= 0
        search = page.locator(".st-key-lib_search input")
        search.fill("curl")
        search.press("Enter")
        wait_idle(page)
        assert "exercise(s)" in page.get_by_text("exercise(s)").first.inner_text()
        count = int(page.get_by_text("exercise(s)").first.inner_text().split()[0])
        assert 0 < count < 20
        shot(page, "catalog-320")
        page.goto(f"{url}/workout")
        wait_idle(page)
        assert page.evaluate(main_overflow) <= 0
        select = page.get_by_test_id("stSelectbox").filter(has_text="Routine")
        center(select)
        select.click()
        options = page.get_by_role("option").all_inner_texts()
        assert any("Custom workout" in o for o in options) and len(options) == 7
        page.keyboard.press("Escape")
        no_app_errors(page)
    finally:
        page.context.close()


# ---------------------------------------------------------------------------
# Delete confirmation dialogs (isolated database per test)
# ---------------------------------------------------------------------------

@pytest.fixture
def delete_app(tmp_path):
    """Three completed Incline DB Press sessions (45, 50, 55 lb) plus a Leg Press session."""
    path = tmp_path / "delete.db"
    db.init_db(path)
    today = db.today_local()
    ids = {}
    with db.connect(path) as conn:
        auth.init_admin(conn, USERNAME, "Tester", PASSWORD)
    with db.connect(path, user_id=ME) as conn:
        inc = conn.execute("SELECT id FROM exercises WHERE name = 'Incline Dumbbell Press'").fetchone()[0]
        lp = conn.execute("SELECT id FROM exercises WHERE name = 'Leg Press'").fetchone()[0]
        for label, ago, ex, weight in (("a", 20, inc, 45), ("b", 13, inc, 50), ("c", 6, inc, 55),
                                       ("legs", 5, lp, 180)):
            sid = db.create_session(conn, today - timedelta(days=ago))
            db.save_session(conn, sid, today - timedelta(days=ago), "", [
                {"exercise_id": ex, "target_sets": 2, "sets": [{"weight": weight, "reps": 10}] * 2}], complete=True)
            ids[label] = sid
    with streamlit_server(path) as url:
        yield url, path, ids, inc


def snapshot(path: Path) -> dict:
    with sqlite3.connect(path) as c:
        return {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("workout_sessions", "session_exercises", "set_logs", "exercises", "routines")}


def open_delete_dialog(page, date_iso: str):
    exp = page.get_by_test_id("stExpander").filter(has_text=date_iso)
    center(exp)
    if exp.locator("details").get_attribute("open") is None:  # stays open across reruns
        exp.locator("summary").click()
        wait_idle(page)
    btn = exp.get_by_role("button", name="Delete")
    center(btn)
    btn.click()
    dialog = page.get_by_role("dialog")
    dialog.wait_for()
    return dialog


def test_history_delete_dialog(browser, delete_app):
    url, path, ids, inc = delete_app
    today = db.today_local()
    target_date = (today - timedelta(days=13)).isoformat()
    before = snapshot(path)
    page = new_page(browser, url, 375, "history")
    try:
        # Cancel closes without changes.
        dialog = open_delete_dialog(page, target_date)
        assert target_date in dialog.inner_text() and "Custom workout" in dialog.inner_text()
        shot(page, "delete-dialog-375")
        dialog.get_by_role("button", name="Cancel").click()
        wait_idle(page)
        assert page.get_by_role("dialog").count() == 0
        assert snapshot(path) == before

        # Escape and the close (X) button dismiss without changes.
        open_delete_dialog(page, target_date)
        page.keyboard.press("Escape")
        page.get_by_role("dialog").wait_for(state="detached")
        dialog = open_delete_dialog(page, target_date)
        dialog.get_by_role("button", name="Close").click()
        page.get_by_role("dialog").wait_for(state="detached")
        wait_idle(page)
        assert snapshot(path) == before

        # Confirm with a rapid double tap: exactly one session (and only its rows) is removed.
        dialog = open_delete_dialog(page, target_date)
        dialog.get_by_role("button", name="Delete").dblclick()
        wait_idle(page)
        page.wait_for_timeout(500)
        wait_idle(page)
        after = snapshot(path)
        assert after["workout_sessions"] == before["workout_sessions"] - 1
        assert after["session_exercises"] == before["session_exercises"] - 1
        assert after["set_logs"] == before["set_logs"] - 2
        assert after["exercises"] == before["exercises"] and after["routines"] == before["routines"]
        no_app_errors(page)
        assert page.get_by_role("dialog").count() == 0
        assert page.get_by_text("Workout deleted").count() == 1
        assert page.get_by_test_id("stExpander").filter(has_text=target_date).count() == 0
        assert page.get_by_test_id("stExpander").count() == 1 + 3  # Filters + remaining sessions
        shot(page, "after-delete-375")

        with db.connect(path, user_id=ME) as conn:
            assert db.get_session(conn, ids["b"]) is None
            assert all(db.get_session(conn, ids[k]) for k in ("a", "c", "legs"))
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
            assert conn.execute("SELECT COUNT(*) FROM set_logs l LEFT JOIN session_exercises se "
                                "ON se.id = l.session_exercise_id WHERE se.id IS NULL").fetchone()[0] == 0
            # Progression recomputes from the remaining history: 45 (day -20) -> 55 (day -6).
            rec = recommend(conn, inc, today)
            assert (rec.current_load, rec.established_on) == (55, today - timedelta(days=6))

        # Analytics reflect the deletion.
        page.goto(f"{url}/progress")
        wait_idle(page)
        metrics = page.get_by_test_id("stMetric").all_inner_texts()
        assert any("Sessions" in m and "2" in m for m in metrics), metrics
        no_app_errors(page)
    finally:
        page.context.close()


def test_workout_discard_dialog(browser, delete_app):
    url, path, ids, _ = delete_app
    page = new_page(browser, url, 375, "workout")
    try:
        before = snapshot(path)
        start_workout(page, "Legs")
        weight = widget_keys(page, "w-")[0]
        set_number(page, weight, 185)
        set_number(page, weight.replace("w-", "r-", 1), 10)

        discard = page.get_by_role("button", name="Discard")
        center(discard)
        discard.click()
        dialog = page.get_by_role("dialog")
        dialog.wait_for()
        text = dialog.inner_text()
        assert "Legs (" in text and "1 set you entered will be permanently deleted" in text
        shot(page, "discard-dialog-375")
        dialog.get_by_role("button", name="Continue workout").click()
        wait_idle(page)
        assert page.get_by_role("dialog").count() == 0
        assert page.locator(f".st-key-{weight} input").input_value() == "185"  # nothing lost

        center(discard)
        discard.click()
        page.get_by_role("dialog").get_by_role("button", name="Discard workout").click()
        wait_idle(page)
        no_app_errors(page)
        assert page.get_by_role("button", name="Start workout").count() == 1  # back on the start screen
        assert snapshot(path) == before  # never saved, so the database never changed
    finally:
        page.context.close()


def test_routine_builder_flow(browser, delete_app):
    """Create a routine from scratch on a phone, replace and reorder, start it, then delete it:
    recorded workouts stay exactly as they were."""
    url, path, ids, _ = delete_app
    page = new_page(browser, url, 375, "routines")
    try:
        with sqlite3.connect(path) as c:
            history = [tuple(r) for r in c.execute("SELECT * FROM set_logs ORDER BY id")]
        page.get_by_role("button", name="Create routine").click()
        wait_idle(page)
        name = page.locator(".st-key-rt_name input")
        name.fill("Phone Push")
        name.press("Enter")
        wait_idle(page)

        def add(exercise: str, button: str = "Add exercise"):
            page.get_by_role("button", name=button).last.click()
            wait_idle(page)
            choice = page.locator(".st-key-rt_choice")
            center(choice)
            choice.click()
            page.keyboard.type(exercise)
            page.get_by_role("option", name=exercise, exact=True).click()
            wait_idle(page)

        add("Incline Machine Chest Press")
        add("Machine Lateral Raise")
        add("Cable Triceps Pushdown")
        # Replace the lateral raise in place with any exercise (different muscle and equipment).
        uids = widget_keys(page, "rs-")
        page.locator(f".st-key-swap-{uids[1][3:]} button").click()
        wait_idle(page)
        choice = page.locator(".st-key-rt_choice")
        center(choice)
        choice.click()
        page.keyboard.type("Leg Press")
        page.get_by_role("option", name="Leg Press", exact=True).click()
        wait_idle(page)
        uids = widget_keys(page, "rs-")
        set_number(page, uids[1], 4)
        page.locator(f".st-key-up-{uids[2][3:]} button").click()  # pushdown up one
        wait_idle(page)
        shot(page, "routine-builder-375")
        page.get_by_role("button", name="Save routine").click()
        wait_idle(page)
        no_app_errors(page)
        with db.connect(path, user_id=ME) as conn:
            rid = conn.execute("SELECT id FROM routines WHERE name = 'Phone Push' AND user_id = ?",
                               (ME,)).fetchone()[0]
            got = [(i["name"], i["target_sets"]) for i in db.get_routine_exercises(conn, rid)]
        assert got == [("Incline Machine Chest Press", 4), ("Cable Triceps Pushdown", 3), ("Leg Press", 4)]

        # Start it from the list: the workout opens with exactly those exercises.
        page.locator(f".st-key-start-{rid} button").click()
        wait_idle(page)
        names = [t.strip() for t in page.locator("[class*='st-key-head-'] strong").all_inner_texts()]
        assert names == ["Incline Machine Chest Press", "Cable Triceps Pushdown", "Leg Press"]
        assert len(widget_keys(page, "w-")) == 4 + 3 + 4
        page.get_by_role("button", name="Discard").click()  # nothing entered: no confirmation needed
        wait_idle(page)
        assert page.get_by_role("button", name="Start workout").count() == 1

        # Delete the routine through its dialog: Cancel first, then confirm.
        navigate(page, "Routines")
        page.locator(f".st-key-edit-{rid} button").click()
        wait_idle(page)
        page.get_by_role("button", name="Delete").click()
        dialog = page.get_by_role("dialog")
        dialog.wait_for()
        assert "Phone Push" in dialog.inner_text()
        dialog.get_by_role("button", name="Cancel").click()
        wait_idle(page)
        with db.connect(path, user_id=ME) as conn:
            assert db.get_routine(conn, rid) is not None
        page.get_by_role("button", name="Delete").click()
        page.get_by_role("dialog").get_by_role("button", name="Delete").click()
        wait_idle(page)
        no_app_errors(page)
        with db.connect(path, user_id=ME) as conn:
            assert db.get_routine(conn, rid) is None  # never used for a completed workout: removed
        with sqlite3.connect(path) as c:
            assert [tuple(r) for r in c.execute("SELECT * FROM set_logs ORDER BY id")] == history
        assert page.get_by_role("button", name="Create routine").count() == 1
    finally:
        page.context.close()


# ---------------------------------------------------------------------------
# Accounts: sign-in, staying signed in, switching accounts, friends and leaderboards
# ---------------------------------------------------------------------------

def test_sign_in_stays_signed_in_and_signs_out(browser, delete_app):
    url, path, ids, _ = delete_app
    page = new_page(browser, url, 375, "workout", username=None)
    try:
        assert page.get_by_role("button", name="Sign in").count() == 1
        assert page.get_by_test_id("stTopNavLink").count() == 0  # nothing else is reachable
        shot(page, "sign-in-375")
        r = page.evaluate(LAYOUT_PROBE)
        assert r["scrollWidth"] <= r["vw"]
        sign_in(page, USERNAME, "wrong password")
        assert page.get_by_text(auth.GENERIC_FAILURE).count() == 1
        sign_in(page)
        no_app_errors(page)
        assert page.get_by_role("heading", name="Workout", exact=True).count() == 1  # the page that was asked for
        cookie = next(c for c in page.context.cookies() if c["name"] == "tracker_session")
        assert cookie["sameSite"] == "Strict" and cookie["expires"] > 0
        with sqlite3.connect(path) as c:  # the browser has the token; the server only its digest
            assert c.execute("SELECT COUNT(*) FROM auth_sessions WHERE token_hash = ?",
                             (auth.digest(cookie["value"]),)).fetchone()[0] == 1
        page.reload()
        wait_idle(page)
        assert page.get_by_role("button", name="Sign in").count() == 0  # still signed in after a reload
        assert page.get_by_role("heading", name="Workout", exact=True).count() == 1

        page.goto(f"{url}/logout")
        wait_idle(page)
        page.get_by_role("button", name="Sign out").click()
        wait_idle(page)
        assert page.get_by_role("button", name="Sign in").count() == 1
        assert not [c for c in page.context.cookies() if c["name"] == "tracker_session" and c["value"]]
        with sqlite3.connect(path) as c:
            assert c.execute("SELECT COUNT(*) FROM auth_sessions").fetchone()[0] == 0
        page.reload()
        wait_idle(page)
        assert page.get_by_role("button", name="Sign in").count() == 1  # stays signed out
        no_app_errors(page)
    finally:
        page.context.close()


def test_two_accounts_friend_line_and_leaderboard(browser, delete_app):
    """Marcos logs a heavier incline press in the browser; after switching accounts, Tester sees him ahead
    on the workout card and on the Leaderboards page, with Tester's own row highlighted."""
    url, path, ids, incline = delete_app
    with db.connect(path, user_id=ME) as admin:  # accounts are created by the administrator
        marcos = auth.create_user(admin, "marcos", "Marcos", PASSWORD)
    with db.connect(path, user_id=marcos) as conn:
        social.send_request(conn, ME)
        db.set_preferences(conn, share_performance=1)
    with db.connect(path, user_id=ME) as conn:
        social.respond(conn, social.list_requests(conn)["incoming"][0]["id"], True)
    page = new_page(browser, url, 375, "workout", username="marcos")
    try:
        page.goto(f"{url}/users")  # a regular user: the page isn't even registered, so this falls back to Home
        wait_idle(page)
        assert page.get_by_role("heading", name="User Management").count() == 0
        assert page.get_by_test_id("stTable").count() == 0
        assert page.locator("a").filter(has_text="User Management").count() == 0
        page.goto(f"{url}/workout")
        wait_idle(page)
        start_workout(page, "Chest & Back (Dumbbells)")
        weight = widget_keys(page, "w-")[0]
        set_number(page, weight, 62.5)
        set_number(page, weight.replace("w-", "r-", 1), 8)
        finish = page.get_by_role("button", name="Finish workout")
        center(finish)
        finish.click()
        wait_idle(page)
        no_app_errors(page)
        page.goto(f"{url}/logout")
        wait_idle(page)
        page.get_by_role("button", name="Sign out").click()
        wait_idle(page)
        sign_in(page)  # Tester (the administrator), same browser
        page.goto(f"{url}/users")
        wait_idle(page)
        assert page.locator("a").filter(has_text="User Management").count() >= 1
        table = page.get_by_test_id("stTable")
        assert "marcos" in table.inner_text() and "tester (admin)" in table.inner_text()
        r = page.evaluate(LAYOUT_PROBE)
        assert r["scrollWidth"] <= r["vw"]
        shot(page, "user-management-375")
        page.goto(f"{url}/workout")
        wait_idle(page)
        assert page.get_by_text("62.5", exact=False).count() == 0  # nothing of Marcos' unsaved state
        start_workout(page, "Chest & Back (Dumbbells)")
        head = page.locator("[class*='st-key-head-']").filter(has_text="Incline Dumbbell Press").first.inner_text()
        assert "Last session: 55 lb" in head and "Marcos: 62.5 lb × 8 reps" in head and "4 sets × 6–10 reps" in head
        scroll_main(page, 0)
        shot(page, "friend-line-375")
        page.get_by_role("button", name="Discard").click()
        wait_idle(page)

        page.goto(f"{url}/leaderboards")
        wait_idle(page)
        select = page.get_by_test_id("stSelectbox").filter(has_text="Exercise")
        select.click()
        page.keyboard.type("Incline Dumbbell Press")
        page.get_by_role("option", name="Incline Dumbbell Press", exact=True).click()
        wait_idle(page)
        grid = page.get_by_test_id("stTable")
        grid.wait_for()
        assert grid.evaluate("t => t.scrollWidth <= t.clientWidth + 1")  # no sideways scrolling inside it
        row = grid.locator("tr").filter(has_text="You").first.inner_text()
        assert "55" in row and "10" in row
        r = page.evaluate(LAYOUT_PROBE)
        assert r["scrollWidth"] <= r["vw"]
        shot(page, "leaderboard-375")
        with db.connect(path, user_id=ME) as conn:
            board = social.leaderboard(conn, incline)
        assert [(b["display_name"], b["weight"], b["reps"], b["rank"]) for b in board] == [
            ("Marcos", 62.5, 8, 1), ("Tester", 55, 10, 2)]
        no_app_errors(page)
    finally:
        page.context.close()


# ---------------------------------------------------------------------------
# AI Workout Planner, against a local stand-in for the Messages API (no network, no credits)
# ---------------------------------------------------------------------------

@contextmanager
def fake_messages_api(plan: dict):
    """A local HTTP server answering POST /v1/messages with ``plan`` as structured output; records requests."""
    requests = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            body = json.dumps({"id": "msg_test", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5",
                               "content": [{"type": "text", "text": json.dumps(plan)}], "stop_reason": "end_turn",
                               "stop_sequence": None, "usage": {"input_tokens": 1000, "output_tokens": 300}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", requests
    finally:
        server.shutdown()


def test_ai_planner_on_phone(browser, tmp_path):
    path = tmp_path / "ai.db"
    seed_history(path)
    with db.connect(path, user_id=ME) as conn:
        ids = {n: conn.execute("SELECT id FROM exercises WHERE name = ?", (n,)).fetchone()[0]
               for n in ("Cable T-Bar Curl", "Cable T-Bar Triceps Pushdown", "EZ-Bar Curl", "Leg Press",
                         "Leg Extension")}
        sessions = conn.execute("SELECT COUNT(*) FROM workout_sessions").fetchone()[0]

    def workout(title, names):
        return {"title": title, "rationale": "Arms are fully recovered and next in your split.",
                "target_muscle_groups": ["Biceps", "Triceps"], "estimated_duration_minutes": 35,
                "suggested_intensity": "moderate", "warnings": [],
                "exercises": [{"exercise_id": ids[n], "order": i + 1, "sets": 3, "min_reps": 8, "max_reps": 12,
                               "duration_minutes": None, "cue": ""} for i, n in enumerate(names)]}

    plan = {"recommended": workout("Arms", ["Cable T-Bar Curl", "Cable T-Bar Triceps Pushdown", "EZ-Bar Curl"]),
            "preference_based": workout("Quick legs", ["Leg Press", "Leg Extension"])}
    with fake_messages_api(plan) as (api_url, requests), \
            streamlit_server(path, {"ANTHROPIC_API_KEY": "sk-ant-test-not-real", "ANTHROPIC_BASE_URL": api_url}) as url:
        page = new_page(browser, url, 375, "planner")
        try:
            r = page.evaluate(LAYOUT_PROBE)
            assert r["scrollWidth"] <= r["vw"]
            shot(page, "ai-planner-375")
            generate = page.get_by_role("button", name="Generate workouts")
            center(generate)
            generate.click()
            wait_idle(page)
            no_app_errors(page)
            assert len(requests) == 1 and requests[0]["model"] == "claude-sonnet-5-5"
            assert requests[0]["output_config"]["format"]["type"] == "json_schema"
            assert page.locator(".st-key-ai-recommended, .st-key-ai-preference_based").count() == 2
            assert "Cable T-Bar Curl · 3 × 8–12" in page.locator(".st-key-ai-recommended").inner_text()
            r = page.evaluate(LAYOUT_PROBE)
            assert r["scrollWidth"] <= r["vw"]
            page.locator(".st-key-ai-recommended").scroll_into_view_if_needed()
            shot(page, "ai-plans-375")
            start = page.locator(".st-key-ai-start-recommended button")
            center(start)
            start.click()
            wait_idle(page)
            no_app_errors(page)
            assert page.get_by_role("heading", name="Arms", exact=True).count() == 1  # the normal workout screen
            names = [t.strip() for t in page.locator("[class*='st-key-head-'] strong").all_inner_texts()]
            assert names == ["Cable T-Bar Curl", "Cable T-Bar Triceps Pushdown", "EZ-Bar Curl"]
            assert page.get_by_role("button", name="Pause & save").count() == 1
            assert page.get_by_text("Last session:").count() == 3  # the usual card lines are there
            with sqlite3.connect(path) as c:  # choosing a plan saved nothing; only the usage record exists
                assert c.execute("SELECT COUNT(*) FROM workout_sessions").fetchone()[0] == sessions
                assert c.execute("SELECT status, input_tokens FROM ai_usage").fetchall() == [("success", 1000)]
            scroll_main(page, 0)
            shot(page, "ai-workout-375")
        finally:
            page.context.close()
