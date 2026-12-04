"""Exercise the start decision against fake Home Assistant and Road responses."""

import asyncio
import base64
import importlib
import json
import sys
import time
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch


def module(name):
    value = types.ModuleType(name)
    sys.modules[name] = value
    return value


for name in ("homeassistant", "homeassistant.config_entries", "homeassistant.core",
             "homeassistant.exceptions", "homeassistant.helpers",
             "homeassistant.helpers.update_coordinator"):
    module(name)
sys.modules["homeassistant.config_entries"].ConfigEntry = object
sys.modules["homeassistant.core"].HomeAssistant = object
for name in ("ConfigEntryAuthFailed", "HomeAssistantError"):
    setattr(sys.modules["homeassistant.exceptions"], name, type(name, (Exception,), {}))


class Coordinator:
    def __init__(self, *args, **kwargs):
        self.hass = args[0]
        self.logger = kwargs["logger"]
        self.data = {}
        self.last_update_success = True

    def async_set_updated_data(self, data):
        self.data = data


update = sys.modules["homeassistant.helpers.update_coordinator"]
update.DataUpdateCoordinator = Coordinator
update.UpdateFailed = type("UpdateFailed", (Exception,), {})
package = module("eflux_road")
package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components" / "eflux_road")]
c = importlib.import_module("eflux_road.coordinator")


class Entry:
    def __init__(self):
        self.entry_id = "entry"
        self.data = {"evse_id": "station", "evse_uid": "uid", "connector_id": "1",
                     "location_id": "location", "card_identifier": "card"}
        self.options = {}


class Entries:
    def async_update_entry(self, entry, data):
        entry.data = data


class Road(c.EFluxClient):
    def __init__(self):
        self.active = [{"status": "COMPLETED"} for _ in range(9)]
        self.history = [{"id": "old", "status": "COMPLETED"}]
        self.starts = 0
        self.start_status = 500
        self.stops = []
        self.controllers = []
        self.sessions = []
        self.details = {}
        self.optional_calls = []
        self.optional_errors = {}
        self.evse_controller_id = None
        self.cpo_location_id = "location"
        self.discovery_controllers = []
        self.controller_details = {}
        self.unlocks = []
        self.unlock_error = None

    async def request(self, method, path, **kwargs):
        if path.startswith("/2/"):
            self.optional_calls.append(path)
            name = "tariff" if path.endswith("/evse-controllers/search") else (
                "history" if path.endswith("/sessions/search/fast") else "details"
            )
            if name in self.optional_errors:
                raise self.optional_errors[name]
            if name in {"tariff", "history"} and not path.startswith(
                f"/2/locations/cpo/{self.cpo_location_id}/"
            ):
                raise c.EFluxRequestError(404)
            if name == "details":
                return {"data": self.details}
            records = self.controllers if name == "tariff" else self.sessions
            skip = kwargs["payload"]["skip"]
            return {"data": records[skip:skip + 20], "meta": {
                "total": len(records), "limit": 20, "skip": skip,
            }}
        if path == "/1/cards/mine":
            return [{"status": "ACTIVE", "tokenId": "token", "token": {"id": "token", "visualNumber": "card"}}]
        if path == "/1/evse-controllers/mine":
            return self.discovery_controllers
        if path.startswith("/1/evse-controllers/") and path.endswith("/action"):
            self.unlocks.append((path, kwargs["payload"]))
            if self.unlock_error is not None:
                raise self.unlock_error
            return {"executionId": "execution"}
        if method == "GET" and path.startswith("/1/evse-controllers/"):
            return self.controller_details
        if path == "/1/active-sessions/mine":
            return self.active
        if path == "/1/remote-sessions/msp/mine":
            return self.history
        if path == "/1/map/locations":
            return [{"id": "location", "evses": [{"uid": "uid", "evse_id": "station",
                "evseControllerId": self.evse_controller_id,
                "status": "CHARGING", "capabilities": ["REMOTE_START_STOP_CAPABLE"],
                "connectors": [{"id": "1"}]}]}]
        if path == "/1/remote-sessions/msp":
            self.starts += 1
            raise c.EFluxRequestError(self.start_status)
        if path.endswith("/stop"):
            self.stops.append(path)
            # Road answers 500 for a finished transaction, yet closes the request.
            for item in self.history:
                session = item.get("activeSession") or {}
                if path == f"/1/remote-sessions/msp/{item['id']}/stop" and session.get("status") == "COMPLETED":
                    item.update(status="ERROR", stopRequestedAt="2026-11-10T20:25:52Z")
            raise c.EFluxRequestError(500)
        raise AssertionError(path)


class SafetyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.entry, self.road = Entry(), Road()
        self.coordinator = c.EFluxCoordinator(types.SimpleNamespace(config_entries=Entries()), self.entry, self.road)

        async def session():
            pass
        self.coordinator.ensure_session = session

        async def no_sleep(_seconds):
            pass
        sleeper = patch.object(c.asyncio, "sleep", no_sleep)
        sleeper.start()
        self.addCleanup(sleeper.stop)

    async def start_with_500(self):
        with self.assertRaises(c.HomeAssistantError):
            await self.coordinator.start_once()

    def unlock_controller(self):
        controller = {
            "id": "controller", "locationId": "cpo-location",
            "connectors": [{"_id": "uid", "connectorId": 1, "evseId": "station"}],
        }
        self.road.discovery_controllers = [controller]
        self.road.controller_details = {
            **controller, "connectorStatus": {"1": {
                "status": "Charging", "connectorId": 1, "ocppConnectorId": 7, "ocppEvseId": 2,
            }},
        }
        self.coordinator._controller_id = "cached-wrong-controller"

    async def test_unlock_uses_fresh_ocpp_ids_even_while_charging_without_stopping(self):
        self.unlock_controller()
        self.road.active = [{"status": "ACTIVE"}]
        await self.coordinator.unlock_connector_once()
        self.assertEqual(self.road.unlocks, [("/1/evse-controllers/controller/action", {
            "method": "UnlockConnector", "evseControllerId": "controller",
            "ocppConnectorId": "7", "ocppEvseId": 2,
        })])
        self.assertEqual(self.road.starts, 0)
        self.assertEqual(self.road.stops, [])

    async def test_unlock_without_ocpp_evse_id_does_not_invent_one(self):
        self.unlock_controller()
        del self.road.controller_details["connectorStatus"]["1"]["ocppEvseId"]
        await self.coordinator.unlock_connector_once()
        self.assertNotIn("ocppEvseId", self.road.unlocks[0][1])

    async def test_unlock_rejects_ambiguous_controller_and_changed_connector(self):
        self.unlock_controller()
        self.road.discovery_controllers *= 2
        with self.assertRaises(c.HomeAssistantError):
            await self.coordinator.unlock_connector_once()
        self.unlock_controller()
        self.road.controller_details["connectors"] = [
            {"_id": "other", "connectorId": 1, "evseId": "station"},
        ]
        with self.assertRaises(c.HomeAssistantError):
            await self.coordinator.unlock_connector_once()
        self.assertEqual(self.road.unlocks, [])

    async def test_unlock_rejects_missing_ambiguous_and_invalid_ocpp_identifiers(self):
        for state in (
            {}, {"ocppConnectorId": 0}, {"ocppConnectorId": True},
            {"ocppConnectorId": "invalid"}, {"ocppConnectorId": 7, "ocppEvseId": -1},
            {"ocppConnectorId": 7, "ocppEvseId": False},
        ):
            with self.subTest(state=state):
                self.unlock_controller()
                self.road.controller_details["connectorStatus"] = {"1": {"connectorId": 1, **state}}
                with self.assertRaises(c.HomeAssistantError):
                    await self.coordinator.unlock_connector_once()
        self.unlock_controller()
        self.road.controller_details["connectorStatus"]["duplicate"] = {
            "connectorId": 1, "ocppConnectorId": 8,
        }
        with self.assertRaises(c.HomeAssistantError):
            await self.coordinator.unlock_connector_once()
        self.assertEqual(self.road.unlocks, [])

    async def test_unlock_blocks_pending_start_or_stop_and_busy_controls(self):
        self.unlock_controller()
        for key in ("pending_since", "pending_stop"):
            self.entry.data[key] = "pending"
            with self.assertRaises(c.HomeAssistantError):
                await self.coordinator.unlock_connector_once()
            del self.entry.data[key]
        for lock in (self.coordinator._lock, self.coordinator._start_lock):
            async with lock:
                with self.assertRaises(c.HomeAssistantError):
                    await self.coordinator.unlock_connector_once()
        self.assertEqual(self.road.unlocks, [])

    async def test_unlock_failure_is_not_retried(self):
        for error in (c.EFluxRequestError(500), c.EFluxError("E-Flux request failed")):
            with self.subTest(error=str(error)):
                self.unlock_controller()
                self.road.unlocks.clear()
                self.road.unlock_error = error
                with self.assertRaisesRegex(c.HomeAssistantError, "uitkomst onbekend"):
                    await self.coordinator.unlock_connector_once()
                self.assertEqual(len(self.road.unlocks), 1)

    async def test_concurrent_unlock_presses_send_only_one_command(self):
        self.unlock_controller()
        entered, finish = asyncio.Event(), asyncio.Event()
        original = self.road.request

        async def request(method, path, **kwargs):
            if path.endswith("/action"):
                entered.set()
                await finish.wait()
            return await original(method, path, **kwargs)

        self.road.request = request
        first = asyncio.create_task(self.coordinator.unlock_connector_once())
        await entered.wait()
        try:
            with self.assertRaises(c.HomeAssistantError):
                await self.coordinator.unlock_connector_once()
        finally:
            finish.set()
            await first
        self.assertEqual(len(self.road.unlocks), 1)

    async def test_completed_records_do_not_count_as_active(self):
        data = await self.coordinator._async_update_data()
        self.assertEqual(data["active"], 0)
        await self.start_with_500()
        self.assertEqual(self.road.starts, 1)

    async def test_unknown_outcome_remains_blocked_within_timeout_even_after_reload(self):
        await self.start_with_500()
        self.entry.data["pending_since"] -= c.PENDING_TIMEOUT - 30
        other = c.EFluxCoordinator(types.SimpleNamespace(config_entries=Entries()), self.entry, self.road)
        other.ensure_session = self.coordinator.ensure_session
        await other._async_update_data()
        with self.assertRaises(c.HomeAssistantError):
            await other.start_once()
        self.assertEqual(self.road.starts, 1)

    async def test_unknown_outcome_without_any_record_expires_after_timeout(self):
        await self.start_with_500()
        self.assertEqual(self.coordinator.last_start, "Uitkomst controleren (HTTP 500)")
        self.entry.data["pending_since"] -= c.PENDING_TIMEOUT + 1
        data = await self.coordinator._async_update_data()
        self.assertNotIn("pending_since", self.entry.data)
        self.assertNotIn("pending_known_ids", self.entry.data)
        self.assertEqual(self.coordinator._last_resolution, "NO_RECORD")
        self.assertEqual(data["last_start"], "Geen sessie aangemaakt door E-Flux")
        await self.start_with_500()
        self.assertEqual(self.road.starts, 2)

    async def test_expiry_needs_an_empty_account_a_baseline_and_no_new_request(self):
        await self.start_with_500()
        self.entry.data["pending_since"] -= c.PENDING_TIMEOUT + 1
        self.road.active = [{"status": "ACTIVE"}]
        await self.coordinator._async_update_data()
        self.assertIn("pending_since", self.entry.data)
        self.road.active = []
        self.road.history.append({"id": "new", "status": "STARTING", "connectorId": "1",
                                  "evseId": "station", "createdAt": datetime.now(timezone.utc).isoformat()})
        await self.coordinator._async_update_data()
        self.assertIn("pending_since", self.entry.data)
        self.road.history.pop()
        baseline = self.entry.data.pop("pending_known_ids")
        await self.coordinator._async_update_data()
        self.assertIn("pending_since", self.entry.data)
        self.entry.data["pending_known_ids"] = baseline
        await self.coordinator._async_update_data()
        self.assertNotIn("pending_since", self.entry.data)

    async def test_refusal_without_a_new_request_unblocks_at_once(self):
        self.road.start_status = 412
        with self.assertRaises(c.HomeAssistantError):
            await self.coordinator.start_until_confirmed()
        self.assertEqual(self.road.starts, 1)
        self.assertNotIn("pending_since", self.entry.data)
        self.assertEqual(self.coordinator._last_resolution, "REJECTED")
        self.assertEqual(self.coordinator.last_start, "Geweigerd door E-Flux (HTTP 412)")
        with self.assertRaises(c.HomeAssistantError):
            await self.coordinator.start_once()
        self.assertEqual(self.road.starts, 2)

    async def test_refusal_with_a_new_request_keeps_the_outcome_open(self):
        self.road.start_status = 412
        original = self.road.request

        async def request(method, path, **kwargs):
            if path == "/1/remote-sessions/msp":
                self.road.history.append({"id": "new", "status": "STARTING", "connectorId": "1",
                                          "evseId": "station"})
            return await original(method, path, **kwargs)
        self.road.request = request
        with self.assertRaises(c.HomeAssistantError):
            await self.coordinator.start_once()
        self.assertIn("pending_since", self.entry.data)
        self.assertEqual(self.coordinator.last_start, "Uitkomst controleren (HTTP 412)")

    async def test_refused_authentication_on_the_start_does_not_block(self):
        original = self.road.request

        async def request(method, path, **kwargs):
            if path == "/1/remote-sessions/msp":
                self.road.starts += 1
                raise c.EFluxAuthError("E-Flux authentication failed")
            return await original(method, path, **kwargs)
        self.road.request = request
        with self.assertRaises(c.HomeAssistantError):
            await self.coordinator.start_until_confirmed()
        self.assertEqual(self.road.starts, 1)
        self.assertNotIn("pending_since", self.entry.data)
        self.assertEqual(self.coordinator.last_start, "E-Flux authentication failed")

    async def test_new_request_in_error_without_session_unblocks_but_is_not_retried(self):
        original = self.road.request

        async def request(method, path, **kwargs):
            if path == "/1/remote-sessions/msp":
                self.road.history.append({"id": f"new{self.road.starts}", "status": "ERROR",
                                          "connectorId": "1", "evseId": "station",
                                          "createdAt": datetime.now(timezone.utc).isoformat()})
            return await original(method, path, **kwargs)
        self.road.request = request

        async def refresh():
            self.coordinator.data = await self.coordinator._async_update_data()
        self.coordinator.async_request_refresh = refresh
        with self.assertRaises(c.HomeAssistantError) as raised:
            await self.coordinator.start_until_confirmed()
        self.assertEqual(self.road.starts, 1)
        self.assertNotIn("pending_since", self.entry.data)
        self.assertEqual(self.coordinator._last_resolution, "ERROR")
        self.assertEqual(str(raised.exception), "Start niet gelukt volgens E-Flux (ERROR)")

    async def test_new_request_in_error_with_live_session_counts_as_started(self):
        await self.start_with_500()
        self.road.history.append({"id": "new", "status": "ERROR", "connectorId": "1", "evseId": "station",
                                  "createdAt": datetime.now(timezone.utc).isoformat(),
                                  "activeSessionId": "live", "activeSession": {"id": "live", "status": "ACTIVE"}})
        data = await self.coordinator._async_update_data()
        self.assertNotIn("pending_since", self.entry.data)
        self.assertEqual(self.coordinator._last_resolution, "ACTIVE")
        self.assertEqual(data["last_start"], "E-Flux bevestigt het startverzoek")

    async def test_failed_precheck_is_not_reported_as_a_sent_request(self):
        async def request(method, path, **kwargs):
            raise c.EFluxRequestError(503)
        self.road.request = request
        with self.assertRaises(c.HomeAssistantError):
            await self.coordinator.start_once()
        self.assertNotIn("pending_since", self.entry.data)
        self.assertEqual(self.coordinator.last_start, "E-Flux controle mislukt (HTTP 503)")

    async def test_outcome_text_follows_the_request_without_a_waiting_caller(self):
        for outcome, text in (("CANCELLED", "Start niet gelukt volgens E-Flux (CANCELLED)"),
                              ("ACTIVE", "E-Flux bevestigt het startverzoek")):
            self.entry.data = {key: value for key, value in self.entry.data.items()
                               if not key.startswith("pending")}
            self.road.history = [{"id": "old", "status": "COMPLETED"}]
            await self.start_with_500()
            self.road.history.append({"id": "new", "status": outcome, "connectorId": "1",
                                      "evseId": "station", "createdAt": datetime.now(timezone.utc).isoformat()})
            data = await self.coordinator._async_update_data()
            self.assertEqual(data["last_start"], text)

    async def test_old_or_unrelated_success_never_clears_pending(self):
        await self.start_with_500()
        self.road.active = [{"status": "ACTIVE"}]
        self.road.history[0].update(status="COMPLETED", connectorId="1", evseId="station",
                                    createdAt=datetime.now(timezone.utc).isoformat())
        await self.coordinator._async_update_data()
        self.assertIn("pending_since", self.entry.data)

    async def test_new_matching_rejection_clears_pending(self):
        await self.start_with_500()
        self.road.history.append({"id": "new", "status": "CANCELLED", "connectorId": "1",
                                  "evseId": "station", "createdAt": datetime.now(timezone.utc).isoformat()})
        await self.coordinator._async_update_data()
        self.assertNotIn("pending_since", self.entry.data)
        self.assertEqual(self.coordinator._last_resolution, "CANCELLED")

    async def test_new_matching_success_clears_pending(self):
        await self.start_with_500()
        self.road.history.append({"id": "new", "status": "ACTIVE", "connectorId": "1",
                                  "evseId": "station", "createdAt": datetime.now(timezone.utc).isoformat()})
        await self.coordinator._async_update_data()
        self.assertNotIn("pending_since", self.entry.data)
        self.assertEqual(self.coordinator._last_resolution, "ACTIVE")

    async def test_multiple_new_records_do_not_clear_pending(self):
        await self.start_with_500()
        for identity in ("new1", "new2"):
            self.road.history.append({"id": identity, "status": "CANCELLED", "connectorId": "1",
                                      "evseId": "station", "createdAt": datetime.now(timezone.utc).isoformat()})
        await self.coordinator._async_update_data()
        self.assertIn("pending_since", self.entry.data)

    async def test_retry_deadline_keeps_uncertain_start_blocked(self):
        clock = types.SimpleNamespace(time=time.time, monotonic=iter([0, 151]).__next__)
        with patch.object(c, "time", clock):
            with self.assertRaises(c.HomeAssistantError):
                await self.coordinator.start_until_confirmed()
        self.assertIn("pending_since", self.entry.data)
        self.assertEqual(self.road.starts, 1)

    async def test_active_unknown_or_incomplete_session_list_blocks(self):
        for active in ([{"status": "ACTIVE"}], [{"status": "FUTURE_STATUS"}],
                       [{"status": "ERROR"}], [{"status": "COMPLETED"}] * 50):
            self.road.active = active
            with self.assertRaises(c.HomeAssistantError):
                await self.coordinator.start_once()
        self.assertEqual(self.road.starts, 0)

    async def test_old_unresolved_request_still_blocks(self):
        self.road.history[0]["status"] = "STARTING"
        self.road.history[0]["createdAt"] = "2020-01-01T00:00:00Z"
        with self.assertRaises(c.HomeAssistantError):
            await self.coordinator.start_once()
        self.assertEqual(self.road.starts, 0)

    async def test_completed_linked_session_resolves_stale_remote_active(self):
        self.road.history[0] = {
            "id": "remote-old", "status": "ACTIVE", "connectorId": "1", "evseId": "station",
            "activeSessionId": "finished", "activeSession": {"id": "finished", "status": "COMPLETED"},
        }
        data = await self.coordinator._async_update_data()
        self.assertEqual(data["active"], 0)
        self.assertEqual(data["remote_connector_raw"], "ACTIVE")
        self.assertEqual(data["remote_connector"], "COMPLETED")
        self.assertIsNotNone(datetime.fromisoformat(data["last_successful_update"]).tzinfo)
        self.assertIsNone(data["session_energy"])
        await self.start_with_500()
        self.assertEqual(self.road.starts, 1)
        # Road refuses a start while this request is ACTIVE, so it is closed first.
        self.assertEqual(self.road.stops, ["/1/remote-sessions/msp/remote-old/stop"])
        self.assertEqual(self.road.history[0]["status"], "ERROR")
        self.assertEqual(self.entry.data["pending_known_ids"], ["remote-old"])
        # A 500 still has an unknown outcome: a second request must not be sent.
        await self.start_with_500()
        self.assertEqual(self.road.starts, 1)
        self.assertEqual(len(self.road.stops), 1)

    async def test_closed_request_is_finished_only_without_a_live_session(self):
        self.road.history[0] = {
            "id": "remote-old", "status": "ERROR", "connectorId": "1", "evseId": "station",
            "createdAt": "2026-11-10T15:46:34Z", "stopRequestedAt": "2026-11-10T20:25:52Z",
            "activeSessionId": "finished", "activeSession": {"id": "finished", "status": "COMPLETED"},
        }
        data = await self.coordinator._async_update_data()
        self.assertEqual(data["remote_connector_raw"], "ERROR")
        self.assertEqual(data["remote_connector"], "COMPLETED")
        await self.start_with_500()
        self.assertEqual(self.road.starts, 1)
        self.assertFalse(self.road.stops)
        self.entry.data = {key: value for key, value in self.entry.data.items()
                           if not key.startswith("pending")}
        self.road.history[0]["activeSession"]["status"] = "ACTIVE"
        with self.assertRaises(c.HomeAssistantError):
            await self.coordinator.start_once()
        self.assertEqual(self.road.starts, 1)

    async def test_stale_request_that_stays_active_is_not_stopped_twice(self):
        self.road.history[0] = {
            "id": "remote-old", "status": "ACTIVE", "connectorId": "1", "evseId": "station",
            "stopRequestedAt": "2026-11-10T20:25:52Z",
            "activeSessionId": "finished", "activeSession": {"id": "finished", "status": "COMPLETED"},
        }
        await self.start_with_500()
        self.assertFalse(self.road.stops)
        self.assertEqual(self.road.starts, 1)

    async def test_diagnostics_ignore_other_connectors_and_preserve_uncertainty(self):
        self.road.history = [
            {"id": "a", "status": "ACTIVE", "connectorId": "1", "evseId": "station",
             "createdAt": "2026-01-01T00:00:00Z", "activeSessionId": "one",
             "activeSession": {"id": "one", "status": "COMPLETED"}},
            {"id": "b", "status": "ACTIVE", "connectorId": "2", "evseId": "station",
             "createdAt": "2026-01-02T00:00:00Z"},
        ]
        data = await self.coordinator._async_update_data()
        self.assertEqual(data["remote_connector"], "COMPLETED")
        self.assertEqual(data["remote_connector_raw"], "ACTIVE")
        self.road.active = [{"status": "ACTIVE"}]
        data = await self.coordinator._async_update_data()
        self.assertEqual(data["remote_connector"], "ACTIVE")

    async def test_stale_active_is_unblocked_only_with_matching_completed_session(self):
        for change in (
            {"activeSessionId": None},
            {"activeSession": {"id": "different", "status": "COMPLETED"}},
            {"activeSession": {"id": "finished", "status": "ACTIVE"}},
            {"activeSession": {"id": "finished"}},
            {"evseId": "another-station"},
            {"status": "STARTING"},
        ):
            self.road.history[0] = {
                "id": "remote-old", "status": "ACTIVE", "connectorId": "1", "evseId": "station",
                "activeSessionId": "finished", "activeSession": {"id": "finished", "status": "COMPLETED"},
                **change,
            }
            with self.assertRaises(c.HomeAssistantError, msg=repr(change)):
                await self.coordinator.start_once()
            self.assertEqual(self.road.starts, 0)

    async def test_completed_embedded_session_does_not_override_live_account_session(self):
        self.road.history[0] = {
            "id": "remote-old", "status": "ACTIVE", "connectorId": "1", "evseId": "station",
            "activeSessionId": "finished", "activeSession": {"id": "finished", "status": "COMPLETED"},
        }
        self.road.active = [{"status": "ACTIVE"}]
        with self.assertRaises(c.HomeAssistantError):
            await self.coordinator.start_once()
        self.assertEqual(self.road.starts, 0)

    async def test_pending_stop_resolves_only_when_linked_session_is_finished(self):
        self.entry.data["pending_stop"] = "remote-old"
        self.road.history[0] = {
            "id": "remote-old", "status": "ACTIVE", "connectorId": "1", "evseId": "station",
            "activeSessionId": "finished", "activeSession": {"id": "finished", "status": "COMPLETED"},
        }
        self.road.active = [{"status": "ACTIVE"}]
        await self.coordinator._async_update_data()
        self.assertIn("pending_stop", self.entry.data)
        self.road.active = []
        self.road.history[0]["activeSession"]["id"] = "different"
        await self.coordinator._async_update_data()
        self.assertIn("pending_stop", self.entry.data)
        self.road.history[0]["activeSession"]["id"] = "finished"
        await self.coordinator._async_update_data()
        self.assertNotIn("pending_stop", self.entry.data)

    async def test_stop_is_sent_only_once_for_the_selected_remote_session(self):
        self.road.history.append({"id": "remote", "status": "ACTIVE", "connectorId": "1",
                                  "evseId": "station", "createdAt": datetime.now(timezone.utc).isoformat()})
        for _ in range(2):
            with self.assertRaises(c.HomeAssistantError):
                await self.coordinator.stop_once()
        self.assertEqual(self.road.stops, ["/1/remote-sessions/msp/remote/stop"])
        self.assertEqual(self.entry.data["pending_stop"], "remote")
        self.road.history[-1]["status"] = "COMPLETED"
        await self.coordinator._async_update_data()
        self.assertNotIn("pending_stop", self.entry.data)

    async def test_stop_refuses_unmatched_or_ambiguous_sessions(self):
        for evse in ("other", "station", "station"):
            self.road.history.append({"id": str(len(self.road.history)), "status": "ACTIVE",
                                      "connectorId": "1", "evseId": evse})
        with self.assertRaises(c.HomeAssistantError):
            await self.coordinator.stop_once()
        self.assertFalse(self.road.stops)

    async def test_session_energy_belongs_to_matching_remote_session(self):
        self.road.history.append({"id": "remote", "status": "ACTIVE", "connectorId": "1",
                                  "evseId": "station", "activeSession": {"kwh": 12.3,
                                  "startedAt": "2026-11-06T12:00:00Z", "chargingState": "CHARGING"}})
        data = await self.coordinator._async_update_data()
        self.assertEqual(data["session_energy"], 12.3)
        self.road.history[-1]["evseId"] = "other"
        data = await self.coordinator._async_update_data()
        self.assertIsNone(data["session_energy"])


