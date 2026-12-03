"""Allowlisted diagnostics without config entries, identifiers or API bodies."""

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry,
) -> dict[str, Any]:
    """Never include credentials, card data, location data or raw responses."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is None:
        return {"loaded": False}
    return {
        "loaded": True,
        "last_update_success": coordinator.last_update_success,
        "optional_resources": {
            name: {
                "status": coordinator.optional_status[name],
                "last_successful_update": (
                    coordinator.optional_updated[name].isoformat()
                    if name in coordinator.optional_updated else None
                ),
            }
            for name in ("tariff", "history", "details")
        },
        "history_records_examined": coordinator.history_records,
        "history_total": coordinator.history_total,
    }
