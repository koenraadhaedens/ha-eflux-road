"""Verify the remote session reason has a stable optional attribute."""
from types import SimpleNamespace

import pytest

from custom_components.eflux_road.const import CONF_EVSE_ID
from custom_components.eflux_road.models import SessionData, TariffData
from custom_components.eflux_road.sensor import (
    EFluxResourceSensor, EFluxSensor, RESOURCE_SENSORS, SENSORS,
)


@pytest.mark.parametrize("reason", [None, "REJECTED_BY_CPO"])
async def test_cancelled_reason_is_present_when_unknown_and_when_reported(hass, reason):
    coordinator = SimpleNamespace(data={"remote_reason": reason})
    entry = SimpleNamespace(entry_id="test", options={}, data={CONF_EVSE_ID: "test-evse"})
    description = next(item for item in SENSORS if item.key == "remote")
    sensor = EFluxSensor(coordinator, entry, description)
    assert sensor.extra_state_attributes == {"cancelled_reason": reason}


@pytest.mark.parametrize(
    ("key", "value", "unit"),
    [
        ("current_session_card", "\u2022" * 4 + "1234", None),
        ("current_energy_tariff", 0.55, "EUR/kWh"),
        ("start_tariff", 0, "EUR"),
        ("time_tariff", 0, "EUR/h"),
        ("last_session_cost", 6.765, "EUR"),
        ("current_session_duration", 3600, "s"),
        ("current_session_duration_formatted", "01:00:00", None),
        ("last_session_duration", 3600, "s"),
        ("last_session_duration_formatted", "01:00:00", None),
    ],
)
async def test_resource_units_and_values_are_not_combined(hass, key, value, unit):
    session = SessionData.from_api({
        "kwh": 12.3, "currency": "EUR", "totalCost": 6.765, "totalPrice": 9,
        "durationSeconds": 3600, "startedAt": "2026-12-01T10:00:00Z",
        "rawRecord": {"tokenVisualNumber": "EMPLOYER-CARD-1234"},
    })
    coordinator = SimpleNamespace(
        data={}, last_session=session, current_session=session,
        tariff=TariffData.from_api({
            "currency": "EUR", "enableEnergyMarketTracking": False,
            "pricePerKwh": 0.55, "pricePerSession": 0, "pricePerHour": 0,
            "surchargePerKwh": 0.1,
        }),
        optional_status={"history": "ok", "tariff": "ok", "details": "ok"},
        optional_updated={}, history_records=1, history_total=1,
    )
    entry = SimpleNamespace(
        entry_id="test", unique_id="evse", options={}, data={CONF_EVSE_ID: "evse"},
    )
    description = next(item for item in RESOURCE_SENSORS if item.key == key)
    sensor = EFluxResourceSensor(coordinator, entry, description)
    assert sensor.native_value == value
    assert sensor.native_unit_of_measurement == unit
    assert sensor.extra_state_attributes["stale"] is False
    if key == "last_session_cost":
        assert sensor.extra_state_attributes["cost_source"] == "totalCost"
        assert sensor.extra_state_attributes["totalPrice"] == 9


async def test_cost_without_currency_and_missing_timestamp_stay_unknown(hass):
    coordinator = SimpleNamespace(
        data={}, last_session=SessionData.from_api({"totalCost": 5}),
    )
    entry = SimpleNamespace(
        entry_id="test", unique_id="evse", options={}, data={CONF_EVSE_ID: "evse"},
    )
    for key in ("last_session_cost", "last_session_start"):
        description = next(item for item in RESOURCE_SENSORS if item.key == key)
        assert EFluxResourceSensor(coordinator, entry, description).native_value is None
