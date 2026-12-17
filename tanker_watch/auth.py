from __future__ import annotations

import base64
import hashlib
import hmac
import secrets


SCHEME = "pbkdf2_sha256"
DEFAULT_ITERATIONS = 600_000
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def normalize_access_code(code: str) -> str:
    return "".join(character for character in code.upper() if character not in " -\t\r\n")


def generate_access_code(groups: int = 3, group_length: int = 4) -> str:
    return "-".join(
        "".join(secrets.choice(CODE_ALPHABET) for _ in range(group_length))
        for _ in range(groups)
    )


def hash_access_code(code: str, *, iterations: int = DEFAULT_ITERATIONS, salt: bytes | None = None) -> str:
    normalized = normalize_access_code(code)
    if len(normalized) < 8:
        raise ValueError("access code must contain at least 8 characters")
    actual_salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", normalized.encode("utf-8"), actual_salt, iterations)
    encoded_salt = base64.urlsafe_b64encode(actual_salt).decode("ascii").rstrip("=")
    encoded_digest = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return f"{SCHEME}${iterations}${encoded_salt}${encoded_digest}"


def _decode_urlsafe(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def validate_access_code_hash(encoded: str) -> None:
    try:
        scheme, iterations_text, salt_text, digest_text = encoded.split("$", 3)
        iterations = int(iterations_text)
        salt = _decode_urlsafe(salt_text)
        digest = _decode_urlsafe(digest_text)
    except (ValueError, TypeError) as exc:
        raise ValueError("expected pbkdf2_sha256$iterations$salt$digest") from exc
    if scheme != SCHEME:
        raise ValueError(f"unsupported scheme {scheme!r}")
    if iterations < 100_000:
        raise ValueError("iteration count is too low")
    if len(salt) < 16 or len(digest) != 32:
        raise ValueError("salt or digest has an invalid length")


def verify_access_code(code: str, encoded: str) -> bool:
    try:
        validate_access_code_hash(encoded)
        _, iterations_text, salt_text, digest_text = encoded.split("$", 3)
        expected = _decode_urlsafe(digest_text)
        actual = hashlib.pbkdf2_hmac(
            "sha256",
            normalize_access_code(code).encode("utf-8"),
            _decode_urlsafe(salt_text),
            int(iterations_text),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)

