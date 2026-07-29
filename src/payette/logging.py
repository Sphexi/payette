# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Structured logging configuration for Payette.

Payette is a windowed desktop app with **no console**, so logs are written as
JSON to a **rotating file** at ``%APPDATA%\\Payette\\logs\\payette.log`` (not
stdout). Rotation caps disk use. structlog renders the records; a
:class:`~logging.handlers.RotatingFileHandler` on the stdlib root logger writes
them.

PII redaction guardrail
------------------------------------------------
SIN, date of birth, and banking details are sensitive PII and MUST NEVER be
logged. This module installs a structlog processor that recursively redacts any
event-dict key whose (case-insensitive) name matches a known-sensitive field —
``sin``, ``social_insurance_number``, ``dob``, ``date_of_birth``,
``bank_account``, ``account_number``, ``account``, ``transit``,
``institution``, ``institution_number``, ``routing``, ``iban`` — replacing the
value with ``"[REDACTED]"`` at any nesting depth (through nested dicts, lists,
tuples, and sets).

As a second backstop, any SIN-shaped digit run (nine digits, optionally grouped
by a space or dash) inside a **string** value is masked too, so a SIN that slips
into an exception message or rendered traceback — e.g. from the PII-bearing
output paths added in later sessions — is not written verbatim.

