"""Helpers for browser tests: run the real app on an isolated temporary database."""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.request
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MOBILE_WIDTHS = (320, 375, 390, 430)
# Streamlit applies some phone behaviour (e.g. closing the menu after navigating) by user agent.
USERNAME, PASSWORD = "tester", "correct horse battery"  # the account browser tests sign in with
IPHONE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def streamlit_server(db_path: Path, extra_env: dict | None = None):
    """Start `streamlit run app.py` against ``db_path``; yields the base URL. No Anthropic key is passed on
    unless ``extra_env`` provides one (tests never reach the real API)."""
    port = free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")}
    env.update({"WORKOUT_DB_PATH": str(db_path), **(extra_env or {})})
    proc = subprocess.Popen(
        [sys.executable, "-m", "streamlit", "run", str(ROOT / "app.py"), "--server.headless", "true",
         "--server.port", str(port), "--server.fileWatcherType", "none", "--browser.gatherUsageStats", "false"],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(60):
            try:
                if urllib.request.urlopen(f"{url}/_stcore/health", timeout=1).read() == b"ok":
                    break
            except OSError:
                time.sleep(0.5)
        else:
            raise RuntimeError("Streamlit did not start")
        yield url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def seed_history(db_path: Path) -> None:
    """Completed history (first four exercises of two routines) so prefilled weights and
    recommendations render."""
    from utils import auth
    from utils import database as db
    from utils import editor

    db.init_db(db_path)
    today = db.today_local()
    with db.connect(db_path) as conn:
        user = auth.init_admin(conn, USERNAME, "Tester", PASSWORD)[0]
    with db.connect(db_path, user_id=user) as conn:
        for name, ago in (("Chest & Back (Machines)", 8), ("Legs", 6)):
            rid = conn.execute("SELECT id FROM routines WHERE name = ? AND user_id = ?", (name, user)).fetchone()[0]
            first4 = [i["id"] for i in db.get_routine_exercises(conn, rid)][:db.MAX_EXERCISES]
            sid = db.create_session(conn, today - timedelta(days=ago), rid, item_ids=first4)
            model = editor.build_model(conn, sid)
            for ex in model["exercises"]:
                if ex["tracking_type"] == "duration":
                    continue
                for row in ex["rows"]:
                    if row["weight"] is None:
                        row["weight"] = 97.5 if ex["equipment"] == "machine" else 45.0
                    row["reps"] = 10
            editor.finish(conn, model)


def routine_id(db_path: Path, name: str, username: str = USERNAME) -> int:
    from utils import database as db
    with db.connect(db_path) as conn:
        return conn.execute("SELECT r.id FROM routines r JOIN users u ON u.id = r.user_id "
                            "WHERE r.name = ? AND u.username = ?", (name, username)).fetchone()[0]


def sign_in(page, username: str = USERNAME, password: str = PASSWORD) -> None:
    """Use the real sign-in form."""
    page.get_by_label("Username").fill(username)
    page.get_by_label("Password", exact=True).fill(password)
    page.get_by_role("button", name="Sign in").click()
    wait_idle(page)


def new_page(browser, url: str, width: int, path: str = "", height: int = 800, username: str = USERNAME,
             password: str = PASSWORD):
    """A phone-sized page at ``path``, signed in (pass username=None to stay signed out)."""
    ctx = browser.new_context(viewport={"width": width, "height": height}, device_scale_factor=2,
                              is_mobile=True, has_touch=True, user_agent=IPHONE_UA)
    page = ctx.new_page()
    page.goto(f"{url}/{path}")
    wait_idle(page)
    if username:
        sign_in(page, username, password)
    return page


def wait_idle(page, timeout: float = 20000) -> None:
    """Wait until Streamlit has finished the current script run (its own data-test-script-state flag)."""
    page.wait_for_timeout(350)  # let a just-triggered rerun begin
    page.wait_for_function(
        "() => { const el = document.querySelector('[data-test-script-state]');"
        " return el && !['running', 'initial'].includes(el.getAttribute('data-test-script-state')); }",
        timeout=timeout)
    page.wait_for_timeout(250)


def start_workout(page, routine_name: str, picks: tuple[str, ...] = ()) -> None:
    """From the Workout start screen, choose a routine (and, for routines over the exercise limit,
    today's exercises) and start it."""
    select = page.get_by_test_id("stSelectbox").filter(has_text="Routine")
    center(select)
    select.click()
    page.get_by_role("option", name=routine_name, exact=False).first.click()
    wait_idle(page)
    for name in picks:
        chooser = page.get_by_test_id("stMultiSelect").locator("input")
        center(chooser)
        chooser.click()
        page.get_by_role("option", name=name, exact=False).first.click()
        wait_idle(page)
        page.keyboard.press("Escape")
    if picks:  # make sure the options list is closed and not covering the button
        page.get_by_role("heading", name="Start a workout").click()
        wait_idle(page)
    start = page.get_by_role("button", name="Start workout")
    center(start)
    start.click()
    wait_idle(page)


def scroll_main(page, y: int) -> None:
    """Streamlit scrolls its main panel, not the window."""
    page.evaluate(f"document.querySelector('[data-testid=\"stMain\"]').scrollTo(0, {y})")
    page.wait_for_timeout(300)


def center(locator) -> None:
    """Scroll an element to the middle of the screen (like a user would before tapping it)."""
    locator.first.evaluate("e => e.scrollIntoView({block: 'center'})")
    locator.page.wait_for_timeout(200)


def set_number(page, key: str, value) -> None:
    """Type into a text or number input identified by its widget key, then commit (Enter)."""
    box = page.locator(f".st-key-{key} input")
    center(box)
    box.fill(str(value))
    box.press("Enter")
    wait_idle(page)


LAYOUT_PROBE = """
() => {
  const vw = window.innerWidth;
  const rows = [...document.querySelectorAll('[class*="st-key-set-"]')].map(row => {
    const inputs = [...row.querySelectorAll('input')];
    const boxes = inputs.map(i => i.getBoundingClientRect());
    return {
      key: [...row.classList].find(c => c.startsWith('st-key-')),
      sameLine: boxes.length === 2 && Math.max(...boxes.map(b => b.top)) - Math.min(...boxes.map(b => b.top)) < 2,
      steppers: row.querySelectorAll('[data-testid^="stNumberInputStep"], [data-testid="stNumberInputClearButton"]').length,
      inViewport: boxes.every(b => b.left >= 0 && b.right <= vw + 0.5),
      widths: boxes.map(b => Math.round(b.width)),
      overflow: inputs.filter(i => i.value && i.scrollWidth > i.clientWidth + 1).map(i => i.value),
      inputModes: inputs.map(i => i.getAttribute('inputmode')),
      fontSizes: inputs.map(i => parseFloat(getComputedStyle(i).fontSize)),
    };
  });
  const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const buttons = [...document.querySelectorAll('[data-testid="stMain"] button')].filter(visible)
    .filter(b => !b.closest('[data-testid="stNumberInputContainer"]'))
    .map(b => ({text: (b.innerText || b.getAttribute('aria-label') || '').trim().slice(0, 30),
                h: Math.round(b.getBoundingClientRect().height), w: Math.round(b.getBoundingClientRect().width)}));
  const main = document.querySelector('[data-testid="stMain"]');
  const complete = document.querySelector('.st-key-finish-bar button');
  const cr = complete ? complete.getBoundingClientRect() : null;
  return {
    vw, scrollWidth: Math.max(document.documentElement.scrollWidth, main.scrollWidth),
    mainClientWidth: main.clientWidth,
    rows, buttons,
    completeOnScreen: cr ? (cr.top >= 0 && cr.bottom <= window.innerHeight) : null,
  };
}
"""
