"""Clients for the User Service and the Activity Service (their public APIs, called over the
internal network, not through Kong).

The caller's validated access token is relayed: those services authorize the request exactly
as for the user, so the Training Plan Service can only read the caller's own data and needs no
extra privileges. Responses are reduced to the fields plan generation needs.
"""

from __future__ import annotations

import logging
from datetime import date

import httpx

from app.core.config import Settings
from app.core.errors import ServiceError
from app.domain.context import ActivityRecord, Preferences, Unavailability

logger = logging.getLogger(__name__)
MAX_ACTIVITY_PAGES = 10


class ServiceClients:
    def __init__(self, settings: Settings, http: httpx.Client) -> None:
        self.user_url = settings.user_service_url.rstrip("/")
        self.activity_url = settings.activity_service_url.rstrip("/")
        self.http = http

    def _get(self, service: str, url: str, token: str, params: dict | None = None) -> object:
        try:
            response = self.http.get(
                url, params=params, headers={"Authorization": f"Bearer {token}"}
            )
        except httpx.HTTPError as exc:
            logger.warning("%s unreachable: %s", service, type(exc).__name__)
            raise ServiceError(
                503,
                f"The {service} is not reachable right now; try again shortly.",
                code="dependency_unavailable",
                headers={"Retry-After": "10"},
            ) from None
        if response.status_code in (401, 403):
            raise ServiceError(
                response.status_code, f"The {service} refused the request.", code="dependency_auth"
            )
        if response.status_code != 200:
            logger.warning("%s answered HTTP %s", service, response.status_code)
            raise ServiceError(502, f"The {service} returned an error.", code="dependency_error")
        return response.json()

    def preferences(self, token: str) -> Preferences:
        data = self._get("User Service", f"{self.user_url}/v1/me/preferences", token)
        assert isinstance(data, dict)
        return Preferences(
            experience_level=data.get("experience_level"),
            training_days=data.get("training_days") or [],
            long_run_day=data.get("long_run_day"),
            weekly_run_count=data.get("weekly_run_count"),
        )

    def unavailability(self, token: str) -> list[Unavailability]:
        data = self._get("User Service", f"{self.user_url}/v1/me/unavailability", token)
        assert isinstance(data, list)
        return [
            Unavailability(start_date=item["start_date"], end_date=item["end_date"])
            for item in data
        ]

    def activities(self, token: str, date_from: date, date_to: date) -> list[ActivityRecord]:
        records: list[ActivityRecord] = []
        for page in range(1, MAX_ACTIVITY_PAGES + 1):
            data = self._get(
                "Activity Service",
                f"{self.activity_url}/v1/activities",
                token,
                {
                    "page": page,
                    "page_size": 100,
                    "date_from": date_from.isoformat(),
                    "date_to": date_to.isoformat(),
                },
            )
            assert isinstance(data, dict)
            items = data.get("items") or []
            for item in items:
                records.append(
                    ActivityRecord(
                        local_date=item["local_date"],
                        distance_m=item.get("distance_m") or 0,
                        moving_duration_s=item.get("moving_duration_s"),
                        elapsed_duration_s=item.get("elapsed_duration_s"),
                        average_pace_s_per_km=item.get("average_pace_s_per_km"),
                        average_heart_rate=item.get("average_heart_rate"),
                        source=item.get("source") or "unknown",
                    )
                )
            if len(items) < 100:
                break
        return records
