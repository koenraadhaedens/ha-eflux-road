"""Focused tests for login and error handling, using a local fake Road API."""

import asyncio
import base64
import importlib
import json
import sys
import types
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from aiohttp import ClientSession, web

package = types.ModuleType("eflux_road")
package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components" / "eflux_road")]
sys.modules["eflux_road"] = package
api = importlib.import_module("eflux_road.api")


def session_token(claims):
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


async def main():
    seen = []
    search_case = "ok"
    unlock_status = 200
    slow_started, finish_slow = asyncio.Event(), asyncio.Event()
    embedded_token = session_token({"deviceToken": "embedded-device"})
    embedded_renewed = session_token({"deviceToken": "embedded-rotated-device"})

    async def route(request):
        expected_port = cpo_port if request.path.startswith("/2/") else port
        assert request.url.port == expected_port
        seen.append((
            request.method,
            request.path,
            request.headers.get("Authorization"),
            request.headers.get("X-Device-Id"),
            request.headers.get("Content-Type"),
        ))
        if request.path.startswith("/2/"):
            if search_case in ("403", "404", "429", "503"):
                return web.json_response(
                    {"error": "private-customer-value"}, status=int(search_case),
                    headers={"Retry-After": "120"},
                )
            if search_case == "malformed":
                return web.Response(text="{invalid", content_type="application/json")
            if request.path.startswith("/2/sessions/cpo/mine/"):
                assert request.method == "GET"
                detail = {
                    "id": "private-session", "kwh": 12.3, "durationSeconds": 3600,
                    "currency": "EUR", "totalCost": 6.765,
                }
                return web.json_response(detail if search_case == "unwrapped" else {"data": detail})
            assert request.method == "POST"
            payload = await request.json()
            if request.path.endswith("/sessions/search/fast"):
                assert payload == {
                    "sort": {"order": "desc", "field": "createdAt"},
                    "skip": 0, "currencyConvertMode": "to-eur", "limit": 20,
                    "paymentStatuses": [], "paymentFlows": [],
                }
                records = [{
                    "id": "private-session", "locationId": "private-location",
                    "evseControllerId": "private-controller", "connectorId": 1,
                    "kwh": 12.3, "totalCost": 6.765, "currency": "EUR",
                }]
                total = 1
            else:
                assert request.path.endswith("/evse-controllers/search")
                assert payload["limit"] == 20
                assert payload["skip"] in (0, 20)
                total = 21
                records = [{
                    "id": f"private-controller-{index}",
                    "costSettings": [{
                        "connectorId": 1, "currency": "EUR",
                        "enableEnergyMarketTracking": False, "surchargePerKwh": 0,
                        "pricePerSession": 0, "pricePerHour": 0, "pricePerKwh": 0.55,
                    }],
                } for index in range(payload["skip"], min(payload["skip"] + 20, total))]
            meta = {"total": total, "limit": 20, "skip": payload["skip"]}
            if search_case == "bad-pagination":
                meta["skip"] = 100
            return web.json_response({"data": records, "meta": meta})
        if request.path == "/1/cards/mine" and "case" in request.query:
            case = request.query["case"]
            if case == "malformed":
                return web.Response(text="{invalid", content_type="application/json")
            if case == "missing-data":
                return web.json_response({"private-customer-key": "private-customer-value"})
            return web.json_response(
                {"error": {"message": "private-customer-value"}}, status=int(case),
            )
        if request.path == "/1/auth/login":
            payload = await request.json()
            if payload["email"] == "embedded":
                return web.json_response({"data": {"token": embedded_token}})
            if payload["email"] == "verification":
                return web.Response(status=403, text="Verification required", content_type="text/html")
            if payload["email"] == "mfa":
                return web.json_response({"data": {"mfaRequired": True}})
            return web.json_response({"data": {"token": "login-token"}})
        if request.path == "/1/auth/whoami":
            return web.json_response({
                "data": {"type": "user", "email": "private-customer-value"},
                "private-customer-key": "private-customer-value",
            })
        if request.path == "/1/auth/refresh":
            if request.headers.get("Authorization") == f"Bearer {embedded_token}":
                assert request.headers.get("X-Device-Id") == "embedded-device"
                return web.json_response({"data": {"token": embedded_renewed}})
            assert request.headers.get("Authorization") == "Bearer login-token"
            assert request.headers.get("X-Device-Id") == "initial-device"
            assert request.headers.get("Content-Type") == "application/json"
            return web.json_response({"data": {
                "token": "rotated-token", "deviceToken": "rotated-device",
            }})
        if request.path.startswith("/1/evse-controllers/") and request.path != "/1/evse-controllers/mine":
            controller_id = "private/controller?id"
            base_path = "/1/evse-controllers/private%2Fcontroller%3Fid"
            assert request.headers.get("Authorization") == "Bearer new-token"
            if request.method == "GET":
                assert request.raw_path == base_path
                return web.json_response({"data": {
                    "id": controller_id, "connectorStatus": {
                        "1": {"connectorId": 1, "ocppConnectorId": 7, "ocppEvseId": 2},
                    },
                }})
            assert request.method == "POST"
            assert request.raw_path == base_path + "/action"
            payload = await request.json()
            expected = {
                "method": "UnlockConnector", "evseControllerId": controller_id,
                "ocppConnectorId": "7",
            }
            if "ocppEvseId" in payload:
                expected["ocppEvseId"] = 2
            assert payload == expected
            if unlock_status != 200:
                return web.json_response({"error": "private-unlock-error"}, status=unlock_status)
            return web.json_response({"data": {"executionId": "private-execution"}})
        if request.path == "/hint":
            return web.json_response({"data": {}}, headers={"X-Token-Status": "refresh"})
        if request.path == "/slow-old-hint":
            slow_started.set()
            await finish_slow.wait()
            return web.json_response({"data": {}}, headers={"X-Token-Status": "refresh"})
        if request.path == "/1/remote-sessions/msp":
            assert request.method == "POST"
            assert await request.json() == {
                "connectorId": "1", "evseUid": "uid", "locationId": "location",
                "paymentType": "TOKEN", "tokenId": "private-token-id",
            }
            return web.json_response({"error": {"message": "private"}}, status=500)
        if request.path.endswith("/stop"):
            assert request.method == "POST"
            assert request.raw_path == "/1/remote-sessions/msp/private%2Fsession%3Fid/stop"
            return web.json_response({"data": {}})
        reads = {
            "/1/active-sessions/mine": ("POST", {"limit": 50, "statuses": [
                "ACTIVE", "PENDING", "CONGESTED", "IDLING", "RESERVATION",
            ]}, [{"status": "ACTIVE", "kwh": 12.3}]),
            "/1/remote-sessions/msp/mine": ("GET", None, []),
            "/1/cards/mine": ("GET", None, [{"token": {"visualNumber": "private-card-number"}}]),
            "/1/evse-controllers/mine": ("POST", {"limit": 100}, [{"locationId": "location"}]),
            "/1/map/locations": ("POST", {"ids": ["location"]}, [{"id": "location"}]),
        }
        if request.path in reads:
            method, payload, data = reads[request.path]
            assert request.method == method
            if payload is not None:
                assert await request.json() == payload
            if request.path == "/1/map/locations":
                assert request.headers.get("Authorization") is None
            else:
                assert request.headers.get("Authorization") == "Bearer new-token"
            return web.json_response({"data": data})
        raise web.HTTPNotFound()

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", route)
    runner = web.AppRunner(app)
    await runner.setup()
    server = web.TCPSite(runner, "127.0.0.1", 0)
    await server.start()
    port = server._server.sockets[0].getsockname()[1]
    cpo_app = web.Application()
    cpo_app.router.add_route("*", "/{path:.*}", route)
    cpo_runner = web.AppRunner(cpo_app)
    await cpo_runner.setup()
    cpo_server = web.TCPSite(cpo_runner, "127.0.0.1", 0)
    await cpo_server.start()
    cpo_port = cpo_server._server.sockets[0].getsockname()[1]
    try:
        with (patch.object(api, "API_URL", f"http://127.0.0.1:{port}"),
              patch.object(api, "CPO_API_URL", f"http://127.0.0.1:{cpo_port}"),
              TestCase().assertLogs(api.__name__, level="DEBUG") as captured):
            async with ClientSession() as session:
                imported = api.EFluxClient(session, embedded_token)
                assert imported.device_token == "embedded-device"
                assert await imported.refresh() == (embedded_renewed, "embedded-rotated-device")
                explicit = api.EFluxClient(session, embedded_token, "explicit-device")
                assert explicit.device_token == "explicit-device"
                for claims in ([], {"deviceToken": None}, {"deviceToken": 123}, {"deviceToken": ""}):
                    assert api.EFluxClient(session, session_token(claims)).device_token is None
                for malformed in ("not-a-jwt", "header.invalid!.signature"):
                    assert api.EFluxClient(session, malformed).device_token is None
                signed_in = api.EFluxClient(session)
                assert await signed_in.login("embedded", "password") == embedded_token
                assert signed_in.device_token == "embedded-device"
                client = api.EFluxClient(session, device_token="initial-device")
                assert await client.login("test", "password") == "login-token"
                await client.validate()
                await client.request("GET", "/hint", auth=False)
                assert not client.refresh_requested
                await client.request("GET", "/hint")
                assert client.refresh_requested
                assert await client.refresh() == ("rotated-token", "rotated-device")
                assert not client.refresh_requested
                client.token = "old-token"
                client.device_token = "old-device"
                old_request = asyncio.create_task(client.request("GET", "/slow-old-hint"))
                await slow_started.wait()
                client.token = "new-token"
                client.device_token = "new-device"
                client.refresh_requested = False
                finish_slow.set()
                await old_request
                assert client.token == "new-token"
                assert client.device_token == "new-device"
                assert not client.refresh_requested
                assert await client.async_get_active_sessions() == [{"status": "ACTIVE", "kwh": 12.3}]
                assert await client.async_get_remote_sessions() == []
                assert await client.async_get_cards() == [{"token": {"visualNumber": "private-card-number"}}]
                assert await client.async_get_controllers() == [{"locationId": "location"}]
                assert await client.async_get_charge_points(["location"]) == [{"id": "location"}]
                page = await client.async_get_session_history("private-location")
                assert page.total == 1 and page.skip == 0 and page.limit == 20
                assert page.records[0]["id"] == "private-session"
                details = await client.async_get_session_details("private-session")
                assert details["kwh"] == 12.3
                search_case = "unwrapped"
                assert await client.async_get_session_details("private-session") == details
                search_case = "ok"
                controllers = await client.async_get_tariff("private-location")
                assert len(controllers) == 21
                assert controllers[0]["costSettings"][0]["pricePerKwh"] == 0.55
                controller = await client.async_get_controller("private/controller?id")
                assert controller["connectorStatus"]["1"]["ocppConnectorId"] == 7
                for evse_id in (2, None):
                    receipt = await client.async_unlock_connector(
                        controller_id="private/controller?id", ocpp_connector_id="7",
                        ocpp_evse_id=evse_id,
                    )
                    assert receipt["executionId"] == "private-execution"
                unlock_status = 500
                try:
                    await client.async_unlock_connector(
                        controller_id="private/controller?id", ocpp_connector_id="7", ocpp_evse_id=2,
                    )
                except api.EFluxRequestError as err:
                    assert err.status == 500
                else:
                    raise AssertionError("Expected unlock failure")
                for case in ("403", "404", "429", "503", "malformed", "bad-pagination"):
                    search_case = case
                    try:
                        await client.async_get_session_history("private-location")
                    except api.EFluxRequestError as err:
                        assert err.status == int(case)
                        if case == "429":
                            assert err.retry_after == 120
                    except api.EFluxError:
                        assert case in ("malformed", "bad-pagination")
                    else:
                        raise AssertionError(f"Expected optional resource failure: {case}")
                search_case = "ok"
                await client.async_stop_session("private/session?id")
                for code in (401, 403, 404, 429, 503):
                    expected = api.EFluxAuthError if code in (401, 403) else api.EFluxRequestError
                    try:
                        await client.request("GET", f"/1/cards/mine?case={code}&secret=private-query")
                    except expected as err:
                        if isinstance(err, api.EFluxRequestError):
                            assert err.status == code
                    else:
                        raise AssertionError(f"Expected HTTP {code} failure")
                for case in ("malformed", "missing-data"):
                    try:
                        await client.request("GET", f"/1/cards/mine?case={case}")
                    except api.EFluxError:
                        pass
                    else:
                        raise AssertionError(f"Expected {case} failure")
                try:
                    await client.async_start_session(
                        connector_id="1", evse_uid="uid", location_id="location",
                        token_id="private-token-id",
                    )
                except api.EFluxRequestError as err:
                    assert err.status == 500
                    assert "private" not in str(err)
                else:
                    raise AssertionError("Expected 500")
                for account in ("verification", "mfa"):
                    try:
                        await client.login(account, "password")
                    except api.EFluxVerificationRequired:
                        pass
                    else:
                        raise AssertionError(f"{account} must require verification")
        assert sum(path == "/1/remote-sessions/msp" for _, path, *_ in seen) == 1
        assert sum(path.endswith("/action") for _, path, *_ in seen) == 3
        assert any(path == "/1/auth/refresh" for _, path, *_ in seen)
        logs = "\n".join(captured.output)
        for secret in (
            "login-token", "rotated-token", "initial-device", "rotated-device",
            "old-token", "new-token", "old-device", "new-device", "password",
            "embedded-device", "embedded-rotated-device", embedded_token, embedded_renewed,
            "Authorization", "private", "?case=", "&secret=",
        ):
            assert secret not in logs, f"Sensitive value found in debug logging: {secret}"
        assert "path=/1/remote-sessions/msp/{session_id}/stop" in logs
        assert "path=/2/locations/cpo/{location_id}/sessions/search/fast" in logs
        assert "path=/2/locations/cpo/{location_id}/evse-controllers/search" in logs
        assert "path=/2/sessions/cpo/mine/{session_id}" in logs
        assert "path=/1/evse-controllers/{controller_id} status=200" in logs
        assert "path=/1/evse-controllers/{controller_id}/action status=500" in logs
        assert "path=<unmapped>" in logs
        assert "top_level_keys=['data', '<redacted>']" in logs
        assert "path=/1/active-sessions/mine status=200 top_level_keys=['data'] records=1" in logs
        assert "path=/1/remote-sessions/msp/mine status=200 top_level_keys=['data'] records=0" in logs
        for code in (401, 403, 404, 429, 503):
            assert f"path=/1/cards/mine status={code}" in logs
        print("API methods, paired refresh, HTTP failures, malformed JSON and private debug logging checked.")
    finally:
        await cpo_runner.cleanup()
        await runner.cleanup()


asyncio.run(main())