This redaction is a defence-in-depth backstop, not a licence to pass PII to the
logger. Sensitive values must still be kept out of log calls in the first place;
this processor exists so an accidental inclusion never reaches the log file.
"""

from __future__ import annotations

import logging
import re
from collections.abc import MutableMapping
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, cast

import structlog
from structlog.typing import EventDict, WrappedLogger

# Keys whose values must never appear in logs. Compared case-insensitively
# against the exact key name (see ``_is_sensitive_key``).
_SENSITIVE_KEYS: frozenset[str] = frozenset(
    {
        "sin",
        "social_insurance_number",
        "dob",
        "date_of_birth",
        "bank_account",
        "account_number",
        "account",
        "transit",
        "institution",
        "institution_number",
        "routing",
        "iban",
        # Employee direct-deposit banking (models.employee) and employer EFT
        # settlement account (models.employer) — banking PII. The bare
        # "transit"/"institution_number" keys above do not match these prefixed
        # field names, so they are listed explicitly (defence-in-depth: these
        # values belong only in the EFT file, never in a log).
        "bank_institution",
        "bank_transit",
        "eft_settlement_institution",
        "eft_settlement_transit",
        "eft_settlement_account",
        # Proprietor SIN(s) on the employer profile (models.employer)
        # — sensitive PII. The bare "sin" key above does not match these
        # prefixed field names, so they are listed explicitly: a proprietor SIN
        # belongs only on the T4 Summary, never in a log.
        "proprietor1_sin",
        "proprietor2_sin",
        # At-rest encryption: the master password and any derived /
        # wrapped key material must never reach the log file. These
        # values live only in memory or inside the vault header — logging one would
        # defeat the encryption. Listed defensively so an accidental inclusion in a
        # log call or a rendered traceback is redacted.
        "password",
        "passphrase",
        "master_password",
        "new_password",
        "old_password",
        "current_password",
        "dek",
        "kek",
        "data_key",
        "key_material",
        "wrapped_dek",
        "secret",
    }
)

_REDACTED: str = "[REDACTED]"

# Free-text PII backstop. Key-based redaction only catches structured fields; a
# SIN can also slip into a *string* value — most plausibly an exception message
# or rendered traceback from the PII-bearing output paths added in later sessions
# (paystub, EFT banking, T4/ROE which carry the SIN). A SIN is nine digits,
# optionally grouped by a space or dash ("123 456 789"); mask any such run inside
# a string. The 3-3-3 shape with word boundaries does not match ISO dates
# (4-2-2), 10-digit phone numbers, or hex checksums, so benign values are left
# alone. This is defence-in-depth, not a licence to log a SIN.
_SIN_TEXT_RE = re.compile(r"\b\d{3}[ -]?\d{3}[ -]?\d{3}\b")
_REDACTED_SIN: str = "[REDACTED-SIN]"


def _redact_text(text: str) -> str:
    """Mask any SIN-shaped digit run inside a free-text string value."""
    return _SIN_TEXT_RE.sub(_REDACTED_SIN, text)


# Rotating-file defaults: 5 MB per file, keep five older files. Caps total log
# disk use at roughly 30 MB ("rotation caps disk use").
_MAX_BYTES = 5 * 1024 * 1024
_BACKUP_COUNT = 5

# Marker attribute so :func:`configure_logging` is idempotent — it identifies the
# handler this module installed and never stacks a second one.
_HANDLER_MARKER = "_payette_log_handler"


def _is_sensitive_key(key: object) -> bool:
    """Return whether ``key`` names a sensitive field that must be redacted.

    Args:
        key: A mapping key encountered while walking the event dict. Only string
            keys can be sensitive; non-string keys are always treated as safe.

    Returns:
        ``True`` if ``key`` is a string matching a known-sensitive field name
        (case-insensitively), otherwise ``False``.
    """
    return isinstance(key, str) and key.lower() in _SENSITIVE_KEYS


def _redact_value(value: Any) -> Any:
    """Recursively redact sensitive keys within an arbitrary value.

    Traverses nested mappings and common collection types so sensitive fields
    are redacted at any nesting depth. Values under a sensitive key are replaced
    wholesale with ``"[REDACTED]"``; other values are returned re-built with
    their contents redacted.

    Args:
        value: Any value from the log event dict (mapping, sequence, or scalar).

    Returns:
        The value with all sensitive keys redacted. Scalars are returned
        unchanged.
    """
    if isinstance(value, MutableMapping):
        return {
            key: (_REDACTED if _is_sensitive_key(key) else _redact_value(val))
            for key, val in value.items()
        }
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(item) for item in value)
    if isinstance(value, set):
        return {_redact_value(item) for item in value}
    if isinstance(value, str):
        return _redact_text(value)
    return value


def redact_pii_processor(
    _logger: WrappedLogger, _method_name: str, event_dict: EventDict
) -> EventDict:
    """structlog processor that redacts sensitive PII from every log event.

    Any key matching a known-sensitive field name has its value replaced with
    ``"[REDACTED]"``, at the top level and at any nesting depth.

    Args:
        _logger: The wrapped logger (unused; required by the processor protocol).
        _method_name: The log method name (unused; required by the protocol).
        event_dict: The mutable event dictionary to sanitise.

    Returns:
        The sanitised event dictionary.
    """
    result = _redact_value(dict(event_dict))
    # ``_redact_value`` returns a plain dict for a mapping input; satisfy typing.
    return dict(result)


def _numeric_level(level: str) -> int:
    """Translate a level name into its numeric logging level.

    Args:
        level: A level name such as ``"INFO"`` or ``"DEBUG"`` (case-insensitive).

    Returns:
        The corresponding numeric level, falling back to ``logging.INFO`` for an
        unrecognised name.
    """
    numeric = logging.getLevelName(level.upper())
    return numeric if isinstance(numeric, int) else logging.INFO


def _remove_existing_handler(root: logging.Logger) -> None:
    """Remove and close any handler this module previously installed.

    Keeps :func:`configure_logging` idempotent across repeated calls (e.g. app
    startup and per-test setup) without leaking file handles.

    Args:
        root: The root logger to clean up.
    """
    for handler in list(root.handlers):
        if getattr(handler, _HANDLER_MARKER, False):
            root.removeHandler(handler)
            handler.close()


def configure_logging(log_file: Path, level: str = "INFO") -> None:
    """Configure structlog to write redacted JSON logs to a rotating file.

    Idempotent: safe to call more than once. Each call removes the handler a
    prior call installed and installs a fresh one, so repeated configuration
    (startup plus tests) never stacks handlers or leaks file descriptors. The
    PII redaction processor runs after exception/stack rendering but before the
    JSON render, so no sensitive value — including one inside a rendered
    traceback — can reach the log file.

    Args:
        log_file: Destination log file path (``%APPDATA%\\Payette\\logs\\
            payette.log`` in production). Its parent directory must already
            exist — create it via :func:`payette.paths.ensure_app_dirs`.
        level: Minimum level name to emit (e.g. ``"INFO"``, ``"DEBUG"``). Parsed
            case-insensitively; unknown names fall back to ``INFO``.
    """
    numeric = _numeric_level(level)

    # structlog processors shared by both structlog-native and stdlib log
    # records. Redaction runs **after** ``StackInfoRenderer``/``format_exc_info``
    # so it scrubs the *rendered* ``exception``/``stack`` strings too — a SIN in a
    # traceback would otherwise be materialised into the event dict only after an
    # earlier redaction pass and reach the file verbatim. Ordering it
    # last still scrubs every record, including any routed through stdlib logging.
    shared_processors: list[structlog.typing.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        redact_pii_processor,
    ]

    # The stdlib handler renders the final JSON line via structlog's
    # ProcessorFormatter, so records flow structlog -> stdlib logger ->
    # RotatingFileHandler and rotation actually applies.
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.JSONRenderer(),
        ],
    )

    handler = RotatingFileHandler(
        log_file,
        maxBytes=_MAX_BYTES,
        backupCount=_BACKUP_COUNT,
        encoding="utf-8",
    )
    setattr(handler, _HANDLER_MARKER, True)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    _remove_existing_handler(root)
    root.addHandler(handler)
    root.setLevel(numeric)

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(numeric),
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )


def get_logger(*args: Any, **kwargs: Any) -> structlog.stdlib.BoundLogger:
    """Return a bound structlog logger.

    Thin pass-through to :func:`structlog.get_logger` so callers depend on this
    module rather than structlog directly, keeping the logging backend
    swappable.

    Args:
        *args: Positional arguments forwarded to ``structlog.get_logger`` —
            typically a single logger name.
        **kwargs: Initial bound context values forwarded to the logger.

    Returns:
        A bound logger ready for structured logging.
    """
    return cast(structlog.stdlib.BoundLogger, structlog.get_logger(*args, **kwargs))
