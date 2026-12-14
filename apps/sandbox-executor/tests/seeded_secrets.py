import functools
import hashlib
import os
import random
import secrets
from collections.abc import Iterator

SEED_ENV = "CREDENTIAL_TEST_SEED"
DEFAULT_SEED = 0
STRESS_MODE = "random"
TEMP_NAME_CHARACTERS = "abcdefghijklmnopqrstuvwxyz0123456789_"
TEMP_NAME_LENGTH = 8


@functools.cache
def resolve_seed() -> int:
    raw = os.environ.get(SEED_ENV, "").strip()
    if not raw:
        return DEFAULT_SEED
    if raw.lower() == STRESS_MODE:
        return secrets.randbits(32)
    try:
        return int(raw)
    except ValueError:
        raise ValueError(f"{SEED_ENV} must be an integer or {STRESS_MODE!r}") from None


def generator(label: str) -> random.Random:
    digest = hashlib.sha256(f"{resolve_seed()}:{label}".encode()).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def seed_note() -> str:
    seed = resolve_seed()
    return f"seed={seed} (set {SEED_ENV}={seed} to reproduce)"


def name_sequence(rng: random.Random) -> Iterator[str]:
    while True:
        yield "".join(rng.choice(TEMP_NAME_CHARACTERS) for _ in range(TEMP_NAME_LENGTH))


resolve_seed()
