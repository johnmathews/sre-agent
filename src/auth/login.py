"""Password login with a per-browser lockout (the journal's design) and a bounded hasher queue (the tracker's).

Lockout keys:

- A browser that has logged in to the account before carries a ``login_device`` cookie the store knows. Its
  failures count against that browser alone, so nobody else can lock it.
- Every other client (no cookie, or one this account has not seen) shares one counter per username. Five failures
  in 15 minutes lock it for 15 minutes. A stranger can therefore lock the account out of *new* browsers, never out
  of one it has used before.

Unknown usernames count and lock like real ones and run a dummy verify, so neither timing nor answers tell whether
an account exists.
"""

import asyncio
import contextlib
import secrets
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import argon2
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from src.auth import store


class HasherBusyError(Exception):
    """The hasher's queue is full, or the wait for it ran out."""


class Hasher:
    """argon2id behind one slot: one hash at a time, ``max_waiting`` callers may queue for ``wait_seconds``."""

    def __init__(self, ph: argon2.PasswordHasher, *, max_waiting: int = 8, wait_seconds: float = 5.0) -> None:
        self._ph = ph
        self._max_waiting = max_waiting
        self._wait_seconds = wait_seconds
        self._slot = asyncio.Semaphore(1)
        self._pending = 0
        self._dummy: str | None = None

    def hash_sync(self, password: str) -> str:
        return self._ph.hash(password)

    def needs_rehash(self, password_hash: str) -> bool:
        try:
            return self._ph.check_needs_rehash(password_hash)
        except InvalidHashError:
            return True

    def _verify_blocking(self, password_hash: str, password: str) -> bool:
        try:
            return self._ph.verify(password_hash, password)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False

    async def _in_slot[T](self, fn: Callable[[], T]) -> T:
        if self._pending > self._max_waiting:
            raise HasherBusyError
        self._pending += 1
        try:
            try:
                await asyncio.wait_for(self._slot.acquire(), timeout=self._wait_seconds)
            except TimeoutError as exc:
                raise HasherBusyError from exc
            try:
                return await asyncio.to_thread(fn)
            finally:
                self._slot.release()
        finally:
            self._pending -= 1

    async def verify(self, password_hash: str, password: str) -> bool:
        return await self._in_slot(lambda: self._verify_blocking(password_hash, password))

    async def hash(self, password: str) -> str:
        return await self._in_slot(lambda: self._ph.hash(password))

    async def dummy_verify(self, password: str) -> None:
        """Spend the time a real verify would, for a username with no account."""
        if self._dummy is None:
            self._dummy = await asyncio.to_thread(self._ph.hash, secrets.token_urlsafe(16))
        await self.verify(self._dummy, password)


@dataclass(frozen=True)
class LoginPolicy:
    session_ttl: timedelta
    threshold: int = 5
    window: timedelta = timedelta(minutes=15)
    lock_for: timedelta = timedelta(minutes=15)


@dataclass(frozen=True)
class Success:
    account: store.Account
    token: str
    device_id: str


@dataclass(frozen=True)
class Invalid:
    pass


@dataclass(frozen=True)
class Locked:
    retry_after_seconds: int


@dataclass(frozen=True)
class Busy:
    pass


def _shared_key(username: str) -> str:
    return f"user:{username.lower()}"


def _device_key(device_id: str, account_id: int) -> str:
    return f"device:{account_id}:{store.hash_token(device_id)}"


async def login(
    conn: sqlite3.Connection,
    hasher: Hasher,
    username: str,
    password: str,
    *,
    device_id: str | None,
    now: datetime,
    policy: LoginPolicy,
) -> Success | Invalid | Locked | Busy:
    if not store.USERNAME_RE.fullmatch(username):
        # No account can have this name: answer as for a wrong password, after the same hashing cost, and write
        # nothing, so made-up names cannot grow the failure table.
        try:
            await hasher.dummy_verify(password)
        except HasherBusyError:
            return Busy()
        return Invalid()

    account = store.find_account(conn, username)
    known = bool(device_id) and account is not None and store.is_known_device(conn, device_id or "", account.id)
    key = _device_key(device_id or "", account.id) if known and account else _shared_key(username)

    until = store.locked_until(conn, key, now=now)
    if until is not None:
        return Locked(retry_after_seconds=max(1, int((until - now).total_seconds())))

    try:
        if account is None or account.disabled:
            await hasher.dummy_verify(password)
            ok = False
        else:
            ok = await hasher.verify(account.password_hash, password)
    except HasherBusyError:
        return Busy()

    if not ok or account is None:
        locked = store.record_failure(
            conn, key, now=now, window=policy.window, threshold=policy.threshold, lock_for=policy.lock_for
        )
        if locked is not None:
            return Locked(retry_after_seconds=max(1, int((locked - now).total_seconds())))
        return Invalid()

    store.clear_failures(conn, key)
    if hasher.needs_rehash(account.password_hash):
        # The old hash still verifies; if the hasher is busy, the next login upgrades it.
        with contextlib.suppress(HasherBusyError):
            store.set_password_hash_only(conn, account.id, await hasher.hash(password))
    device = device_id or secrets.token_urlsafe(24)
    store.remember_device(conn, device, account.id, now=now)
    token = store.create_session(conn, account.id, now=now, ttl=policy.session_ttl)
    return Success(account=account, token=token, device_id=device)
