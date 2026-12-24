import json
import os
from pathlib import Path
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).parent
TOKENS_FILE = PROJECT_ROOT / ".tokens.json"

load_dotenv(PROJECT_ROOT / ".env")

# Data sources and their display names
SOURCE_NAMES = {"strava": "Strava", "garmin": "Garmin"}

SOURCE_SETUP_HELP = (
    "Set up at least one data source:\n"
    "  Garmin: set GARMIN_API_KEY in .env\n"
    "  Strava: set STRAVA_CLIENT_ID and STRAVA_CLIENT_SECRET in .env, then run: python auth.py"
)


class Config:
    def __init__(self):
        self.anthropic_api_key = os.environ["ANTHROPIC_API_KEY"]
        # Each data source is optional; see available_sources()
        self.client_id = os.environ.get("STRAVA_CLIENT_ID")
        self.client_secret = os.environ.get("STRAVA_CLIENT_SECRET")
        self.garmin_api_key = os.environ.get("GARMIN_API_KEY")
        self._load_tokens()

    def available_sources(self) -> list[str]:
        """Return the data sources that are fully configured."""
        sources = []
        if (
            self.client_id
            and self.client_secret
            and self.access_token
            and self.refresh_token
        ):
            sources.append("strava")
        if self.garmin_api_key:
            sources.append("garmin")
        return sources

    def default_source(self) -> str | None:
        """Return DEFAULT_SOURCE if it is configured, else the first available source."""
        sources = self.available_sources()
        preferred = os.environ.get("DEFAULT_SOURCE", "").strip().lower()
        if preferred in sources:
            return preferred
        return sources[0] if sources else None

    def _load_tokens(self):
        if TOKENS_FILE.exists():
            data = json.loads(TOKENS_FILE.read_text())
            self.access_token = data["access_token"]
            self.refresh_token = data["refresh_token"]
            self.token_expires_at = data["expires_at"]
        else:
            # Fall back to env vars (e.g. Railway — no local tokens file)
            self.access_token = os.environ.get("STRAVA_ACCESS_TOKEN")
            self.refresh_token = os.environ.get("STRAVA_REFRESH_TOKEN")
            self.token_expires_at = int(os.environ.get("STRAVA_TOKEN_EXPIRES_AT", 0))

    def update_tokens(self, access_token: str, refresh_token: str, expires_at: int):
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.token_expires_at = expires_at
        TOKENS_FILE.write_text(
            json.dumps(
                {
                    "access_token": access_token,
                    "refresh_token": refresh_token,
                    "expires_at": expires_at,
                },
                indent=2,
            )
        )


_config: Config | None = None


def get_config() -> Config:
    global _config
    if _config is None:
        _config = Config()
    return _config
