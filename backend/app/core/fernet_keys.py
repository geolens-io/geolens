"""Canonical form of a configured Fernet key."""

import base64


def canonical_fernet_key(raw: str) -> bytes:
    """Return ``raw`` re-encoded as canonical url-safe base64 of its 32 bytes.

    Decodes the way cryptography 50 did, with the non-validating
    ``urlsafe_b64decode`` over the key's UTF-8 bytes, which drops every byte
    outside the base64 alphabet, so every key 50 accepted keeps the same
    bytes. cryptography 51 itself refuses a key with ``+`` or ``/``, extra
    padding or a non-ASCII character (51.0.0 also whitespace and nonzero
    trailing bits), and accepts an unpadded key that this decode refuses.
    Raises ``ValueError`` unless the key decodes to exactly 32 bytes.
    """
    key = base64.urlsafe_b64decode(raw.encode())
    if len(key) != 32:
        raise ValueError("A Fernet key must decode to 32 bytes.")
    return base64.urlsafe_b64encode(key)
