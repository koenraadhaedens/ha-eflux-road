"""Normalize captured session and tariff fields without retaining personal data."""

from dataclasses import dataclass, field
from datetime import datetime
import math
import re
from typing import Any


def number(value: Any, *, nonnegative: bool = False) -> float | None:
    """Accept finite API numbers, including numeric JSON strings."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        result = float(value)
    except (ValueError, OverflowError):
        return None
    return result if math.isfinite(result) and (not nonnegative or result >= 0) else None


def timestamp(value: Any) -> datetime | None:
    """Return only timezone-aware timestamps."""
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return result if result.tzinfo is not None else None


def currency(value: Any) -> str | None:
    """Keep only an API-provided ISO-style currency code."""
    return value if isinstance(value, str) and re.fullmatch(r"[A-Z]{3}", value) else None


@dataclass(frozen=True)
class SessionData:
    """Allowlisted session values; raw identifiers are never retained."""

    energy: float | None
    started: datetime | None
    ended: datetime | None
    duration: float | None
    cost: float | None
    currency: str | None
    status: str | None
    attributes: dict[str, Any] = field(default_factory=dict)
    card: str | None = None

    @property
    def formatted_duration(self) -> str | None:
        """Format completed seconds without wrapping durations at 24 hours."""
        if self.duration is None:
            return None
        hours, remainder = divmod(int(self.duration), 3600)
        minutes, seconds = divmod(remainder, 60)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> "SessionData":
        attributes: dict[str, Any] = {"cost_source": "totalCost", "vat_included": "not_specified"}
        for key in (
            "energyCosts", "timeCosts", "startCosts", "idleCosts", "totalPrice",
            "externalCalculatedPrice", "externalCalculatedPriceIncVat", "reimbursementAmount",
        ):
            value = number(data.get(key))
            if value is not None:
                attributes[key] = value
        vat = data.get("vatInfo")
        if isinstance(vat, dict):
            percentage = number(vat.get("vatPercentage"), nonnegative=True)
            if percentage is not None:
                attributes["vat_percentage"] = percentage
        fx = data.get("priceWithFX")
        if isinstance(fx, dict):
            original_currency = currency(fx.get("originalCurrency"))
            if original_currency:
                attributes["fx_original_currency"] = original_currency
            for key in ("originalAmount", "targetAmount", "originalAmountWithVAT", "targetAmountWithVAT"):
                value = number(fx.get(key))
                if value is not None:
                    attributes[f"fx_{key}"] = value
        raw_status = data.get("status")
        state = raw_status.upper() if isinstance(raw_status, str) else None
        if state is not None and state not in {
            "ACTIVE", "PENDING", "CONGESTED", "IDLING", "RESERVATION", "STARTED",
            "COMPLETED", "CANCELLED", "FAILED", "REJECTED", "EXPIRED", "ERROR",
        }:
            state = "UNKNOWN"
        raw_record = data.get("rawRecord")
        visual_number = raw_record.get("tokenVisualNumber") if isinstance(raw_record, dict) else None
        visual_number = visual_number.strip() if isinstance(visual_number, str) else ""
        card = "\u2022" * 4 + visual_number[-4:] if len(visual_number) > 4 else None
        return cls(
            energy=number(data.get("kwh"), nonnegative=True),
            started=timestamp(data.get("startedAt")),
            ended=timestamp(data.get("endedAt")),
            duration=number(data.get("durationSeconds"), nonnegative=True),
            cost=number(data.get("totalCost")),
            currency=currency(data.get("currency")),
            status=state,
            attributes=attributes,
            card=card,
        )


@dataclass(frozen=True)
class TariffData:
    """Separate base energy, session and hourly prices; never infer VAT."""

    energy: float | None
    start: float | None
    time: float | None
    currency: str | None
    attributes: dict[str, Any]

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> "TariffData":
        tracking = data.get("enableEnergyMarketTracking")
        attributes: dict[str, Any] = {"vat_included": "not_specified"}
        if isinstance(tracking, bool):
            attributes["energy_market_tracking"] = tracking
        surcharge = number(data.get("surchargePerKwh"))
        if surcharge is not None:
            attributes["surcharge_per_kwh"] = surcharge
        # A configured base price does not establish a current market price.
        return cls(
            energy=number(data.get("pricePerKwh")) if tracking is False else None,
            start=number(data.get("pricePerSession")),
            time=number(data.get("pricePerHour")),
            currency=currency(data.get("currency")),
            attributes=attributes,
        )
