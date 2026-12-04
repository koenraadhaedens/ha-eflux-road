"""Status sensors for E-Flux by Road."""

from dataclasses import dataclass
from datetime import datetime
import math

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy, UnitOfPower, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_EVSE_ID, DOMAIN

SENSORS = (
    SensorEntityDescription(key="connector", name="Connectorstatus", icon="mdi:ev-station"),
    SensorEntityDescription(key="active", name="Actieve sessies", icon="mdi:ev-plug-type2"),
    SensorEntityDescription(key="remote", name="Laatste startstatus", icon="mdi:car-electric"),
    SensorEntityDescription(key="remote_connector", name="Laatste sessiestatus gekozen laadpunt", icon="mdi:ev-station"),
    SensorEntityDescription(key="remote_connector_raw", name="Startstatus gekozen laadpunt volgens E-Flux", icon="mdi:cloud-outline"),
    SensorEntityDescription(key="last_successful_update", name="E-Flux succesvol bijgewerkt", device_class=SensorDeviceClass.TIMESTAMP),
    SensorEntityDescription(key="last_start", name="Laatste startverzoek", icon="mdi:history"),
    SensorEntityDescription(key="session_energy", name="Energie huidige sessie", device_class=SensorDeviceClass.ENERGY,
                            native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR),
    SensorEntityDescription(key="session_started", name="Sessie gestart", device_class=SensorDeviceClass.TIMESTAMP),
    SensorEntityDescription(key="charging_state", name="Laadstatus sessie", icon="mdi:ev-station"),
    SensorEntityDescription(key="card", name="Geselecteerde laadpas", icon="mdi:credit-card"),
    SensorEntityDescription(key="card_status", name="Status laadpas", icon="mdi:credit-card-check"),
    SensorEntityDescription(key="max_power", name="Maximaal laadvermogen", device_class=SensorDeviceClass.POWER,
                            native_unit_of_measurement=UnitOfPower.KILO_WATT),
)


@dataclass(frozen=True, kw_only=True)
class EFluxResourceSensorDescription(SensorEntityDescription):
    """Map a sensor to an allowlisted normalized resource value."""

    resource: str
    value_key: str


RESOURCE_SENSORS = (
    EFluxResourceSensorDescription(
        key="current_session_card", translation_key="current_session_card",
        resource="current_session", value_key="card", icon="mdi:credit-card-outline",
    ),
    EFluxResourceSensorDescription(
        key="current_session_duration", translation_key="current_session_duration",
        resource="current_session", value_key="duration", device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS, suggested_display_precision=0,
    ),
    EFluxResourceSensorDescription(
        key="current_session_duration_formatted", translation_key="current_session_duration_formatted",
        resource="current_session", value_key="formatted_duration", icon="mdi:timer-outline",
    ),
    EFluxResourceSensorDescription(
        key="current_session_cost", translation_key="current_session_cost",
        resource="current_session", value_key="cost", device_class=SensorDeviceClass.MONETARY,
        suggested_display_precision=2,
    ),
    EFluxResourceSensorDescription(
        key="last_session_energy", translation_key="last_session_energy",
        resource="last_session", value_key="energy", device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR, suggested_display_precision=3,
    ),
    EFluxResourceSensorDescription(
        key="last_session_start", translation_key="last_session_start",
        resource="last_session", value_key="started", device_class=SensorDeviceClass.TIMESTAMP,
    ),
    EFluxResourceSensorDescription(
        key="last_session_end", translation_key="last_session_end",
        resource="last_session", value_key="ended", device_class=SensorDeviceClass.TIMESTAMP,
    ),
    EFluxResourceSensorDescription(
        key="last_session_duration", translation_key="last_session_duration",
        resource="last_session", value_key="duration", device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS, suggested_display_precision=0,
    ),
    EFluxResourceSensorDescription(
        key="last_session_duration_formatted", translation_key="last_session_duration_formatted",
        resource="last_session", value_key="formatted_duration", icon="mdi:timer-outline",
    ),
    EFluxResourceSensorDescription(
        key="last_session_cost", translation_key="last_session_cost",
        resource="last_session", value_key="cost", device_class=SensorDeviceClass.MONETARY,
        suggested_display_precision=2,
    ),
    EFluxResourceSensorDescription(
        key="last_session_status", translation_key="last_session_status",
        resource="last_session", value_key="status", icon="mdi:ev-station",
    ),
    EFluxResourceSensorDescription(
        key="current_energy_tariff", translation_key="current_energy_tariff",
        resource="tariff", value_key="energy", suggested_display_precision=4,
        icon="mdi:currency-eur",
    ),
    EFluxResourceSensorDescription(
        key="start_tariff", translation_key="start_tariff", resource="tariff",
        value_key="start", device_class=SensorDeviceClass.MONETARY, suggested_display_precision=2,
    ),
    EFluxResourceSensorDescription(
        key="time_tariff", translation_key="time_tariff", resource="tariff",
        value_key="time", suggested_display_precision=4, icon="mdi:timer-outline",
    ),
)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([
        *(EFluxSensor(coordinator, entry, description) for description in SENSORS),
        *(EFluxResourceSensor(coordinator, entry, description) for description in RESOURCE_SENSORS),
    ])


