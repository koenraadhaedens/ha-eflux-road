"""E-Flux session API. Never log credentials, token IDs or raw responses."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import logging
import re
from typing import Any
from urllib.parse import quote

from aiohttp import ClientError, ClientSession

from .const import API_URL, CPO_API_URL, PROVIDER

_LOGGER = logging.getLogger(__name__)
_ENDPOINTS = {
    "login": "/1/auth/login",
    "validate": "/1/auth/whoami",
    "refresh": "/1/auth/refresh",
    "cards": "/1/cards/mine",
    "controllers": "/1/evse-controllers/mine",
    "controller": "/1/evse-controllers/{controller_id}",
    "unlock_connector": "/1/evse-controllers/{controller_id}/action",
    "charge_points": "/1/map/locations",
    "active_sessions": "/1/active-sessions/mine",
    "remote_sessions": "/1/remote-sessions/msp/mine",
    "start_session": "/1/remote-sessions/msp",
    "stop_session": "/1/remote-sessions/msp/{session_id}/stop",
    "history": "/2/locations/cpo/{location_id}/sessions/search/fast",
    "details": "/2/sessions/cpo/mine/{session_id}",
    "tariff": "/2/locations/cpo/{location_id}/evse-controllers/search",
}
_SAFE_RESPONSE_KEYS = {
    "data", "error", "meta", "pagination", "total", "count", "limit", "offset",
    "id", "kwh", "durationSeconds", "startedAt", "endedAt", "status", "currency",
    "energyCosts", "timeCosts", "startCosts", "idleCosts", "totalCost", "totalPrice",
    "externalCalculatedPrice", "externalCalculatedPriceIncVat", "reimbursementAmount",
    "vatInfo", "driverVatInfo", "rawRecord", "sync",
}


def session_claims(token: str | None) -> dict[str, Any]:
    """Decode session metadata, not proof of authentication; the API validates it."""
    if not isinstance(token, str):
        return {}
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (ValueError, IndexError, TypeError):
        return {}
    return claims if isinstance(claims, dict) else {}


def session_device_token(token: str | None) -> str | None:
    """Recover Road's paired renewal credential from a bare session JWT."""
    value = session_claims(token).get("deviceToken")
    return value if isinstance(value, str) and value.strip() else None


def _safe_path(path: str) -> str:
    """Log only known routes, never query values or resource identifiers."""
    path = path.split("?", 1)[0].split("#", 1)[0]
    if path in _ENDPOINTS.values():
        return path
    for template in _ENDPOINTS.values():
        pattern = re.escape(template)
        pattern = pattern.replace(r"\{session_id\}", r"[^/]+")
        pattern = pattern.replace(r"\{location_id\}", r"[^/]+")
        pattern = pattern.replace(r"\{controller_id\}", r"[^/]+")
        if re.fullmatch(pattern, path):
            return template
    return "<unmapped>"


@dataclass(frozen=True)
class EFluxPage:
    """A validated search page; metadata must not be discarded."""

    records: list[dict[str, Any]]
    total: int
    limit: int
    skip: int


class EFluxError(Exception):
    """An E-Flux request failed."""


class EFluxAuthError(EFluxError):
    """The session cannot be used."""


class EFluxVerificationRequired(EFluxAuthError):
    """Human verification or additional authentication is required."""


class EFluxRequestError(EFluxError):
    """A request failed with an HTTP status."""

    def __init__(self, status: int, retry_after: float | None = None) -> None:
        super().__init__(f"E-Flux returned HTTP {status}")
        self.status = status
        self.retry_after = retry_after


