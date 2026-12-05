"""Coordinator and safe start handling for an E-Flux charger."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import EFluxAuthError, EFluxClient, EFluxError, EFluxRequestError, session_claims
from .const import (
    CONF_CARD_ID, CONF_CONNECTOR_ID, CONF_EVSE_ID, CONF_EVSE_UID, CONF_LOCATION_ID,
    CONF_DEVICE_TOKEN, CONF_SCAN_INTERVAL, CONF_SESSION_TOKEN, DEFAULT_SCAN_INTERVAL, DOMAIN,
)
from .models import SessionData, TariffData, number, timestamp

TERMINAL = {"COMPLETED", "CANCELLED", "FAILED", "REJECTED", "EXPIRED"}
FAILURE = {"CANCELLED", "FAILED", "REJECTED", "EXPIRED"}
SUCCESS = {"ACTIVE", "STARTED", "COMPLETED"}
# A start request without any new record at Road after this many seconds
# never reached the charger. It must not block later starts forever.
PENDING_TIMEOUT = 120


def objects(value: Any, depth: int = 0) -> list[dict]:
    """Find nested response objects without exposing their contents."""
    if depth > 8:
        return []
    if isinstance(value, list):
        return [found for child in value for found in objects(child, depth + 1)]
    if isinstance(value, dict):
        return [value] + [found for child in value.values() for found in objects(child, depth + 1)]
    return []


def find_card(data: Any, identifier: str) -> dict:
    """Require one active, internally consistent card and token."""
    matches = [
        item for item in objects(data)
        if isinstance(item.get("tokenId"), str)
        and isinstance(item.get("token"), dict)
        and item["token"].get("id") == item["tokenId"]
        and str(item.get("status", "")).upper() == "ACTIVE"
        and any(
            identifier in (child.get("customId"), child.get("visualNumber"), child.get("cardNumber"))
            for child in objects(item)
        )
    ]
    if len(matches) != 1:
        raise EFluxError("The configured active charge card was not uniquely identified")
    return matches[0]


def status(item: dict) -> str:
    """Get a normalized status."""
    return str(item.get("status", "")).upper()


def terminal(item: dict) -> bool:
    """A record is finished when Road says so, or when its own transaction is.

    Road sets ERROR on a remote request after a stop on an already finished
    transaction. Without a live embedded session that request is over.
    """
    if status(item) in TERMINAL:
        return True
    if status(item) != "ERROR":
        return False
    session = item.get("activeSession")
    return not isinstance(session, dict) or status(session) in TERMINAL


def unresolved_sessions(items: list[dict], remote: bool = False) -> list[dict]:
    """Filter locally: Road may return completed records despite its filter.

    Unknown/missing statuses remain blocking rather than being treated as safe.
    Only start requests (remote) may count a closed ERROR record as finished;
    a charging session with any non-terminal status always blocks.
    """
    if not all(isinstance(item, dict) for item in items):
        raise EFluxError("Unexpected session record")
    if remote:
        return [item for item in items if not terminal(item)]
    return [item for item in items if status(item) not in TERMINAL]


def new_requests(remote: list, baseline: Any, config: dict) -> list[dict] | None:
    """Start records for this connector that were not known before a start.

    None means the baseline is missing, so nothing can be concluded.
    """
    if not isinstance(baseline, list):
        return None
    return [
        item for item in remote
        if isinstance(item, dict) and item.get("id")
        and str(item["id"]) not in baseline
        and str(item.get("connectorId")) == config[CONF_CONNECTOR_ID]
        and item.get("evseId") in (config[CONF_EVSE_ID], config[CONF_EVSE_UID])
    ]


def remote_for_connector(item: dict, config: dict) -> bool:
    """Only match an explicitly identified connector and EVSE."""
    return (str(item.get("connectorId")) == config[CONF_CONNECTOR_ID]
            and item.get("evseId") in (config[CONF_EVSE_ID], config[CONF_EVSE_UID])
            and (not item.get("locationId") or item["locationId"] == config[CONF_LOCATION_ID]))


def controller_for_connector(controller: dict, config: dict) -> bool:
    """Require one explicit connector link, not a repeated connector number."""
    items = controller.get("connectors")
    return isinstance(items, list) and sum(
        1 for item in items
        if isinstance(item, dict)
        and not isinstance(item.get("connectorId"), bool)
        and str(item.get("connectorId")) == config[CONF_CONNECTOR_ID]
        and item.get("evseId") == config[CONF_EVSE_ID]
        and item.get("_id") in (None, config[CONF_EVSE_UID])
    ) == 1


def selected_controller(controllers: Any, config: dict) -> dict | None:
    """Identify a controller only from a complete, unambiguous account overview."""
    if (not isinstance(controllers, list) or len(controllers) >= 100
            or not all(isinstance(item, dict) for item in controllers)):
        raise EFluxError("Cannot verify complete account controller mapping")
    matches = [
        item for item in controllers
        if isinstance(item.get("id"), str) and item["id"]
        and isinstance(item.get("locationId"), str) and item["locationId"]
        and controller_for_connector(item, config)
    ]
    return matches[0] if len(matches) == 1 else None


def remote_has_completed_session(item: dict, config: dict) -> bool:
    """Recognise a stale ACTIVE request only with its own completed transaction.

    Road can retain ACTIVE on a remote request after the embedded transaction
    becomes COMPLETED. Require both session IDs and the selected connector;
    timestamps, zero watts and an empty account overview alone are not proof.
    """
    session = item.get("activeSession")
    session_id = item.get("activeSessionId")
    return (
        status(item) == "ACTIVE"
        and remote_for_connector(item, config)
        and isinstance(session, dict)
        and status(session) == "COMPLETED"
        and isinstance(session_id, str)
        and bool(session_id)
        and session.get("id") == session_id
    )


def selected_live_session(remote: list[dict], active: list[dict], config: dict):
    """Use only a unique remote session at this connector and its linked telemetry."""
    matched = [item for item in remote if isinstance(item, dict)
               and status(item) == "ACTIVE" and item.get("id") and remote_for_connector(item, config)
               and not remote_has_completed_session(item, config)]
    if len(matched) != 1:
        return None, None
    remote_item = matched[0]
    embedded = remote_item.get("activeSession")
    linked = [item for item in active if item.get("remoteSessionId") == remote_item["id"]]
    if isinstance(embedded, dict):
        return remote_item, embedded
    return remote_item, linked[0] if len(linked) == 1 else None


def jwt_expiry(token: str) -> float:
    """Read a session's expiration without exposing its contents."""
    return number(session_claims(token).get("exp"), nonnegative=True) or 0