class OptionalResourceTests(unittest.IsolatedAsyncioTestCase):
    def test_session_card_uses_only_masked_visual_number_from_session(self):
        session = c.SessionData.from_api({
            "rawRecord": {"tokenVisualNumber": " EMPLOYER-CARD-1234 ", "private": "private-value"},
        })
        self.assertEqual(session.card, "\u2022" * 4 + "1234")
        self.assertNotIn("EMPLOYER-CARD", repr(session))
        self.assertNotIn("private-value", repr(session))

    def test_missing_or_invalid_session_card_does_not_expose_a_full_identifier(self):
        for raw_record in (
            None, [], {}, {"tokenVisualNumber": None}, {"tokenVisualNumber": 123456},
            {"tokenVisualNumber": ""}, {"tokenVisualNumber": "1234"},
        ):
            with self.subTest(raw_record=raw_record):
                self.assertIsNone(c.SessionData.from_api({"rawRecord": raw_record}).card)

    def test_formatted_duration_keeps_seconds_and_does_not_wrap_at_one_day(self):
        for duration, expected in (
            (0, "00:00:00"), (13502, "03:45:02"), (86604, "24:03:24"),
            (360000, "100:00:00"), (13502.9, "03:45:02"),
        ):
            with self.subTest(duration=duration):
                session = c.SessionData.from_api({"durationSeconds": duration})
                self.assertEqual(session.formatted_duration, expected)
                self.assertEqual(session.duration, duration)

    def test_unknown_formatted_duration_is_not_reported_as_zero(self):
        for duration in (None, -1, "NaN"):
            with self.subTest(duration=duration):
                session = c.SessionData.from_api({"durationSeconds": duration})
                self.assertIsNone(session.formatted_duration)

    async def asyncSetUp(self):
        self.entry, self.road = Entry(), Road()
        self.hass = types.SimpleNamespace(config_entries=Entries(), data={})
        self.coordinator = c.EFluxCoordinator(self.hass, self.entry, self.road)
        self.coordinator.ensure_session = AsyncMock()
        self.road.controllers = [{
            "id": "controller", "costSettings": [{
                "connectorId": 1, "currency": "EUR",
                "enableEnergyMarketTracking": False, "surchargePerKwh": 0,
                "pricePerSession": 0, "pricePerHour": 0, "pricePerKwh": 0.55,
            }],
        }]
        self.road.sessions = [{
            "id": "finished", "locationId": "location", "evseControllerId": "controller",
            "connectorId": 1, "startedAt": "2026-12-01T10:00:00Z",
            "endedAt": "2026-12-01T11:00:00Z", "createdAt": "2026-12-01T10:00:00Z",
            "durationSeconds": 3600, "kwh": 12.3, "status": "COMPLETED",
            "currency": "EUR", "totalCost": 6.765, "totalPrice": 9,
            "energyCosts": 6.765, "vatInfo": {"vatPercentage": 21},
            "priceWithFX": {"originalCurrency": "EUR", "targetAmountWithVAT": 8.18565},
            "private": "private-customer-value",
        }]

    def active_session(self, identifier="live"):
        self.road.history = [{
            "id": "remote", "status": "ACTIVE", "connectorId": "1", "evseId": "station",
            "activeSession": {"id": identifier, "kwh": 1.2, "status": "ACTIVE"},
        }]
        self.road.details = {
            "id": identifier, "kwh": 1.2, "durationSeconds": 600,
            "currency": "EUR", "totalCost": 0.66,
        }

    async def test_history_tariff_and_linked_session_details(self):
        self.active_session()
        data = await self.coordinator._async_update_data()
        self.assertEqual(data["session_energy"], 1.2)
        self.assertEqual(self.coordinator.current_session.duration, 600)
        self.assertEqual(self.coordinator.current_session.cost, 0.66)
        self.assertEqual(self.coordinator.last_session.energy, 12.3)
        self.assertEqual(self.coordinator.last_session.cost, 6.765)
        self.assertIsNotNone(self.coordinator.last_session.ended.tzinfo)
        self.assertEqual(self.coordinator.last_session.attributes["totalPrice"], 9)
        self.assertEqual(self.coordinator.last_session.attributes["vat_percentage"], 21)
        self.assertEqual(self.coordinator.tariff.energy, 0.55)
        self.assertEqual(self.coordinator.tariff.start, 0)
        self.assertEqual(self.coordinator.tariff.time, 0)
        self.assertNotIn("private", json.dumps(self.coordinator.last_session.attributes))
        self.assertEqual(self.road.starts, 0)
        self.assertEqual(self.road.stops, [])

    async def test_no_active_session_makes_no_detail_request_and_clears_previous_values(self):
        self.active_session()
        await self.coordinator._async_update_data()
        calls = sum(path.startswith("/2/sessions/") for path in self.road.optional_calls)
        self.road.history = []
        await self.coordinator._async_update_data()
        self.assertIsNone(self.coordinator.current_session)
        self.assertEqual(self.coordinator.optional_status["details"], "no_active_session")
        self.assertEqual(sum(path.startswith("/2/sessions/") for path in self.road.optional_calls), calls)

    async def test_missing_fields_nulls_invalid_numbers_and_dynamic_tariff(self):
        self.active_session()
        self.road.details = {"id": "live", "totalCost": None, "kwh": False}
        self.road.sessions[0].update(
            kwh="NaN", durationSeconds=-1, totalCost=None, currency=None, endedAt=None,
        )
        self.road.controllers[0]["costSettings"][0]["enableEnergyMarketTracking"] = True
        await self.coordinator._async_update_data()
        self.assertIsNone(self.coordinator.current_session.cost)
        self.assertIsNone(self.coordinator.current_session.energy)
        self.assertIsNone(self.coordinator.last_session.energy)
        self.assertIsNone(self.coordinator.last_session.duration)
        self.assertIsNone(self.coordinator.last_session.ended)
        self.assertEqual(self.coordinator.last_session.status, "COMPLETED")
        self.assertIsNone(self.coordinator.tariff.energy)
        self.assertEqual(self.coordinator.tariff.start, 0)

    async def test_optional_failures_preserve_connector_and_last_good_values(self):
        await self.coordinator._async_update_data()
        for resource in ("tariff", "history"):
            for error in (
                c.EFluxRequestError(403), c.EFluxRequestError(404),
                c.EFluxRequestError(429, 7200), c.EFluxRequestError(503),
                c.EFluxError("Invalid E-Flux response"),
            ):
                with self.subTest(resource=resource, error=str(error)):
                    self.road.optional_errors = {resource: error}
                    self.coordinator._optional_due[resource] = 0
                    self.coordinator._optional_limited_until[resource] = 0
                    updated = self.coordinator.optional_updated[resource]
                    data = await self.coordinator._async_update_data()
                    self.assertEqual(data["connector"], "CHARGING")
                    self.assertEqual(self.coordinator.tariff.energy, 0.55)
                    self.assertEqual(self.coordinator.last_session.energy, 12.3)
                    self.assertNotEqual(self.coordinator.optional_status[resource], "ok")
                    self.assertEqual(self.coordinator.optional_updated[resource], updated)
                    if isinstance(error, c.EFluxRequestError) and error.status == 429:
                        self.assertGreater(self.coordinator._optional_due[resource] - time.monotonic(), 7190)

    async def test_optional_requests_are_throttled_and_new_session_never_reuses_old_cost(self):
        self.active_session()
        await self.coordinator._async_update_data()
        calls = len(self.road.optional_calls)
        await self.coordinator._async_update_data()
        self.assertEqual(len(self.road.optional_calls), calls)
        self.active_session("different")
        self.road.optional_errors["details"] = c.EFluxRequestError(503)
        data = await self.coordinator._async_update_data()
        self.assertEqual(data["connector"], "CHARGING")
        self.assertIsNone(self.coordinator.current_session)

    async def test_history_paginates_before_matching_selected_controller(self):
        selected = self.road.sessions[0]
        self.road.sessions = [{**selected, "evseControllerId": "other"} for _ in range(20)] + [selected]
        await self.coordinator._async_update_data()
        self.assertEqual(self.coordinator.history_records, 21)
        self.assertEqual(self.coordinator.last_session.energy, 12.3)
        self.assertEqual(sum(path.endswith("/sessions/search/fast") for path in self.road.optional_calls), 2)

    async def test_new_session_does_not_bypass_detail_rate_limit(self):
        self.active_session()
        self.road.optional_errors["details"] = c.EFluxRequestError(429, 3600)
        await self.coordinator._async_update_data()
        calls = sum(path.startswith("/2/sessions/") for path in self.road.optional_calls)
        self.active_session("different")
        await self.coordinator._async_update_data()
        self.assertIsNone(self.coordinator.current_session)
        self.assertEqual(sum(path.startswith("/2/sessions/") for path in self.road.optional_calls), calls)

    async def test_multiple_controllers_are_not_guessed_from_connector_number(self):
        self.road.controllers.append({**self.road.controllers[0], "id": "other"})
        data = await self.coordinator._async_update_data()
        self.assertEqual(data["connector"], "CHARGING")
        self.assertIsNone(self.coordinator.tariff)
        self.assertIsNone(self.coordinator.last_session)
        self.assertEqual(self.coordinator.optional_status["tariff"], "ambiguous_controller")
        self.assertFalse(any(path.endswith("/sessions/search/fast") for path in self.road.optional_calls))

    async def test_captured_controller_evse_link_selects_tariff_and_history(self):
        self.road.controllers[0].update(locationId="location", evseId="station")
        self.road.controllers[0]["costSettings"][0]["pricePerKwh"] = 0.57
        self.road.controllers.insert(0, {
            "id": "other", "locationId": "location", "evseId": "other-station",
            "costSettings": [{"connectorId": 1, "currency": "EUR", "pricePerKwh": 9}],
        })
        await self.coordinator._async_update_data()
        self.assertEqual(self.coordinator.tariff.energy, 0.57)
        self.assertEqual(self.coordinator.tariff.start, 0)
        self.assertEqual(self.coordinator.tariff.time, 0)
        self.assertEqual(self.coordinator.last_session.energy, 12.3)

    def cpo_connector_mapping(self):
        self.road.cpo_location_id = "cpo-location"
        controller = self.road.controllers[0]
        controller.update(
            locationId="cpo-location", evseId="STATIONLEVEL",
            connectors=[{"_id": "uid", "connectorId": 1, "evseId": "station"}],
        )
        self.road.discovery_controllers = [controller]
        self.road.sessions[0]["locationId"] = "cpo-location"

    async def test_public_map_ids_resolve_to_distinct_cpo_location_and_controller(self):
        self.cpo_connector_mapping()
        data = await self.coordinator._async_update_data()
        self.assertEqual(data["connector"], "CHARGING")
        self.assertEqual(self.coordinator.tariff.energy, 0.55)
        self.assertEqual(self.coordinator.last_session.energy, 12.3)
        self.assertEqual(self.coordinator.optional_status["tariff"], "ok")
        self.assertEqual(self.coordinator.optional_status["history"], "ok")
        self.assertIn(
            "/2/locations/cpo/cpo-location/sessions/search/fast", self.road.optional_calls,
        )
        self.assertEqual(self.road.starts, 0)
        self.assertEqual(self.road.stops, [])

    async def test_conflicting_or_ambiguous_cpo_connector_mapping_is_not_guessed(self):
        self.cpo_connector_mapping()
        controller = self.road.discovery_controllers[0]
        for change in (
            {"connectors": [{"_id": "other", "connectorId": 1, "evseId": "station"}]},
            {"connectors": [{"_id": "uid", "connectorId": 2, "evseId": "station"}]},
            {"connectors": [{"_id": "uid", "connectorId": 1, "evseId": "other"}]},
        ):
            with self.subTest(change=change):
                self.road.discovery_controllers = [{**controller, **change}]
                self.coordinator._optional_due["tariff"] = 0
                await self.coordinator._async_update_data()
                self.assertIsNone(self.coordinator.tariff)
                self.assertIsNone(self.coordinator.last_session)
        self.road.discovery_controllers = [controller, {**controller, "id": "other"}]
        self.coordinator._optional_due["tariff"] = 0
        await self.coordinator._async_update_data()
        self.assertIsNone(self.coordinator.tariff)
        self.assertIsNone(self.coordinator.last_session)

    async def test_resolved_cpo_location_is_reused_on_later_tariff_refreshes(self):
        self.cpo_connector_mapping()
        await self.coordinator._async_update_data()
        self.road.discovery_controllers = []
        self.road.optional_calls.clear()
        self.coordinator._optional_due["tariff"] = 0
        await self.coordinator._async_update_data()
        self.assertEqual(self.coordinator.tariff.energy, 0.55)
        self.assertNotIn(
            "/2/locations/cpo/location/evse-controllers/search", self.road.optional_calls,
        )

    def cpo_active_session(self):
        self.cpo_connector_mapping()
        self.road.active = []
        self.road.history = []
        self.road.sessions.insert(0, {
            "id": "cpo-live", "locationId": "cpo-location",
            "evseControllerId": "controller", "connectorId": "1",
            "status": "ACTIVE", "endedAt": None, "kwh": 1.2,
            "startedAt": "2026-12-04T10:00:00Z",
        })
        self.road.details = {
            "id": "cpo-live", "status": "ACTIVE", "kwh": 2.5,
            "startedAt": "2026-12-04T10:00:00Z", "durationSeconds": 600,
            "totalCost": 1.375, "currency": "EUR",
            "rawRecord": {"tokenVisualNumber": "EMPLOYER-CARD-1234"},
        }

    async def test_cpo_current_session_is_loaded_without_an_msp_remote_start(self):
        self.cpo_active_session()
        data = await self.coordinator._async_update_data()
        self.assertEqual(data["active"], 1)
        self.assertEqual(data["session_energy"], 2.5)
        self.assertEqual(data["session_started"], "2026-12-04T10:00:00+00:00")
        self.assertEqual(data["charging_state"], "ACTIVE")
        self.assertEqual(data["remote_connector"], "ACTIVE")
        self.assertEqual(data["remote_connector_raw"], "UNKNOWN")
        self.assertEqual(self.coordinator.current_session.cost, 1.375)
        self.assertEqual(self.coordinator.current_session.duration, 600)
        self.assertEqual(self.coordinator.current_session.card, "\u2022" * 4 + "1234")
        self.assertEqual(self.coordinator.last_session.energy, 12.3)
        self.assertEqual(self.road.starts, 0)
        self.assertEqual(self.road.stops, [])

    async def test_current_card_is_cleared_when_new_details_no_longer_identify_it(self):
        self.cpo_active_session()
        await self.coordinator._async_update_data()
        self.assertIsNotNone(self.coordinator.current_session.card)
        del self.road.details["rawRecord"]
        self.coordinator._optional_due["details"] = 0
        await self.coordinator._async_update_data()
        self.assertIsNone(self.coordinator.current_session.card)
        self.assertEqual(self.entry.data["card_identifier"], "card")

    async def test_cpo_session_change_and_disappearance_never_reuse_previous_cost(self):
        self.cpo_active_session()
        await self.coordinator._async_update_data()
        self.road.sessions[0]["id"] = "next-session"
        self.road.optional_errors["details"] = c.EFluxRequestError(503)
        self.coordinator._optional_due["history"] = 0
        data = await self.coordinator._async_update_data()
        self.assertIsNone(self.coordinator.current_session)
        self.assertEqual(data["session_energy"], 1.2)
        self.road.sessions.pop(0)
        self.coordinator._optional_due["history"] = 0
        data = await self.coordinator._async_update_data()
        self.assertIsNone(self.coordinator.current_session)
        self.assertIsNone(data["session_energy"])
        self.assertEqual(self.coordinator.optional_status["details"], "no_active_session")

    async def test_older_active_cpo_record_never_overrides_newest_completed_session(self):
        self.cpo_connector_mapping()
        self.road.sessions.append({
            "id": "stale-active", "locationId": "cpo-location",
            "evseControllerId": "controller", "connectorId": "1",
            "status": "ACTIVE", "endedAt": None, "kwh": 1.2,
        })
        data = await self.coordinator._async_update_data()
        self.assertIsNone(self.coordinator.current_session)
        self.assertIsNone(data["session_energy"])
        self.assertEqual(data["remote_connector"], "COMPLETED")
        self.assertFalse(any(path.startswith("/2/sessions/") for path in self.road.optional_calls))

    async def test_completed_cpo_details_clear_current_telemetry(self):
        self.cpo_connector_mapping()
        self.road.sessions.insert(0, {
            "id": "cpo-live", "locationId": "cpo-location",
            "evseControllerId": "controller", "connectorId": "1",
            "status": "ACTIVE", "endedAt": None, "kwh": 1.2,
        })
        self.road.details = {"id": "cpo-live", "status": "COMPLETED", "kwh": 1.2}
        data = await self.coordinator._async_update_data()
        self.assertIsNone(self.coordinator.current_session)
        self.assertIsNone(data["session_energy"])
        self.assertEqual(data["active"], 0)

    async def test_explicit_map_controller_allows_history_when_tariff_is_unavailable(self):
        self.road.evse_controller_id = "controller"
        self.road.optional_errors["tariff"] = c.EFluxRequestError(404)
        await self.coordinator._async_update_data()
        self.assertIsNone(self.coordinator.tariff)
        self.assertEqual(self.coordinator.optional_status["tariff"], "http_404")
        self.assertEqual(self.coordinator.optional_status["history"], "ok")
        self.assertEqual(self.coordinator.last_session.energy, 12.3)

    async def test_explicit_controller_mismatch_never_uses_singleton_fallback(self):
        self.road.controllers[0].update(locationId="location", evseId="other-station")
        await self.coordinator._async_update_data()
        self.assertIsNone(self.coordinator.tariff)
        self.assertIsNone(self.coordinator.last_session)
        self.assertEqual(self.coordinator.optional_status["tariff"], "ambiguous_controller")

    async def test_missing_tariff_does_not_prevent_history_for_a_unique_controller(self):
        self.road.controllers[0]["costSettings"] = None
        await self.coordinator._async_update_data()
        self.assertIsNone(self.coordinator.tariff)
        self.assertEqual(self.coordinator.last_session.energy, 12.3)

    async def test_optional_auth_failure_requires_reauthentication(self):
        self.road.optional_errors["tariff"] = c.EFluxAuthError("E-Flux authentication failed")
        with self.assertRaises(c.ConfigEntryAuthFailed):
            await self.coordinator._async_update_data()

    async def test_malformed_jwt_requires_reauthentication_without_sending_requests(self):
        for claims in ([], {"exp": "NaN"}, {"exp": True}):
            encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
            self.road.token = f"header.{encoded}.signature"
            coordinator = c.EFluxCoordinator(self.hass, self.entry, self.road)
            with self.assertRaises(c.ConfigEntryAuthFailed):
                await coordinator._async_update_data()
        self.assertEqual(self.road.optional_calls, [])

    async def test_expired_jwt_reuses_paired_refresh_and_persists_credentials(self):
        def token(expiry):
            encoded = base64.urlsafe_b64encode(json.dumps({"exp": expiry}).encode()).decode().rstrip("=")
            return f"header.{encoded}.signature"

        self.road.token = token(time.time() - 10)
        self.road.device_token = "old-device"
        self.road.refresh_requested = False
        renewed = token(time.time() + 7200)

        async def rotate():
            self.road.token = renewed
            self.road.device_token = "new-device"
            return renewed, "new-device"

        self.road.refresh = AsyncMock(side_effect=rotate)
        coordinator = c.EFluxCoordinator(self.hass, self.entry, self.road)
        data = await coordinator._async_update_data()
        self.assertEqual(data["connector"], "CHARGING")
        self.road.refresh.assert_awaited_once()
        self.assertEqual(self.entry.data["session_token"], renewed)
        self.assertEqual(self.entry.data["device_token"], "new-device")

    async def test_legacy_jwt_only_entry_recovers_and_persists_renewal_pair(self):
        def token(expiry, device):
            payload = {"exp": expiry, "deviceToken": device}
            encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
            return f"header.{encoded}.signature"

        old_token = token(time.time() + 300, "embedded-device")
        renewed = token(time.time() + 7200, "renewed-device")
        self.entry.data["session_token"] = old_token
        client = c.EFluxClient(AsyncMock(), old_token)

        async def rotate():
            self.assertEqual(client.device_token, "embedded-device")
            client.token = renewed
            client.device_token = "renewed-device"
            return renewed, "renewed-device"

        client.refresh = AsyncMock(side_effect=rotate)
        coordinator = c.EFluxCoordinator(self.hass, self.entry, client)
        await asyncio.gather(*(coordinator.ensure_session() for _ in range(4)))
        client.refresh.assert_awaited_once()
        self.assertEqual(self.entry.data["session_token"], renewed)
        self.assertEqual(self.entry.data["device_token"], "renewed-device")
        restored = c.EFluxClient(
            AsyncMock(), self.entry.data["session_token"], self.entry.data["device_token"],
        )
        self.assertEqual(restored.device_token, "renewed-device")

    async def test_diagnostics_exclude_config_raw_bodies_and_identifiers(self):
        await self.coordinator._async_update_data()
        self.hass.data["eflux_road"] = {self.entry.entry_id: self.coordinator}
        diagnostics = importlib.import_module("eflux_road.diagnostics")
        result = await diagnostics.async_get_config_entry_diagnostics(self.hass, self.entry)
        serialized = json.dumps(result)
        for secret in ("session_token", "device_token", "card_identifier", "location", "controller", "private"):
            self.assertNotIn(secret, serialized)
        self.assertEqual(result["optional_resources"]["history"]["status"], "ok")


if __name__ == "__main__":
    unittest.main()
