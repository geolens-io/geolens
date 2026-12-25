"""Password complexity validator.

Enforces configurable minimum length and character-class diversity at every
password entry point:
  - POST /auth/register/
  - POST /auth/change-password/
  - POST /admin/users/          (admin create)
  - POST /admin/users/{id}/convert-saml-to-local/
  - POST /admin/users/{id}/reset-password/   (admin reset)

Policy (defaults, configurable via env):
  - Minimum length: 12 characters  (PASSWORD_MIN_LENGTH)
  - Character-class diversity: 3 of 4 classes  (PASSWORD_REQUIRE_CLASSES)
    Classes: lowercase [a-z], uppercase [A-Z], digit [0-9], symbol (everything else)
  - Maximum 72 bytes once UTF-8 encoded (bcrypt's input limit; not configurable)

A denylist (breached passwords) is not implemented.
"""

from __future__ import annotations

# Bcrypt hashes at most 72 bytes, and pwdlib's BcryptHasher raises ValueError
# rather than truncating. Every entry point above accepts up to 256 characters,
# so checking here, before hashing, gives one refusal shape instead of an
# unhandled 500/409 downstream. A property of the hash, not a policy knob.
BCRYPT_MAX_PASSWORD_BYTES = 72


class PasswordPolicyError(ValueError):
    """A refused password: ``code`` names the rule, ``limits`` its numbers."""

    def __init__(self, message: str, code: str, limits: dict[str, int]) -> None:
        super().__init__(message)
        self.code = code
        self.limits = limits


def validate_password_complexity(
    password: str,
    *,
    min_length: int,
    require_classes: int,
) -> None:
    """Validate password length and character-class diversity.

    Raises PasswordPolicyError if too short, too long once UTF-8 encoded (bcrypt's
    72-byte limit), or lacking sufficient class diversity. The message is
    user-facing.

    The "symbol" class is anything that is not a letter or digit, whitespace
    and Unicode punctuation included, so ``Aaaaaaaaaaa1 `` (trailing space)
    meets the default 3-of-4 rule. Intentional: the 12-char floor already
    gives ~72 bits of entropy, and excluding whitespace would reject
    legitimate passwords. Operators wanting stricter rules can raise
    ``PASSWORD_REQUIRE_CLASSES`` to 4.
    """
    if len(password) < min_length:
        raise PasswordPolicyError(
            f"Password must be at least {min_length} characters",
            "string_too_short",
            {"min_length": min_length},
        )

    # Checked before class diversity so a long multibyte password is told the
    # real reason rather than a class-diversity message it may also trip.
    encoded_length = len(password.encode("utf-8"))
    if encoded_length > BCRYPT_MAX_PASSWORD_BYTES:
        raise PasswordPolicyError(
            f"Password must be at most {BCRYPT_MAX_PASSWORD_BYTES} bytes when "
            f"encoded as UTF-8 (this one is {encoded_length}); accented, "
            "non-Latin and emoji characters each count as more than one byte",
            "password_too_many_bytes",
            {"max_length": BCRYPT_MAX_PASSWORD_BYTES},
        )

    has_lower = any(c.islower() for c in password)
    has_upper = any(c.isupper() for c in password)
    has_digit = any(c.isdigit() for c in password)
    has_symbol = any(not c.isalpha() and not c.isdigit() for c in password)

    classes_present = sum([has_lower, has_upper, has_digit, has_symbol])
    if classes_present < require_classes:
        raise PasswordPolicyError(
            f"Password must include at least {require_classes} of: "
            "lowercase, uppercase, digit, symbol",
            "password_too_few_classes",
            {"min_classes": require_classes},
        )


def validate_password_from_settings(password: object) -> None:
    """Validate *password* against ``PASSWORD_MIN_LENGTH`` and
    ``PASSWORD_REQUIRE_CLASSES`` from the application settings.

    For a ``mode="before"`` field validator, so the refusal states the
    configured length and not the schema's floor. A value that isn't a string
    is left to the field's own type check. The error carries the rule and its
    limit into the 422's field errors.
    """
    if not isinstance(password, str):
        return
    # Lazy import to avoid circular: config -> password_policy -> config.
    from pydantic_core import PydanticCustomError  # noqa: PLC0415

    from app.core.config import settings  # noqa: PLC0415

    try:
        validate_password_complexity(
            password,
            min_length=settings.password_min_length,
            require_classes=settings.password_require_classes,
        )
    except PasswordPolicyError as exc:
        raise PydanticCustomError(exc.code, str(exc), dict(exc.limits)) from None
