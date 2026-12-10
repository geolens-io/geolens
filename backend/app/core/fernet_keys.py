"""Canonical form of a configured Fernet key."""

import base64


def canonical_fernet_key(raw: str) -> bytes:
    """Return ``raw`` re-encoded as canonical url-safe base64 of its 32 bytes.

    Decodes the way cryptography 50 did, with the non-validating
    ``urlsafe_b64decode`` over the key's UTF-8 bytes, which drops every byte
    outside the base64 alphabet. A key 50 accepted (``+`` or ``/``, stray
    whitespace or non-ASCII characters, extra padding, nonzero trailing bits)
    keeps the same bytes under cryptography 51, which refuses those forms but
    accepts an unpadded key that this decode refuses. Raises ``ValueError``
    unless the key decodes to exactly 32 bytes.
    """
    key = base64.urlsafe_b64decode(raw.encode())
    if len(key) != 32:
        raise ValueError("A Fernet key must decode to 32 bytes.")
    return base64.urlsafe_b64encode(key)