class EFluxCoordinator(DataUpdateCoordinator):
    """Track E-Flux status and serialize session start requests."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: EFluxClient) -> None:
        self.config = {**entry.data, **entry.options}
        super().__init__(
            hass, logger=logging.getLogger(__name__),
            name="E-Flux by Road", update_interval=timedelta(
                seconds=self.config.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
            ),
        )
        self.entry = entry
        self.client = client
        self._lock = asyncio.Lock()
        self._refresh_lock = asyncio.Lock()
        self._start_lock = asyncio.Lock()
        self.last_start = "Geen start aangevraagd"
        self._last_resolution = None
        self.current_session: SessionData | None = None
        self.last_session: SessionData | None = None
        self.tariff: TariffData | None = None
        self.optional_status = {"tariff": "not_loaded", "history": "not_loaded", "details": "no_active_session"}
        self.optional_updated: dict[str, datetime] = {}
        self._optional_due = {"tariff": 0.0, "history": 0.0, "details": 0.0}
        self._optional_limited_until = {"tariff": 0.0, "history": 0.0, "details": 0.0}
        self._controller_id: str | None = None
        self._cpo_location_id: str = self.config[CONF_LOCATION_ID]
        self._cpo_live: dict | None = None
        self._detail_id: str | None = None
        self.history_records = 0
        self.history_total = 0

    async def ensure_session(self) -> None:
        """Refresh a paired session before it can affect an automation."""
        if not self.client.token:
            raise EFluxAuthError("Missing session")
        expiry = jwt_expiry(self.client.token)
        if not expiry:
            raise EFluxAuthError("Invalid session")
        refresh_needed = (
            getattr(self.client, "refresh_requested", False)
            or expiry - time.time() < 900
        )
        if not refresh_needed:
            return
        if not getattr(self.client, "device_token", None):
            raise EFluxAuthError("E-Flux-sessie moet opnieuw worden gekoppeld")
        # A polling update and a manual start can arrive together. Exactly one
        # caller may rotate the pair, and the complete new pair is stored in
        # the config entry only after Road accepted it.
        async with self._refresh_lock:
            current_expiry = jwt_expiry(self.client.token)
            if not current_expiry:
                raise EFluxAuthError("Invalid renewed session")
            if (not getattr(self.client, "refresh_requested", False)
                    and current_expiry - time.time() >= 900):
                return
            token, device_token = await self.client.refresh()
            self.hass.config_entries.async_update_entry(
                self.entry,
                data={
                    **self.entry.data,
                    CONF_SESSION_TOKEN: token,
                    CONF_DEVICE_TOKEN: device_token,
                },
            )

    async def _async_update_data(self) -> dict:
        try:
            await self.ensure_session()
            active, remote, locations = await asyncio.gather(
                self.client.async_get_active_sessions(),
                self.client.async_get_remote_sessions(),
                self.client.async_get_charge_points([self.config[CONF_LOCATION_ID]]),
            )
            await self.ensure_session()
            if not all(isinstance(value, list) for value in (active, remote, locations)):
                raise EFluxError("Unexpected session or location format")
            if len(active) >= 50:
                raise EFluxError("Session overview may be incomplete")
            active = unresolved_sessions(active)
            if not all(isinstance(item, dict) for item in locations):
                raise EFluxError("Unexpected location record")
            location = next((item for item in locations
                             if item.get("id") == self.config[CONF_LOCATION_ID]), None)
            evses = (location or {}).get("evses")
            if not isinstance(evses, list) or not all(isinstance(item, dict) for item in evses):
                raise EFluxError("Unexpected charging station format")
            evse = next((item for item in evses
                         if item.get("uid") == self.config[CONF_EVSE_UID]
                         and item.get("evse_id") == self.config[CONF_EVSE_ID]), None)
            if not evse:
                raise EFluxError("The configured charging station was not found")
            try:
                card_data = await self.client.async_get_cards()
                matched_cards = [item for item in objects(card_data)
                                 if isinstance(item.get("token"), dict)
                                 and self.config[CONF_CARD_ID] in (
                                     item["token"].get("customId"), item["token"].get("visualNumber"),
                                     item["token"].get("cardNumber"))]
                card_status = status(matched_cards[0]) if len(matched_cards) == 1 else None
            except EFluxAuthError:
                raise
            except EFluxError:
                card_status = None
            if not all(isinstance(item, dict) for item in remote):
                raise EFluxError("Unexpected remote session record")
            earliest = datetime.min.replace(tzinfo=timezone.utc)
            latest = max(
                remote, key=lambda item: timestamp(item.get("createdAt")) or earliest, default={},
            )
            selected = [item for item in remote if remote_for_connector(item, self.config)]
            latest_selected = max(
                selected, key=lambda item: timestamp(item.get("createdAt")) or earliest, default={},
            )
            selected_raw_status = status(latest_selected) or "UNKNOWN"
            selected_status = (
                "COMPLETED" if not active and latest_selected and (
                    remote_has_completed_session(latest_selected, self.config)
                    or (selected_raw_status == "ERROR" and terminal(latest_selected)))
                else selected_raw_status
            )
            remote_session, live = selected_live_session(remote, active, self.config)
            pending_stop = self.entry.data.get("pending_stop")
            stopped = next((item for item in remote if item.get("id") == pending_stop), None)
            if pending_stop and stopped and (
                terminal(stopped)
                or (not active and remote_has_completed_session(stopped, self.config))
            ):
                self.hass.config_entries.async_update_entry(
                    self.entry, data={k: v for k, v in self.entry.data.items() if k != "pending_stop"})
            pending_since = self.entry.data.get("pending_since")
            if pending_since:
                # A record must be new, uniquely identifiable and for this
                # connector. A timestamp alone cannot distinguish old requests.
                candidates = new_requests(
                    remote, self.entry.data.get("pending_known_ids"), self.config)
                if candidates and len(candidates) == 1:
                    candidate = candidates[0]
                    created_at = timestamp(candidate.get("createdAt"))
                    created = created_at.timestamp() if created_at else 0
                    candidate_status = status(candidate)
                    if candidate_status == "ERROR":
                        # With a session its status decides. Without one the
                        # request is over, but never a confirmed refusal.
                        session = candidate.get("activeSession")
                        candidate_status = status(session) if isinstance(session, dict) else "ERROR"
                    if created >= pending_since - 60 and (
                            candidate_status in FAILURE | SUCCESS
                            or (candidate_status == "ERROR" and terminal(candidate))):
                        self._last_resolution = candidate_status
                        # Keep the text in step with the outcome, also when the
                        # caller was cancelled and can no longer report it.
                        self.last_start = (
                            "E-Flux bevestigt het startverzoek" if candidate_status in SUCCESS
                            else f"Start niet gelukt volgens E-Flux ({candidate_status})")
                        self._clear_pending()
                elif (candidates == [] and not active
                      and time.time() - pending_since > PENDING_TIMEOUT):
                    # Road made no record for this connector, so the request
                    # never reached the charger. Unblock later starts.
                    self._last_resolution = "NO_RECORD"
                    self.last_start = "Geen sessie aangemaakt door E-Flux"
                    self.logger.warning("E-Flux startverzoek vervallen: geen nieuw record na %s s",
                                        PENDING_TIMEOUT)
                    self._clear_pending()
            await self._update_optional(location, live)
            if self._cpo_live is not None:
                selected_status = status(self._cpo_live)
            elif not latest_selected and self.last_session is not None:
                selected_status = self.last_session.status or "UNKNOWN"
            if live is None and self._cpo_live is not None:
                live = self._cpo_live
                if self.current_session is not None:
                    live = {
                        "kwh": self.current_session.energy,
                        "startedAt": (
                            self.current_session.started.isoformat()
                            if self.current_session.started else None
                        ),
                        "chargingState": self.current_session.status,
                    }
            return {
                "connector": status(evse) or "UNKNOWN",
                "active": max(len(active), int(self._cpo_live is not None)),
                "remote": status(latest) or "UNKNOWN",
                "remote_connector": selected_status,
                "remote_connector_raw": selected_raw_status,
                "last_successful_update": datetime.now(timezone.utc).isoformat(),
                "remote_reason": latest.get("cancelledReason"),
                "last_start": self.last_start,
                "session_energy": (live or {}).get("kwh"),
                "session_started": (live or {}).get("startedAt"),
                "charging_state": (live or {}).get("chargingState"),
                "card": "••••" + self.config[CONF_CARD_ID][-4:],
                "card_status": card_status,
                "max_power": evse.get("maxPower"),
                "location_name": location.get("name"),
                "location_address": location.get("address"),
                "location_city": location.get("city"),
            }
        except EFluxAuthError as err:
            raise ConfigEntryAuthFailed from err
        except EFluxError as err:
            raise UpdateFailed(str(err)) from err

    async def _optional_read(
        self, name: str, update: Callable[[], Awaitable[str]], interval: int,
    ) -> None:
        """Contain optional failures without making connector entities unavailable."""
        if time.monotonic() < max(self._optional_due[name], self._optional_limited_until[name]):
            return
        delay = interval
        try:
            result = await update()
            await self.ensure_session()
        except EFluxAuthError:
            raise
        except EFluxRequestError as err:
            result = f"http_{err.status}"
            if err.status in (403, 404):
                delay = max(delay, 3600)
            if err.status == 429 and err.retry_after is not None:
                delay = max(delay, err.retry_after)
            if err.status == 429:
                self._optional_limited_until[name] = time.monotonic() + delay
        except EFluxError:
            result = "invalid_or_unavailable"
        else:
            if result in {"ok", "empty"}:
                self.optional_updated[name] = datetime.now(timezone.utc)
        if result not in {"ok", "empty"} and result != self.optional_status[name]:
            self.logger.warning("E-Flux optional %s: %s", name, result)
        self.optional_status[name] = result
        self._optional_due[name] = time.monotonic() + delay

    async def _update_optional(self, location: dict, live: dict | None) -> None:
        evses = location.get("evses", [])
        evse = next((item for item in evses
                     if item.get("uid") == self.config[CONF_EVSE_UID]
                     and item.get("evse_id") == self.config[CONF_EVSE_ID]), {})
        connectors = evse.get("connectors")
        mapped_connector = isinstance(connectors, list) and any(
            isinstance(item, dict) and not isinstance(item.get("id"), bool)
            and str(item.get("id")) == self.config[CONF_CONNECTOR_ID]
            for item in connectors
        )
        mapped_id = evse.get("evseControllerId")
        mapped_id = mapped_id if isinstance(mapped_id, str) and mapped_id and mapped_connector else None

        def set_controller(controller_id: str | None) -> None:
            if controller_id != self._controller_id:
                self.last_session = None
                self._cpo_live = None
                self._optional_due["history"] = 0
                self.optional_updated.pop("history", None)
            self._controller_id = controller_id

        if mapped_id:
            set_controller(mapped_id)

        async def update_tariff() -> str:
            try:
                controllers = await self.client.async_get_tariff(self._cpo_location_id)
            except EFluxRequestError as err:
                if err.status != 404:
                    raise
                # The public map returns Road Hub IDs, not CPO resource IDs.
                # Resolve only through the account controller's own connector.
                candidate = selected_controller(
                    await self.client.async_get_controllers(), self.config,
                )
                if candidate is None:
                    raise
                set_controller(candidate["id"])
                if candidate["locationId"] == self._cpo_location_id:
                    raise
                self._cpo_location_id = candidate["locationId"]
                self.last_session = None
                self._cpo_live = None
                self._optional_due["history"] = 0
                self.optional_updated.pop("history", None)
                controllers = await self.client.async_get_tariff(self._cpo_location_id)
            matches = [
                item for item in controllers
                if item.get("locationId") in (None, self._cpo_location_id)
                and (
                    controller_for_connector(item, self.config)
                    and (self._cpo_location_id == self.config[CONF_LOCATION_ID]
                         or item.get("id") == self._controller_id)
                ) or (
                    mapped_id and item.get("id") == mapped_id
                    and item.get("locationId") in (None, self._cpo_location_id)
                    and item.get("evseId") in (None, self.config[CONF_EVSE_ID])
                ) or (
                    not mapped_id and item.get("locationId") == self._cpo_location_id
                    and item.get("evseId") == self.config[CONF_EVSE_ID]
                )
            ]
            # Preserve the older singleton mapping only when no explicit
            # relationship is present; never override a conflicting ID.
            if (not matches and not mapped_id and len(controllers) == len(evses) == 1
                    and not controllers[0].get("locationId") and not controllers[0].get("evseId")):
                matches = controllers
            controller = matches[0] if len(matches) == 1 else None
            controller_id = (controller or {}).get("id")
            if not isinstance(controller_id, str) or not controller_id:
                if not mapped_id:
                    set_controller(None)
                self.tariff = None
                return "ambiguous_controller" if controllers else "empty"
            if not mapped_connector:
                set_controller(None)
                self.tariff = None
                return "unmapped_connector"
            set_controller(controller_id)
            settings = controller.get("costSettings")
            if settings is None:
                self.tariff = None
                return "empty"
            if not isinstance(settings, list) or not all(isinstance(item, dict) for item in settings):
                raise EFluxError("Unexpected controller cost settings")
            matches = [
                item for item in settings
                if not isinstance(item.get("connectorId"), bool)
                and str(item.get("connectorId")) == self.config[CONF_CONNECTOR_ID]
            ]
            self.tariff = TariffData.from_api(matches[0]) if len(matches) == 1 else None
            return "ok" if self.tariff else "unmapped_connector"

        await self._optional_read("tariff", update_tariff, 900)

        async def update_history() -> str:
            if self._controller_id is None:
                self.last_session = None
                self._cpo_live = None
                return "unmapped_controller"
            skip = 0
            newest_seen = False
            cpo_live = None
            for _ in range(5):
                page = await self.client.async_get_session_history(
                    self._cpo_location_id, skip=skip,
                )
                self.history_total = page.total
                self.history_records = skip + len(page.records)
                for item in page.records:
                    if (item.get("locationId") == self._cpo_location_id
                            and item.get("evseControllerId") == self._controller_id
                            and not isinstance(item.get("connectorId"), bool)
                            and str(item.get("connectorId")) == self.config[CONF_CONNECTOR_ID]):
                        if not newest_seen:
                            newest_seen = True
                            if (status(item) == "ACTIVE" and item.get("endedAt") is None
                                    and isinstance(item.get("id"), str) and item["id"]):
                                cpo_live = {key: item.get(key) for key in (
                                    "id", "kwh", "startedAt", "status",
                                )}
                                cpo_live["chargingState"] = status(item)
                        if timestamp(item.get("endedAt")) is not None or status(item) in TERMINAL:
                            self.last_session = SessionData.from_api(item)
                            self._cpo_live = cpo_live
                            return "ok"
                skip += len(page.records)
                if skip >= page.total:
                    self.last_session = None
                    self._cpo_live = cpo_live
                    return "empty"
            raise EFluxError("No matching session in bounded history")

        async def update_details() -> str:
            if self._detail_id is None:
                return "empty"
            data = await self.client.async_get_session_details(self._detail_id)
            parsed = SessionData.from_api(data)
            self.current_session = None if parsed.ended is not None or parsed.status in TERMINAL else parsed
            if self.current_session is None and self._cpo_live is not None:
                self._cpo_live = None
                self._optional_due["history"] = 0
            return "ok"

        await self._optional_read("history", update_history, 60 if live is None else 300)
        live = live or self._cpo_live
        session_id = (live or {}).get("id")
        session_id = session_id if isinstance(session_id, str) and session_id else None
        if session_id != self._detail_id:
            if self._detail_id is not None:
                self._optional_due["history"] = 0
            self.current_session = None
            self._detail_id = session_id
            self._optional_due["details"] = 0
            self.optional_updated.pop("details", None)
        if session_id:
            await self._optional_read("details", update_details, 60)
        else:
            self.current_session = None
            self.optional_status["details"] = "no_active_session"

    def _clear_pending(self) -> None:
        """Forget a start request once its outcome is known."""
        self.hass.config_entries.async_update_entry(
            self.entry, data={key: value for key, value in self.entry.data.items()
                              if key not in {"pending_since", "pending_known_ids"}},
        )

    async def _rejected_without_record(self) -> bool:
        """After a 4xx, unblock only when Road shows no new record."""
        if not self.entry.data.get("pending_since"):
            return True
        try:
            remote = await self.client.async_get_remote_sessions()
        except EFluxError:
            return False
        if not isinstance(remote, list):
            return False
        if new_requests(remote, self.entry.data.get("pending_known_ids"), self.config) != []:
            return False
        self._clear_pending()
        return True

    async def _close_stale(self, stale: list[dict], history: list) -> list:
        """Stop remote requests whose own transaction already completed.

        Road leaves such a request ACTIVE, seen after a session without
        delivered energy, and refuses a new start meanwhile (HTTP 412). A stop
        on it answers HTTP 500 but moves the request out of ACTIVE.
        """
        stale_ids = {str(item["id"]) for item in stale}
        for item in stale:
            try:
                await self.client.async_stop_session(str(item["id"]))
            except EFluxRequestError:
                pass
        self.logger.info("E-Flux: %s verweesd startverzoek afgesloten voor nieuwe start", len(stale))
        for _ in range(4):
            await asyncio.sleep(2.5)
            refreshed = await self.client.async_get_remote_sessions()
            if not isinstance(refreshed, list) or not all(
                    isinstance(item, dict) and item.get("id") for item in refreshed):
                raise EFluxError("Cannot identify existing start requests")
            history = refreshed
            if not any(str(item["id"]) in stale_ids and status(item) == "ACTIVE"
                       for item in history):
                break
        return history

    async def start_once(self) -> None:
        """Request exactly one start. Never repeat after an uncertain outcome."""
        await self.ensure_session()
        async with self._lock:
            pending_since = self.entry.data.get("pending_since")
            if pending_since or self.entry.data.get("pending_stop"):
                raise HomeAssistantError("A previous start must be resolved before retrying")
            sent = False
            try:
                cards, active, history, locations = await asyncio.gather(
                    self.client.async_get_cards(),
                    self.client.async_get_active_sessions(),
                    self.client.async_get_remote_sessions(),
                    self.client.async_get_charge_points([self.config[CONF_LOCATION_ID]]),
                )
                await self.ensure_session()
                if not all(isinstance(value, list) for value in (active, history, locations)):
                    raise EFluxError("Cannot verify session state")
                if len(active) >= 50:
                    raise EFluxError("Session overview may be incomplete")
                if not all(isinstance(item, dict) and item.get("id") for item in history):
                    raise EFluxError("Cannot identify existing start requests")
                unresolved_history = [item for item in unresolved_sessions(history, remote=True)
                                      if not remote_has_completed_session(item, self.config)]
                if unresolved_sessions(active) or unresolved_history:
                    raise EFluxError("A session or start request is already active")
                card = find_card(cards, self.config[CONF_CARD_ID])
                location = next((item for item in locations
                                 if item.get("id") == self.config[CONF_LOCATION_ID]), None)
                evse = next((item for item in (location or {}).get("evses", [])
                             if item.get("uid") == self.config[CONF_EVSE_UID]
                             and item.get("evse_id") == self.config[CONF_EVSE_ID]), None)
                if not evse or not any(str(c.get("id")) == self.config[CONF_CONNECTOR_ID]
                                       for c in evse.get("connectors", [])):
                    raise EFluxError("Configured connector not found")
                if "REMOTE_START_STOP_CAPABLE" not in evse.get("capabilities", []):
                    raise EFluxError("Connector does not support remote starts")
                if status(evse) not in {"AVAILABLE", "PREPARING", "CHARGING", "OCCUPIED"}:
                    raise EFluxError("Connector is not ready")
                stale = [item for item in history
                         if remote_has_completed_session(item, self.config)
                         and not item.get("stopRequestedAt")]
                if stale:
                    history = await self._close_stale(stale, history)
                self.last_start = "Startverzoek verzonden"
                self._last_resolution = None
                self.hass.config_entries.async_update_entry(
                    self.entry, data={**self.entry.data, "pending_since": time.time(),
                                      "pending_known_ids": [str(item["id"]) for item in history]},
                )
                sent = True
                await self.client.async_start_session(
                    connector_id=self.config[CONF_CONNECTOR_ID],
                    evse_uid=self.config[CONF_EVSE_UID],
                    location_id=self.config[CONF_LOCATION_ID],
                    token_id=card["tokenId"],
                )
                self.last_start = "Startverzoek geaccepteerd"
            except EFluxRequestError as err:
                # Only the status code is kept: Road's error text stays private.
                if not sent:
                    self.last_start = f"E-Flux controle mislukt (HTTP {err.status})"
                elif 400 <= err.status < 500 and await self._rejected_without_record():
                    # Road refused outright and made no record: nothing started.
                    self._last_resolution = "REJECTED"
                    self.last_start = f"Geweigerd door E-Flux (HTTP {err.status})"
                else:
                    # A 500 can still create a remote-session record; do not resend.
                    self.last_start = f"Uitkomst controleren (HTTP {err.status})"
                self.logger.warning("E-Flux startverzoek: %s", self.last_start)
                raise HomeAssistantError(self.last_start) from err
            except EFluxError as err:
                if sent and isinstance(err, EFluxAuthError):
                    # Road refused the request itself, so nothing was started.
                    # A lasting block would also keep the session from being re-linked.
                    self._last_resolution = "REJECTED"
                    self._clear_pending()
                self.last_start = str(err)
                raise HomeAssistantError(self.last_start) from err
            finally:
                self.async_set_updated_data({**(self.data or {}), "last_start": self.last_start})

    async def stop_once(self) -> None:
        """Stop only one freshly identified active remote session; never retry blindly."""
        await self.ensure_session()
        async with self._lock:
            if self.entry.data.get("pending_stop"):
                raise HomeAssistantError("A previous stop request has not been resolved")
            if self.entry.data.get("pending_since") or self._start_lock.locked():
                raise HomeAssistantError("A start request is still being processed")
            try:
                remote = await self.client.async_get_remote_sessions()
                await self.ensure_session()
                if not isinstance(remote, list):
                    raise EFluxError("Cannot verify the current remote session")
                selected, _ = selected_live_session(remote, [], self.config)
                if not selected or selected.get("stopRequestedAt"):
                    raise EFluxError("No unique active remote session can be stopped")
                self.hass.config_entries.async_update_entry(
                    self.entry, data={**self.entry.data, "pending_stop": str(selected["id"])})
                await self.client.async_stop_session(str(selected["id"]))
            except EFluxError as err:
                raise HomeAssistantError("Stopverzoek mislukt of uitkomst onbekend; controleer E-Flux") from err

    async def unlock_connector_once(self) -> None:
        """Unlock only the freshly mapped connector, without retries or a stop."""
        if self._lock.locked() or self._start_lock.locked():
            raise HomeAssistantError("Er wordt al een laadpaalverzoek verwerkt")
        async with self._lock:
            if self.entry.data.get("pending_since") or self.entry.data.get("pending_stop"):
                raise HomeAssistantError("Los eerst het eerdere start- of stopverzoek op")
            sent = False
            try:
                await self.ensure_session()
                controller = selected_controller(
                    await self.client.async_get_controllers(), self.config,
                )
                if controller is None:
                    raise EFluxError("Selected connector has no unique account controller")
                details = await self.client.async_get_controller(controller["id"])
                if (details.get("locationId") != controller["locationId"]
                        or not controller_for_connector(details, self.config)):
                    raise EFluxError("Controller connector mapping changed")
                states = details.get("connectorStatus")
                if not isinstance(states, dict) or not all(
                    isinstance(item, dict) for item in states.values()
                ):
                    raise EFluxError("Unexpected controller connector status")
                matches = [
                    item for item in states.values()
                    if not isinstance(item.get("connectorId"), bool)
                    and str(item.get("connectorId")) == self.config[CONF_CONNECTOR_ID]
                ]
                if len(matches) != 1:
                    raise EFluxError("No unique OCPP connector mapping")
                connector_id = matches[0].get("ocppConnectorId")
                if (isinstance(connector_id, bool) or not isinstance(connector_id, (int, str))
                        or not str(connector_id).isascii() or not str(connector_id).isdigit()
                        or int(connector_id) <= 0):
                    raise EFluxError("Invalid OCPP connector identifier")
                evse_id = matches[0].get("ocppEvseId")
                if evse_id is not None and (
                    isinstance(evse_id, bool) or not isinstance(evse_id, int) or evse_id < 0
                ):
                    raise EFluxError("Invalid OCPP EVSE identifier")
                await self.ensure_session()
                sent = True
                await self.client.async_unlock_connector(
                    controller_id=controller["id"], ocpp_connector_id=str(connector_id),
                    ocpp_evse_id=evse_id,
                )
            except EFluxError as err:
                if sent:
                    raise HomeAssistantError(
                        "Ontgrendeling mislukt of uitkomst onbekend; controleer E-Flux voor je opnieuw probeert",
                    ) from err
                raise HomeAssistantError(f"Ontgrendelverzoek niet verstuurd: {err}") from err

    async def start_until_confirmed(self) -> None:
        """Retry only after Road confirms the previous attempt is terminal."""
        if self._start_lock.locked():
            raise HomeAssistantError("A start request is already being processed")
        async with self._start_lock:
            await self._start_with_retries()

    async def _start_with_retries(self) -> None:
        """Run a bounded sequence of individually verified start requests."""
        deadline = time.monotonic() + 150
        for attempt in range(3):
            try:
                await self.start_once()
            except HomeAssistantError:
                if not self.entry.data.get("pending_since"):
                    raise
            while time.monotonic() < deadline and self.entry.data.get("pending_since"):
                await asyncio.sleep(5)
                await self.async_request_refresh()
                if not self.last_update_success:
                    raise HomeAssistantError("The start result could not be checked safely")
            if self.entry.data.get("pending_since"):
                raise HomeAssistantError("The start outcome is unknown; retry is blocked")
            if self._last_resolution in SUCCESS:
                self.last_start = "E-Flux bevestigt het startverzoek"
                self.async_set_updated_data({**(self.data or {}), "last_start": self.last_start})
                return
            if self._last_resolution in {"NO_RECORD", "ERROR"}:
                # Nothing is running, but neither is a refusal confirmed: no retry.
                raise HomeAssistantError(self.last_start)
            if self._last_resolution not in FAILURE:
                raise HomeAssistantError("The start outcome is unknown; retry is blocked")
            if attempt < 2 and time.monotonic() < deadline:
                await asyncio.sleep(15)
            else:
                break
        raise HomeAssistantError("The charging session did not become active")
