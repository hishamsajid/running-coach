import base64
import json
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import httpx

logger = logging.getLogger(__name__)

from config import get_config


class GarminClient:
    """HTTP client for the Garmin Connect Personal API.

    Docs: https://developer.garmin.com/gc-developer-program/personal/swagger-docs/
    Dates are YYYY-MM-DD strings in the athlete's local calendar.
    """

    BASE_URL = "https://personal.connectapi.garmin.com"
    TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"

    # Garmin documents a 24-hour token lifetime; used if the token's expiry can't be read
    _DEFAULT_TOKEN_LIFETIME = 24 * 3600

    def __init__(self):
        self._api_key = get_config().garmin_api_key
        if not self._api_key:
            raise RuntimeError("GARMIN_API_KEY is not set")
        self._http = httpx.Client(base_url=self.BASE_URL, timeout=30)
        self._access_token: str | None = None
        self._expires_at = 0.0

    def _fetch_token(self):
        """Exchange the API key for an access token (there are no refresh tokens)."""
        resp = self._http.post(
            self.TOKEN_PATH, headers={"Authorization": f"ApiKey {self._api_key}"}
        )
        if resp.status_code in (401, 403):
            raise RuntimeError(
                "Garmin rejected the API key. It may be invalid, deleted or expired: "
                "create a new one in Garmin Connect and update GARMIN_API_KEY."
            )
        self._check(resp)

        # The body is the bare token (a JWT) as plain text, not JSON
        token = resp.text.strip()
        if token.count(".") != 2:
            # Don't include the body: it may contain a secret
            raise RuntimeError("Unexpected Garmin token response format")
        self._access_token = token
        self._expires_at = self._token_expiry(token)

    @classmethod
    def _token_expiry(cls, token: str) -> float:
        """Read the expiry from the JWT payload, falling back to 24 hours from now."""
        try:
            payload = token.split(".")[1]
            payload += "=" * (-len(payload) % 4)
            return float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
        except (ValueError, KeyError, TypeError):
            return time.time() + cls._DEFAULT_TOKEN_LIFETIME

    @staticmethod
    def _check(resp: httpx.Response):
        if resp.status_code == 429:
            raise RuntimeError("Garmin rate limit reached. Try again in a few minutes.")
        resp.raise_for_status()

    def _request(self, path: str, **params) -> httpx.Response:
        # Renew if the token expires within 5 minutes
        if time.time() > self._expires_at - 300:
            self._fetch_token()

        params = {k: v for k, v in params.items() if v is not None}
        for attempt in range(2):
            resp = self._http.get(
                path,
                headers={"Authorization": f"Bearer {self._access_token}"},
                params=params,
            )
            if resp.status_code == 401 and attempt == 0:
                logger.warning("Garmin access token rejected, requesting a new one")
                self._fetch_token()
                continue
            break
        self._check(resp)
        return resp

    def _get(self, path: str, **params) -> dict | list | None:
        resp = self._request(path, **params)
        # Days without data can come back with an empty body
        return resp.json() if resp.content else None

    # Profile

    def get_user_settings(self) -> dict | None:
        return self._get("/userprofile-service/userprofile/settings")

    def get_heart_rate_zones(self) -> list | None:
        return self._get("/biometric-service/heartRateZones/v2")

    def get_weights(self, start_date: str, end_date: str) -> list | None:
        return self._get(f"/weight-service/weight/all/{start_date}/{end_date}")

    # Activities

    def list_activities(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        limit: int = 10,
        start: int = 0,
        activity_type: str | None = None,
    ) -> list | None:
        return self._get(
            "/activitylist-service/activities/search/activities",
            startDate=start_date,
            endDate=end_date,
            limit=limit,
            start=start,
            activityType=activity_type,
        )

    def get_activity(self, activity_id: int) -> dict | None:
        return self._get(f"/activity-service/activity/{activity_id}")

    def download_activity(self, activity_id: int) -> bytes:
        """Return the original recording as zip bytes (usually holding a FIT file)."""
        return self._request(f"/download-service/files/activity/{activity_id}").content

    # Recovery

    def get_sleep(self, start_date: str, end_date: str) -> list | None:
        return self._get(
            "/sleep-service/sleep/dailySleepSummariesByDate",
            startDate=start_date,
            endDate=end_date,
        )

    def get_hrv(self, start_date: str, end_date: str) -> dict | None:
        return self._get(f"/hrv-service/hrv/daily/{start_date}/{end_date}")

    def get_daily_summaries(self, start_date: str, end_date: str) -> dict | None:
        return self._get(
            "/usersummary-service/v2/dailysummaries",
            startDate=start_date,
            endDate=end_date,
        )

    def get_vo2max(self, start_date: str, end_date: str) -> list | None:
        return self._get(
            f"/metrics-service/metrics/maxmet/daily/{start_date}/{end_date}"
        )
