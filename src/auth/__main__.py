"""CLI for web UI accounts: ``python -m src.auth add|passwd|disable|enable|list|claim-conversations``.

Run it inside the container (``docker exec -it sre-agent python -m src.auth add <username>``). The password is asked
twice without echo, or read from one line of stdin with ``--password-stdin``. The store is ``--db``, else
``AUTH_DB_PATH``. Changing a password or disabling an account ends that account's sessions.

``claim-conversations <username>`` gives every conversation without an owner (those saved before accounts) to that
account; until then the web UI shows them to nobody. The history is ``--history-dir``, else
``CONVERSATION_HISTORY_DIR``, else ``/app/conversations``.
"""

import argparse
import getpass
import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime

import argon2

from src.agent.history import assign_unowned
from src.auth import store

MIN_PASSWORD_LENGTH = 12


class CliError(Exception):
    pass


def _read_password(from_stdin: bool, read: Callable[[str], str] = getpass.getpass) -> str:
    if from_stdin:
        password = sys.stdin.readline().rstrip("\n")
    else:
        password = read("Password: ")
        if read("Again: ") != password:
            raise CliError("the passwords differ")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise CliError(f"the password needs at least {MIN_PASSWORD_LENGTH} characters")
    return password


def main(argv: list[str] | None = None, read: Callable[[str], str] = getpass.getpass) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.auth", description="Manage web UI accounts.")
    parser.add_argument("--db", default=os.environ.get("AUTH_DB_PATH", ""), help="accounts store (AUTH_DB_PATH)")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("add", "create an account"),
        ("passwd", "set a new password (ends its sessions)"),
        ("disable", "disable an account (ends its sessions)"),
        ("enable", "enable a disabled account"),
    ):
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument("username")
        if name in ("add", "passwd"):
            cmd.add_argument("--password-stdin", action="store_true", help="read the password from one stdin line")
    sub.add_parser("list", help="list accounts")
    claim = sub.add_parser("claim-conversations", help="give conversations without an owner to an account")
    claim.add_argument("username")
    claim.add_argument(
        "--history-dir",
        default=os.environ.get("CONVERSATION_HISTORY_DIR") or "/app/conversations",
        help="conversation history (CONVERSATION_HISTORY_DIR)",
    )
    args = parser.parse_args(argv)

    if not args.db:
        print("No accounts store: pass --db or set AUTH_DB_PATH", file=sys.stderr)  # noqa: T201
        return 2
    conn = store.connect(args.db)
    try:
        if args.command == "list":
            for account in store.list_accounts(conn):
                state = "disabled" if account.disabled else "active"
                print(f"{account.username}\t{state}\tcreated {account.created_at:%Y-%m-%d}")  # noqa: T201
            return 0
        if args.command == "claim-conversations":
            claimer = store.find_account(conn, args.username)
            if claimer is None:
                raise store.NoSuchAccountError(args.username)
            changed = assign_unowned(args.history_dir, claimer.username)
            print(f"{changed} conversation(s) without an owner now belong to {claimer.username}")  # noqa: T201
            return 0
        if args.command in ("add", "passwd"):
            store.validate_username(args.username)
            password_hash = argon2.PasswordHasher().hash(_read_password(args.password_stdin, read))
            if args.command == "add":
                store.create_account(conn, args.username, password_hash, now=datetime.now(UTC))
                print(f"Created {args.username}")  # noqa: T201
            else:
                store.set_password(conn, args.username, password_hash)
                print(f"New password set for {args.username}; its sessions ended")  # noqa: T201
            return 0
        store.set_disabled(conn, args.username, disabled=args.command == "disable")
        print(f"{args.username} {args.command}d")  # noqa: T201
        return 0
    except (CliError, ValueError) as exc:
        print(f"Refused: {exc}", file=sys.stderr)  # noqa: T201
        return 1
    except store.AccountExistsError:
        print(f"Refused: {args.username} already exists", file=sys.stderr)  # noqa: T201
        return 1
    except store.NoSuchAccountError:
        print(f"Refused: no account {args.username}", file=sys.stderr)  # noqa: T201
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