class EFluxSensor(CoordinatorEntity, SensorEntity):
    """A status value from the E-Flux account."""

    _attr_has_entity_name = True

    def __init__(self, coordinator, entry, description):
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.options.get(CONF_EVSE_ID, entry.data[CONF_EVSE_ID]))},
            name="E-Flux laadpaal",
            manufacturer="E-Flux by Road",
        )

    @property
    def native_value(self):
        value = (self.coordinator.data or {}).get(self.entity_description.key)
        if self.entity_description.key in {"session_energy", "max_power"}:
            return value if (isinstance(value, (int, float)) and not isinstance(value, bool)
                             and math.isfinite(value) and value >= 0) else None
        if self.entity_description.key in {"session_started", "last_successful_update"}:
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                return parsed if parsed.tzinfo is not None else None
            except (ValueError, AttributeError):
                return None
        return value

    @property
    def extra_state_attributes(self):
        if self.entity_description.key == "connector":
            return {key: (self.coordinator.data or {}).get(key) for key in
                    ("location_name", "location_address", "location_city")}
        if self.entity_description.key == "remote":
            reason = (self.coordinator.data or {}).get("remote_reason")
            return {"cancelled_reason": reason}
        return None


class EFluxResourceSensor(EFluxSensor):
    """Expose optional data without depending on optional request success."""

    entity_description: EFluxResourceSensorDescription

    def __init__(self, coordinator, entry, description):
        super().__init__(coordinator, entry, description)
        self._attr_unique_id = f"{entry.unique_id or entry.data[CONF_EVSE_ID]}_{description.key}"

    @property
    def native_value(self):
        resource = getattr(self.coordinator, self.entity_description.resource)
        if resource is None:
            return None
        if self.entity_description.resource == "tariff" or self.entity_description.value_key == "cost":
            if resource.currency is None:
                return None
        return getattr(resource, self.entity_description.value_key)

    @property
    def native_unit_of_measurement(self):
        description = self.entity_description
        resource = getattr(self.coordinator, description.resource)
        if description.resource == "tariff" or description.value_key == "cost":
            unit = resource.currency if resource else None
            if unit and description.resource == "tariff":
                if description.value_key == "energy":
                    return f"{unit}/{UnitOfEnergy.KILO_WATT_HOUR}"
                if description.value_key == "time":
                    return f"{unit}/{UnitOfTime.HOURS}"
            return unit
        return description.native_unit_of_measurement

    @property
    def extra_state_attributes(self):
        resource_name = self.entity_description.resource
        resource = getattr(self.coordinator, resource_name)
        name = {"current_session": "details", "last_session": "history", "tariff": "tariff"}[resource_name]
        state = self.coordinator.optional_status[name]
        updated = self.coordinator.optional_updated.get(name)
        attributes = {
            "resource_status": state,
            "last_successful_update": updated.isoformat() if updated else None,
            "stale": state not in {"ok", "empty", "no_active_session"},
        }
        if resource and (resource_name == "tariff" or self.entity_description.value_key == "cost"):
            attributes.update(resource.attributes)
        if self.entity_description.key == "last_session_status":
            attributes.update(
                history_records_examined=self.coordinator.history_records,
                history_total=self.coordinator.history_total,
            )
        return attributes
