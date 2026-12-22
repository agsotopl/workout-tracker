"""Administration on the server (needs shell access to where the database lives).

    python manage.py init-admin       # set up the administrator account (andressoto / Andres by default)
    python manage.py reset-password --username NAME
    python manage.py list-users

Everything else (creating accounts, editing, disabling) is on the User Management page.

init-admin takes over the data recorded before accounts existed, or updates the administrator account if it
already exists; running it again never creates a second account. App launches never change credentials.

The database is WORKOUT_DB_PATH (default data/workouts.db); it is created or upgraded first, with a backup
before any migration. Passwords are always prompted, never taken from the command line (which would leave
them in shell history and process lists) and never printed or stored in plain text.
"""
from __future__ import annotations

import argparse
import getpass
import sys

from utils import auth
from utils import database as db

ADMIN_USERNAME, ADMIN_DISPLAY_NAME = "andressoto", "Andres"


def ask_password() -> str:
    first = getpass.getpass("Password (10+ characters): ")
    if first != getpass.getpass("Repeat password: "):
        raise auth.AuthError("The passwords don't match.")
    return first


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("init-admin")
    p.add_argument("--username", default=ADMIN_USERNAME)
    p.add_argument("--display-name", default=ADMIN_DISPLAY_NAME)
    p = sub.add_parser("reset-password")
    p.add_argument("--username", required=True)
    sub.add_parser("list-users")
    args = parser.parse_args(argv)

    db.init_db()
    try:
        with db.connect() as conn:
            if args.command == "init-admin":
                user, action = auth.init_admin(conn, args.username, args.display_name, ask_password())
                print(f"Administrator {args.username}: {action} (user {user}).")
            elif args.command == "reset-password":
                row = conn.execute("SELECT id FROM users WHERE username = ? AND status != 'unclaimed'",
                                   (args.username,)).fetchone()
                if row is None:
                    raise auth.AuthError("No such account.")
                auth.set_password(conn, row["id"], ask_password())
                print(f"Password reset for {args.username}; all of its sessions were ended.")
            elif args.command == "list-users":
                for r in conn.execute("SELECT id, username, display_name, status, is_admin FROM users ORDER BY id"):
                    print(f"{r['id']:>4}  {r['username']:<24} {r['display_name']:<24} {r['status']:<10}"
                          f"{' admin' if r['is_admin'] else ''}")
    except auth.AuthError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
