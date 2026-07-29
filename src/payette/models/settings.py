# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Sphexi
"""Operator application-settings domain model.

Operator *payroll preferences* — distinct from the employer profile (legal
identity) and from :mod:`payette.config` (the fixed app-data layout). These are
the v1 keys of the ``app_settings`` key/value table: the default payment output,
the default bank file format, the running cheque sequence, a convenience default
province for new employees, and whether paystubs show YTD figures.

The table stores each key as a TEXT value; this module owns the typed view of
that key/value space. :class:`AppSettings` is a frozen Pydantic model with
:meth:`AppSettings.from_mapping` (parse the raw ``{key: text}`` rows into typed
fields, filling defaults for any missing key) and :meth:`AppSettings.to_mapping`
(serialise back to canonical text for persistence). Booleans serialise as
``"true"``/``"false"``; the running cheque numbers serialise as decimal strings.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation

from pydantic import BaseModel, ConfigDict, Field, field_validator

from payette.engine.interface import SUPPORTED_PROVINCES

# Allowed values for the two enum-like settings.
PAYMENT_DEFAULTS: tuple[str, ...] = ("ask", "eft", "cheque", "both", "none")
# EFT file formats the operator may select as the default. ``cpa005`` is the
# vendor-neutral Payments Canada Standard 005 generator; ``cpa005-td`` is the
# TD-edited profile. Both are Standard-005 generators (see
# :mod:`payette.output.eft`); more bank profiles are added as their specs land.
BANK_FORMATS: tuple[str, ...] = ("cpa005", "cpa005-td")

# The ``app_settings`` keys managed by this model. Centralised so the
# serialisation round-trip and the service layer name them identically.
KEY_PAYMENT_DEFAULT = "payment_default"
KEY_DEFAULT_BANK_FORMAT = "default_bank_format"
KEY_CHEQUE_START_NUMBER = "cheque_start_number"
KEY_NEXT_CHEQUE_NUMBER = "next_cheque_number"
KEY_DEFAULT_PROVINCE = "default_province"
KEY_PAYSTUB_SHOW_YTD = "paystub_show_ytd"
# Quebec health-services fund (FSS) employer-contribution rate,
# a Decimal **percent** (e.g. ``1.65`` for 1.65%). Operator-configured (Collect,
# not Calc): Revenu Québec issues each employer its FSS rate, which slides with
# total payroll and sector, so the app never derives it. Unset (``None``) ⇒ FSS
# is 0 and the RQ remittance view surfaces a "set your FSS rate" note (the
# sliding-interpolation formula is not RQ-verbatim, so it is never applied).
KEY_FSS_RATE = "fss_rate"
KEY_FORM_TEMPLATES_DIR = "form_templates_dir"

_TRUE_TEXT = "true"
_FALSE_TEXT = "false"


def _parse_bool(value: str) -> bool:
    """Parse a stored boolean text value (``"true"``/``"false"``)."""
    return value.strip().lower() in {_TRUE_TEXT, "1", "yes"}


def _parse_optional_decimal(value: str) -> Decimal | None:
    """Parse a stored money/rate text value into a :class:`~decimal.Decimal`.

    An empty (or whitespace-only) value means "unset" and yields ``None``. A
    malformed value raises so a bad stored rate surfaces rather than silently
    becoming zero.
    """
    text = value.strip()
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid decimal rate value {value!r}") from exc


class AppSettings(BaseModel):
    """Typed view of the operator's ``app_settings`` preferences.

    Frozen: a settings edit builds a new instance. Construct directly with typed
    fields, from persisted rows via :meth:`from_mapping`, or accept the
    all-defaults instance seeded on first run.

    Attributes:
        payment_default: Default payment output prompt selection — one of
            ``ask``/``eft``/``cheque``/``both``/``none`` (default ``ask``). The
            per-run prompt is pre-selected from this but always overridable.
        default_bank_format: Default EFT file format; ``cpa005`` in v1.
        cheque_start_number: The starting cheque number of the running sequence.
        next_cheque_number: The next cheque number to assign.
        default_province: Convenience default province for new employees; one of
            :data:`~payette.engine.interface.SUPPORTED_PROVINCES` or ``None``.
        paystub_show_ytd: Whether paystubs display year-to-date figures.
        fss_rate: The Quebec health-services fund (FSS) employer-contribution rate
            as a Decimal **percent** (e.g. ``Decimal("1.65")`` for 1.65%), or
            ``None`` when unset. Operator-configured (Revenu Québec issues it); the
            RQ remittance path multiplies ``fss_rate / 100`` by the FSS-subject QC
            payroll. Unset ⇒ FSS is 0.
        form_templates_dir: Operator's folder of official **fillable** government
            forms (CRA T4 / T4 Summary, Revenu Québec RL-1) for the fill renderer,
            or ``None`` to use the default
            ``%APPDATA%\\Payette\\form_templates``. Crown-copyright blanks are
            operator-supplied; when a form is absent the slip renders as a facsimile.
    """

    model_config = ConfigDict(frozen=True, str_strip_whitespace=True)

    payment_default: str = "ask"
    default_bank_format: str = "cpa005"
    cheque_start_number: int = Field(default=1, ge=1)
    next_cheque_number: int = Field(default=1, ge=1)
    default_province: str | None = None
    paystub_show_ytd: bool = True
    fss_rate: Decimal | None = None
    form_templates_dir: str | None = None

    @field_validator("payment_default")
    @classmethod
    def _payment_default_valid(cls, value: str) -> str:
        """Reject a payment default outside the allowed value set."""
        if value not in PAYMENT_DEFAULTS:
            raise ValueError(f"payment_default must be one of {', '.join(PAYMENT_DEFAULTS)}")
        return value

    @field_validator("default_bank_format")
    @classmethod
    def _bank_format_valid(cls, value: str) -> str:
        """Reject a bank format outside the supported set."""
        if value not in BANK_FORMATS:
            raise ValueError(f"default_bank_format must be one of {', '.join(BANK_FORMATS)}")
        return value

    @field_validator("default_province")
    @classmethod
    def _default_province_supported(cls, value: str | None) -> str | None:
        """Constrain a set default province to the in-scope jurisdictions."""
        if value is None or value == "":
            return None
        code = value.strip().upper()
        if code not in SUPPORTED_PROVINCES:
            raise ValueError(
                f"Unsupported province {value!r}; supported: "
                f"{', '.join(SUPPORTED_PROVINCES)} (Quebec is out of scope)"
            )
        return code

    @field_validator("fss_rate")
    @classmethod
    def _fss_rate_valid(cls, value: Decimal | None) -> Decimal | None:
        """Constrain the FSS rate to a non-negative percent (or ``None``)."""
        if value is None:
            return None
        if value < 0:
            raise ValueError("fss_rate must be a non-negative percent (e.g. 1.65 for 1.65%)")
        return value

    @classmethod
    def from_mapping(cls, rows: Mapping[str, str]) -> AppSettings:
        """Build :class:`AppSettings` from raw ``{key: text}`` rows.

        Any key absent from ``rows`` falls back to the field default, so a
        partially-populated table (or an empty one) still yields a complete,
        valid settings object.

        Args:
            rows: The ``app_settings`` key/value pairs as stored (all TEXT).

        Returns:
            The typed :class:`AppSettings`. Unknown keys in ``rows`` are ignored.
        """
        data: dict[str, object] = {}
        if KEY_PAYMENT_DEFAULT in rows:
            data["payment_default"] = rows[KEY_PAYMENT_DEFAULT]
        if KEY_DEFAULT_BANK_FORMAT in rows:
            data["default_bank_format"] = rows[KEY_DEFAULT_BANK_FORMAT]
        if KEY_CHEQUE_START_NUMBER in rows:
            data["cheque_start_number"] = int(rows[KEY_CHEQUE_START_NUMBER])
        if KEY_NEXT_CHEQUE_NUMBER in rows:
            data["next_cheque_number"] = int(rows[KEY_NEXT_CHEQUE_NUMBER])
        if KEY_DEFAULT_PROVINCE in rows:
            data["default_province"] = rows[KEY_DEFAULT_PROVINCE]
        if KEY_PAYSTUB_SHOW_YTD in rows:
            data["paystub_show_ytd"] = _parse_bool(rows[KEY_PAYSTUB_SHOW_YTD])
        if KEY_FSS_RATE in rows:
            data["fss_rate"] = _parse_optional_decimal(rows[KEY_FSS_RATE])
        if KEY_FORM_TEMPLATES_DIR in rows:
            data["form_templates_dir"] = rows[KEY_FORM_TEMPLATES_DIR] or None
        return cls.model_validate(data)

    def to_mapping(self) -> dict[str, str]:
        """Serialise these settings to canonical ``{key: text}`` rows.

        Every managed key is written (a full snapshot), so persisting the result
        leaves the table fully populated. ``default_province`` serialises to an
        empty string when unset.

        Returns:
            The ``app_settings`` key/value pairs to persist, all TEXT.
        """
        return {
            KEY_PAYMENT_DEFAULT: self.payment_default,
            KEY_DEFAULT_BANK_FORMAT: self.default_bank_format,
            KEY_CHEQUE_START_NUMBER: str(self.cheque_start_number),
            KEY_NEXT_CHEQUE_NUMBER: str(self.next_cheque_number),
            KEY_DEFAULT_PROVINCE: self.default_province or "",
            KEY_PAYSTUB_SHOW_YTD: _TRUE_TEXT if self.paystub_show_ytd else _FALSE_TEXT,
            KEY_FSS_RATE: "" if self.fss_rate is None else str(self.fss_rate),
            KEY_FORM_TEMPLATES_DIR: self.form_templates_dir or "",
        }
