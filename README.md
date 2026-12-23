# Running Coach

An AI-powered running coach that connects to your Strava account and gives data-driven training advice via a Telegram bot or CLI. Powered by Claude (Anthropic) and the Strava API.

## Features

- Analyses your actual Strava training history before giving advice
- Flags injury risk patterns (volume spikes, too many hard days, no recovery)
- Suggests specific workouts with targets (pace, distance, rest intervals)
- Remembers facts about you across conversations (goals, injury history, preferences)
- Persists conversation history and memory in PostgreSQL across bot restarts
- Available via Telegram bot (hosted) or CLI (local)

## Architecture

```
bot.py / cli.py              ← entry points
coach/agent.py               ← CoachSession: Claude agent + MCP + memory (used by bot)
coach/cli.py                 ← CLI-specific agent loop
coach/prompts.py             ← shared system prompt used by both interfaces
db.py                        ← PostgreSQL connection pool + history/memory CRUD
strava_mcp/server.py         ← MCP server exposing Strava as tools (subprocess)
strava_mcp/strava_client.py  ← Strava API HTTP client
config.py                    ← credentials + token management
auth.py                      ← one-time Strava OAuth flow
```

Claude calls Strava tools via the [Model Context Protocol (MCP)](https://modelcontextprotocol.io). The MCP server runs as a subprocess communicating over stdio.

Conversation history and athlete memory are persisted per chat in PostgreSQL (when `DATABASE_URL` is set) so context survives bot restarts and redeployments. Falls back to in-memory if no database is configured.

## Prerequisites

- Python 3.11+
- A [Strava account](https://www.strava.com) with activities logged
- An [Anthropic API key](https://console.anthropic.com)
- A Telegram bot token (for the bot; optional for CLI-only use)
- PostgreSQL database (optional — for persistent chat history; see the Docker Compose setup below)

## Setup

### 1. Clone and install dependencies

```bash
git clone <repo-url>
cd running-coach
python -m venv venv
source venv/bin/activate  # Windows: venv\Scripts\activate
pip install -r requirements.txt
```

### 2. Create a Strava app

1. Go to [strava.com/settings/api](https://www.strava.com/settings/api)
2. Create a new application
3. Set **Authorization Callback Domain** to `localhost`
4. Note your **Client ID** and **Client Secret**

### 3. Create a Telegram bot (optional — skip if using CLI only)

1. Message [@BotFather](https://t.me/BotFather) on Telegram
2. Send `/newbot` and follow the prompts
3. Copy the bot token
4. Message [@userinfobot](https://t.me/userinfobot) to get your Telegram user ID

### 4. Configure environment variables

```bash
cp .env.example .env
```

Edit `.env` and fill in the required values:

```env
ANTHROPIC_API_KEY=""         # console.anthropic.com
STRAVA_CLIENT_ID=""          # strava.com/settings/api
STRAVA_CLIENT_SECRET=""      # strava.com/settings/api
TELEGRAM_BOT_TOKEN=""        # from @BotFather
TELEGRAM_ALLOWED_USER_ID=""  # from @userinfobot
```

`POSTGRES_PASSWORD` and `TZ` are only needed for the Docker Compose deployment — see the deploying section below.

### 5. Authenticate with Strava

```bash
python auth.py
```

This opens a browser for OAuth authorisation and saves tokens to `.tokens.json`.

## Running

### Telegram bot

```bash
python bot.py
```

Send your bot a message on Telegram.

| Command | Description |
|---|---|
| `/reset` | Clear conversation history and start fresh |
| `/memory` | View what the bot remembers about you |
| `/clearmemory` | Wipe all stored memory facts |

### CLI

```bash
python cli.py
```

Type your questions at the prompt. Type `quit` to exit.

## Deploying with Docker Compose

Runs the bot on your own server, using a PostgreSQL container that other apps can share:

```
~/stack/postgres/        # shared PostgreSQL
~/apps/running-coach/    # this repo
```

The two are separate Compose projects connected by a Docker network called `infra`. The bot polls Telegram, so no inbound ports or domain are needed. Only run one copy of the bot per Telegram token.

### 1. Create the shared network

```bash
docker network create infra
```

### 2. Set up PostgreSQL

```bash
mkdir -p ~/stack/postgres && cd ~/stack/postgres
echo "POSTGRES_PASSWORD=$(openssl rand -hex 24)" > .env   # admin password; run once only
chmod 600 .env
```

Create `~/stack/postgres/docker-compose.yml`:

```yaml
name: postgres
services:
  postgres:
    image: postgres:17
    restart: unless-stopped
    environment:
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD}
    volumes:
      - pgdata:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -h 127.0.0.1 -U postgres"]
      interval: 5s
      retries: 10
    networks: [infra]
volumes:
  pgdata:
networks:
  infra:
    external: true
```

```bash
docker compose up -d --wait
```

### 3. Configure the bot

```bash
git clone <repo-url> ~/apps/running-coach
cd ~/apps/running-coach
cp .env.example .env
echo '{"access_token": null, "refresh_token": null, "expires_at": 0}' > .tokens.json
chmod 600 .env .tokens.json
```

Fill in `.env`, including `TZ` and `POSTGRES_PASSWORD`. This is the password for the bot's own database user, not the admin password above. Use letters and digits only, for example from `openssl rand -hex 24`.

`.tokens.json` must exist before the first start, and be owned by uid 1000, which the container runs as.

### 4. Create the bot's database

```bash
PW=$(grep ^POSTGRES_PASSWORD .env | cut -d'"' -f2)
docker exec postgres-postgres-1 psql -U postgres -c "CREATE USER coach PASSWORD '$PW'"
docker exec postgres-postgres-1 psql -U postgres -c "CREATE DATABASE coach OWNER coach"
docker exec postgres-postgres-1 psql -U postgres -c "REVOKE CONNECT ON DATABASE coach FROM PUBLIC"
```

### 5. Authenticate with Strava

From a computer with a browser, connect with the callback port forwarded:

```bash
ssh -L 8282:127.0.0.1:8282 <user>@<server>
```

Then, on the server:

```bash
cd ~/apps/running-coach
docker compose build
docker compose run --rm auth
```

Open the printed URL in your browser and approve access. Tokens are saved to `.tokens.json` and refreshed automatically.

### 6. Start

```bash
docker compose up -d
docker compose logs bot | grep "Database pool initialised"
```

The bot waits for PostgreSQL, then creates its tables on first startup. Both containers restart after a reboot.

### Updating

```bash
cd ~/apps/running-coach
git pull && docker compose up -d --build
```

### Backups

```bash
docker exec postgres-postgres-1 pg_dump -U postgres coach > coach-backup.sql
```

## Project Structure

```
running-coach/
├── auth.py                      # One-time Strava OAuth flow
├── cli.py                       # CLI entry point
├── bot.py                       # Telegram bot entry point
├── config.py                    # Credential + token management
├── Procfile                     # Start command for Procfile-based hosts
├── Dockerfile                   # Bot container image
├── docker-compose.yml           # Bot service for self-hosting
├── requirements.txt
├── .env.example                 # Environment variable template
├── db.py                        # PostgreSQL connection pool + history/memory CRUD
├── coach/
│   ├── agent.py                 # CoachSession: Claude agent + MCP + memory (used by bot)
│   ├── cli.py                   # CLI agent loop
│   └── prompts.py               # Shared system prompt
└── strava_mcp/
    ├── server.py                # MCP server (Strava tools)
    └── strava_client.py         # Strava API HTTP client
```

## Available Strava Tools

The MCP server exposes these tools to Claude:

| Tool | Description |
|---|---|
| `get_current_timestamp` | Current Unix timestamp — used to compute date ranges for activity queries |
| `get_athlete` | Athlete profile (name, weight, FTP, measurement preference) |
| `get_athlete_stats` | Recent, YTD, and lifetime run totals |
| `get_athlete_zones` | Configured HR and power zones |
| `list_activities` | Paginated activity list with filtering by date range |
| `get_activity` | Full activity details including splits and best efforts |
| `get_activity_laps` | Lap-by-lap breakdown (useful for intervals) |
| `get_activity_zones` | HR and pace zone distribution for an activity |
| `save_memory` | Persist an important fact about the athlete across conversations |

## Roadmap

### Planned: move from Strava to Garmin

The plan is to replace Strava with Garmin's official [Personal API](https://developer.garmin.com/gc-developer-program/personal/personal-api/) as the source of training data.

- **Why:** Strava can mark an API app as inactive, reportedly when its owner has no paid subscription. Requests then fail with `403 Forbidden` and `"code": "Inactive"`. Garmin's API also offers health data alongside activities.
- **What changes:** the Strava client, MCP tools and OAuth login, plus the related config and prompt text. Telegram, Claude, PostgreSQL and athlete memory stay the same.
- **Still to confirm:** whether splits, laps and heart rate zones are available, and how far back the history goes.

Until then, the bot needs an active Strava API app.