class EFluxClient:
    """Minimal client with explicit request boundaries."""

    def __init__(
        self,
        session: ClientSession,
        token: str | None = None,
        device_token: str | None = None,
    ) -> None:
        self._session = session
        self.token = token
        # Road's dashboard pairs its bearer session with this rotating device
        # credential. It is deliberately kept separate from the JWT because
        # both values rotate together after a successful refresh.
        self.device_token = device_token or session_device_token(token)
        self.refresh_requested = False

    async def request(
        self, method: str, path: str, *, payload: dict[str, Any] | None = None,
        auth: bool = True, json_content_type: bool = False,
        include_meta: bool = False, optional: bool = False,
    ) -> Any:
        headers = {"Accept": "application/json", "Provider": PROVIDER, "X-Source": "dashboard"}
        request_token = self.token if auth else None
        if request_token:
            headers["Authorization"] = f"Bearer {request_token}"
        if isinstance(self.device_token, str) and self.device_token:
            headers["X-Device-Id"] = self.device_token
        if json_content_type:
            # The dashboard sends this header for its otherwise empty refresh
            # request. Keep the wire format compatible without logging either
            # credential or a response body.
            headers["Content-Type"] = "application/json"
        status = None
        data = None
        base_url = CPO_API_URL if path.startswith("/2/") else API_URL
        try:
            async with asyncio.timeout(15):
                async with self._session.request(
                    method, base_url + path, headers=headers, json=payload,
                    allow_redirects=False,
                ) as response:
                    status = response.status
                    if status == 403 and optional:
                        raise EFluxRequestError(status)
                    if status == 403 and "json" not in response.headers.get("Content-Type", ""):
                        raise EFluxVerificationRequired("E-Flux requires browser verification")
                    if status in (401, 403):
                        raise EFluxAuthError("E-Flux authentication failed")
                    if status >= 400:
                        retry_after = None
                        if status == 429:
                            value = response.headers.get("Retry-After", "")
                            if value.isascii() and value.isdigit() and len(value) <= 10:
                                retry_after = float(value)
                            elif value:
                                try:
                                    retry_at = parsedate_to_datetime(value)
                                    if retry_at.tzinfo is not None:
                                        retry_after = max(
                                            0, (retry_at - datetime.now(timezone.utc)).total_seconds(),
                                        )
                                except (TypeError, ValueError, OverflowError):
                                    pass
                        raise EFluxRequestError(status, retry_after)
                    try:
                        data = await response.json()
                    except (ValueError, ClientError):
                        raise EFluxError("Invalid E-Flux response") from None
                    if not isinstance(data, dict) or ("data" not in data and not include_meta):
                        raise EFluxError("Unexpected E-Flux response")
                    # A late response for an old token must not make a newer
                    # session refresh again. Do not react to the refresh
                    # endpoint itself either.
                    if (request_token and request_token == self.token
                            and path != _ENDPOINTS["refresh"]
                            and response.headers.get("X-Token-Status", "").lower() == "refresh"):
                        self.refresh_requested = True
                    return data if include_meta else data["data"]
        except (ClientError, TimeoutError):
            raise EFluxError("E-Flux request failed") from None
        finally:
            keys = None
            records = None
            if isinstance(data, dict):
                keys = sorted(_SAFE_RESPONSE_KEYS.intersection(data))
                if any(key not in _SAFE_RESPONSE_KEYS for key in data):
                    keys.append("<redacted>")
                if isinstance(data.get("data"), list):
                    records = len(data["data"])
            _LOGGER.debug(
                "E-Flux HTTP method=%s path=%s status=%s top_level_keys=%s records=%s",
                method if method in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"} else "<redacted>",
                _safe_path(path), status, keys, records,
            )

    async def async_get_active_sessions(self) -> Any:
        """Read the existing account overview with its safety-critical filter."""
        return await self.request(
            "POST", _ENDPOINTS["active_sessions"],
            payload={"limit": 50, "statuses": [
                "ACTIVE", "PENDING", "CONGESTED", "IDLING", "RESERVATION",
            ]},
        )

    async def async_get_remote_sessions(self) -> Any:
        """Read remote-start records, not historical billing transactions."""
        return await self.request("GET", _ENDPOINTS["remote_sessions"])

    async def async_get_cards(self) -> Any:
        """Read account charge cards."""
        return await self.request("GET", _ENDPOINTS["cards"])

    async def async_get_controllers(self) -> Any:
        """Read controllers used by the existing discovery flow."""
        return await self.request(
            "POST", _ENDPOINTS["controllers"], payload={"limit": 100},
        )

    async def async_get_controller(self, controller_id: str) -> dict[str, Any]:
        """Read fresh connector-to-OCPP identifiers before an unlock."""
        data = await self.request(
            "GET", _ENDPOINTS["controller"].format(controller_id=quote(controller_id, safe="")),
        )
        if not isinstance(data, dict) or data.get("id") != controller_id:
            raise EFluxError("Unexpected controller details")
        return data

    async def async_unlock_connector(
        self, *, controller_id: str, ocpp_connector_id: str, ocpp_evse_id: int | None,
    ) -> Any:
        """Request one unlock; acceptance does not confirm physical release."""
        payload: dict[str, Any] = {
            "method": "UnlockConnector",
            "evseControllerId": controller_id,
            "ocppConnectorId": ocpp_connector_id,
        }
        if ocpp_evse_id is not None:
            payload["ocppEvseId"] = ocpp_evse_id
        return await self.request(
            "POST", _ENDPOINTS["unlock_connector"].format(
                controller_id=quote(controller_id, safe=""),
            ),
            payload=payload,
        )

    async def async_get_charge_points(self, location_ids: list[str]) -> Any:
        """Read map locations containing EVSEs and connectors."""
        return await self.request(
            "POST", _ENDPOINTS["charge_points"],
            payload={"ids": location_ids}, auth=False,
        )

    async def _search_page(
        self, path: str, payload: dict[str, Any],
    ) -> EFluxPage:
        response = await self.request(
            "POST", path, payload=payload, include_meta=True, optional=True,
        )
        records, meta = response.get("data"), response.get("meta")
        if not isinstance(records, list) or not all(isinstance(item, dict) for item in records):
            raise EFluxError("Unexpected search records")
        if not isinstance(meta, dict) or not all(
            isinstance(meta.get(key), int) and not isinstance(meta[key], bool)
            for key in ("total", "limit", "skip")
        ):
            raise EFluxError("Unexpected search pagination")
        total, limit, skip = meta["total"], meta["limit"], meta["skip"]
        if (total < 0 or limit <= 0 or skip != payload["skip"]
                or len(records) > limit or skip + len(records) > total
                or (not records and skip < total)):
            raise EFluxError("Inconsistent search pagination")
        return EFluxPage(records, total, limit, skip)

    async def async_get_session_history(self, location_id: str, *, skip: int = 0) -> EFluxPage:
        """Read a captured CPO history page, retaining its pagination."""
        return await self._search_page(
            _ENDPOINTS["history"].format(location_id=quote(location_id, safe="")),
            {
                "sort": {"order": "desc", "field": "createdAt"},
                "skip": skip,
                "currencyConvertMode": "to-eur",
                "limit": 20,
                "paymentStatuses": [],
                "paymentFlows": [],
            },
        )

    async def async_get_session_details(self, session_id: str) -> dict[str, Any]:
        """Read captured CPO session details without retrying control requests."""
        response = await self.request(
            "GET", _ENDPOINTS["details"].format(session_id=quote(session_id, safe="")),
            optional=True, include_meta=True,
        )
        data = response["data"] if "data" in response else response
        if not isinstance(data, dict) or data.get("id") != session_id:
            raise EFluxError("Unexpected session details")
        return data

    async def async_get_tariff(self, location_id: str) -> list[dict[str, Any]]:
        """Read controller costSettings; never call the tariff-write endpoint."""
        path = _ENDPOINTS["tariff"].format(location_id=quote(location_id, safe=""))
        records: list[dict[str, Any]] = []
        skip = 0
        for _ in range(5):
            page = await self._search_page(path, {"limit": 20, "skip": skip})
            records.extend(page.records)
            skip += len(page.records)
            if skip >= page.total:
                return records
        raise EFluxError("Controller overview may be incomplete")

    async def async_start_session(
        self, *, connector_id: str, evse_uid: str, location_id: str, token_id: str,
    ) -> Any:
        """Send the existing control request; callers own all safety checks."""
        return await self.request("POST", _ENDPOINTS["start_session"], payload={
            "connectorId": connector_id,
            "evseUid": evse_uid,
            "locationId": location_id,
            "paymentType": "TOKEN",
            "tokenId": token_id,
        })

    async def async_stop_session(self, session_id: str) -> Any:
        """Send the existing stop request without adding retries."""
        return await self.request(
            "POST", _ENDPOINTS["stop_session"].format(
                session_id=quote(session_id, safe=""),
            ),
        )

    async def login(self, username: str, password: str) -> str:
        data = await self.request(
            "POST", _ENDPOINTS["login"],
            payload={"email": username, "password": password}, auth=False,
        )
        if not isinstance(data, dict):
            raise EFluxAuthError("Unexpected login response")
        if data.get("mfaRequired") or data.get("mfaEnrolment") or data.get("mfaVerifyEmail"):
            raise EFluxVerificationRequired("E-Flux requires additional verification")
        token = data.get("token")
        if not isinstance(token, str) or not token:
            raise EFluxAuthError("No session returned")
        self.token = token
        device_token = data.get("deviceToken", session_device_token(token))
        if isinstance(device_token, str) and device_token:
            self.device_token = device_token
        return token

    async def validate(self) -> Any:
        return await self.request("GET", _ENDPOINTS["validate"])

    async def refresh(self) -> tuple[str, str]:
        """Rotate the paired browser-session and device credentials."""
        if not self.token or not isinstance(self.device_token, str) or not self.device_token:
            raise EFluxAuthError("E-Flux session renewal needs a device credential")
        data = await self.request(
            "POST", _ENDPOINTS["refresh"], json_content_type=True,
        )
        if not isinstance(data, dict):
            raise EFluxAuthError("Unexpected session renewal response")
        token = data.get("token")
        rotated_device = data.get("deviceToken", session_device_token(token) or self.device_token)
        if not isinstance(token, str) or not token:
            raise EFluxAuthError("E-Flux did not return a renewed session")
        if not isinstance(rotated_device, str) or not rotated_device:
            raise EFluxAuthError("E-Flux did not return a usable device credential")
        self.token = token
        self.device_token = rotated_device
        self.refresh_requested = False
        return token, rotated_device
