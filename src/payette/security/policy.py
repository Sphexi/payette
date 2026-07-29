# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Master-password strength policy.

After device theft the only barrier left is the password's strength multiplied by
the Argon2id cost, so a floor is enforced at setup and password-change time. The
policy is deliberately simple (no external dependency): a minimum length that
favours passphrases, plus a small block-list of obviously weak choices. The UI
shows a live strength hint, but this function is the authoritative gate.
"""

from __future__ import annotations

from payette.security.errors import WeakPasswordError

# Minimum master-password length (security review: favour passphrases over
# complexity rules). Twelve characters is the committed floor.
MIN_PASSWORD_LENGTH = 12

# A tiny block-list of the most obvious weak passwords. This is not a
# comprehensive dictionary check — it just stops the laziest choices that would
# otherwise satisfy the length rule (e.g. "password1234").
_BLOCKLIST: frozenset[str] = frozenset(
    {
        "password1234",
        "123456789012",
        "qwertyuiop12",
        "changemechan",
        "payettepayet",
        "letmeinletme",
    }
)


def validate_password_strength(password: str) -> None:
    """Raise :class:`WeakPasswordError` if ``password`` is too weak to accept.

    Args:
        password: The proposed master password.

    Raises:
        WeakPasswordError: The password is shorter than
            :data:`MIN_PASSWORD_LENGTH` or matches the weak-password block-list.
    """
    if len(password) < MIN_PASSWORD_LENGTH:
        raise WeakPasswordError(
            f"Password must be at least {MIN_PASSWORD_LENGTH} characters. "
            "A memorable passphrase of several words is a good choice."
        )
    if password.lower() in _BLOCKLIST:
        raise WeakPasswordError("That password is too common. Choose a stronger passphrase.")
