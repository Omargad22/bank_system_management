"""Cryptographic PIN hashing, verification, and unique identifier generators."""

import hashlib
import hmac
import secrets
import uuid

from app.exceptions.banking import ValidationError

_ALGORITHM = "pbkdf2_sha256"
_DEFAULT_ITERATIONS = 120_000
_SALT_BYTES = 16


def hash_pin(pin: str, iterations: int = _DEFAULT_ITERATIONS) -> str:
    """Hash a user PIN using PBKDF2-HMAC-SHA256 with a random salt."""
    if not isinstance(pin, str) or not pin:
        raise ValidationError("PIN must be a non-empty string.")
    if iterations <= 0:
        raise ValidationError("PBKDF2 iterations must be a positive integer.")

    salt_bytes = secrets.token_bytes(_SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt_bytes, iterations)
    return f"{_ALGORITHM}${iterations}${salt_bytes.hex()}${digest.hex()}"


def verify_pin(pin: str, stored_hash: str) -> bool:
    """Verify a plaintext PIN against a stored PBKDF2-HMAC-SHA256 hash."""
    if not isinstance(pin, str) or not pin or not isinstance(stored_hash, str):
        return False

    parts = stored_hash.split("$")
    if len(parts) != 4:
        return False

    algorithm, iter_str, salt_hex, expected_digest_hex = parts
    if algorithm != _ALGORITHM:
        return False

    try:
        iterations = int(iter_str)
        if iterations <= 0:
            return False
        salt_bytes = bytes.fromhex(salt_hex)
    except ValueError:
        return False

    computed = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt_bytes, iterations)
    return hmac.compare_digest(computed.hex(), expected_digest_hex)


def generate_uid() -> str:
    """Generate a globally unique UUID4 identifier string."""
    return str(uuid.uuid4())


def generate_reference(prefix: str = "TXN") -> str:
    """Generate a unique human-readable transaction/operation reference code."""
    clean_prefix = prefix.strip().upper() or "TXN"
    return f"{clean_prefix}-{uuid.uuid4().hex[:12].upper()}"
