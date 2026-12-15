"""Argon2id password operations with bounded per-process memory use."""
from contextlib import contextmanager
import secrets
from threading import BoundedSemaphore
from argon2 import PasswordHasher, Type
from argon2.exceptions import VerificationError, InvalidHashError

# Fixed parameters: 64 MiB per operation, at most two simultaneous operations per worker.
HASHER = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=4, type=Type.ID)
_SLOTS = BoundedSemaphore(2)
_DUMMY_HASH = HASHER.hash(secrets.token_urlsafe(32))


class PasswordCapacityError(Exception):
    pass


@contextmanager
def password_slot():
    if not _SLOTS.acquire(blocking=False):
        raise PasswordCapacityError()
    try:
        yield
    finally:
        _SLOTS.release()


def hash_password(password: str) -> str:
    if not 12 <= len(password) <= 128:
        raise ValueError("Passwords must contain 12-128 characters")
    with password_slot():
        return HASHER.hash(password)


def verify_password(stored: str | None, password: str) -> tuple[bool, str | None]:
    """Unknown accounts still perform a real hash verification. Never truncate passwords."""
    with password_slot():
        try:
            HASHER.verify(stored or _DUMMY_HASH, password)
        except (VerificationError, InvalidHashError):
            return False, None
        if stored is None:
            return False, None
        replacement = HASHER.hash(password) if HASHER.check_needs_rehash(stored) else None
        return True, replacement
