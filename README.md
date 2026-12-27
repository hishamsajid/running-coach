# Running Coach

An AI-powered running coach that connects to your Garmin or Strava account and gives data-driven training advice via a Telegram bot or CLI. Powered by Claude (Anthropic) or your own Qwen model, the Garmin Connect Personal API and the Strava API.

## Features

- Analyses your actual training history before giving advice
- Works with Garmin, Strava or both, and switches between them with `/source`
- Works with Claude or a self-hosted Qwen model, and switches between them with `/model`
- With Garmin, also considers recovery: resting heart rate, stress, Body Battery, sleep and HRV
- Flags injury risk patterns (volume spikes, too many hard days, no recovery)
- Suggests specific workouts with targets (pace, distance, rest intervals)
- Remembers facts about you across conversations (goals, injury history, preferences)
- Persists conversation history and memory in PostgreSQL across bot restarts
- Available via Telegram bot (hosted) or CLI (local)

## Architecture

```
bot.py / cli.py              ← entry points
coach/agent.py               ← CoachSession: agent loop + MCP + memory (used by bot)
coach/cli.py                 ← CLI-specific agent loop
coach/models.py              ← sends requests to Claude or Qwen
coach/prompts.py             ← shared system prompt used by both interfaces
db.py                        ← PostgreSQL connection pool + history/memory CRUD
garmin_mcp/server.py         ← MCP server exposing Garmin as tools (subprocess)
garmin_mcp/garmin_client.py  ← Garmin Personal API HTTP client
garmin_mcp/fit.py            ← reads laps from Garmin activity recordings
strava_mcp/server.py         ← MCP server exposing Strava as tools (subprocess)
strava_mcp/strava_client.py  ← Strava API HTTP client
weather.py                   ← weather lookup shared by both MCP servers
config.py                    ← credentials + token management
auth.py                      ← one-time Strava OAuth flow
```

The model calls Garmin and Strava tools via the [Model Context Protocol (MCP)](https://modelcontextprotocol.io). Each configured source has its own MCP server, running as a subprocess that communicates over stdio.

Conversation history and athlete memory are persisted per chat in PostgreSQL (when `DATABASE_URL` is set) so context survives bot restarts and redeployments. Falls back to in-memory if no database is configured.

### Model

The coach uses Claude Sonnet 4.6 (`claude-sonnet-4-6`). The model name is set in `coach/models.py`.

It can also use a Qwen model that you host in [Ollama](https://ollama.com), through Ollama's Anthropic-compatible API. To set it up:

1. Pick a model that supports tools: `ollama show <model>` should list `tools` under Capabilities.
2. Give Ollama a context length of at least 32768, for example with `OLLAMA_CONTEXT_LENGTH=32768`. The default can be as low as 4k tokens, which is too small for the coach.
3. Set `OLLAMA_BASE_URL` and `OLLAMA_MODEL` in `.env`. If the bot runs in Docker, Ollama's container must share a network with it, and the URL uses the container's name.

Switching with `/model` keeps the conversation. If Qwen can't answer, the bot says so and never falls back to Claude by itself. The first reply after a quiet period can take minutes while Ollama loads the model.

## Prerequisites

- Python 3.11+
- A [Garmin Connect](https://connect.garmin.com) account, a [Strava](https://www.strava.com) account, or both, with activities logged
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

### 2. Set up a data source

Set up Garmin, Strava or both.

#### Garmin

1. Log in to Garmin Connect on the web and open the Personal API Key page ([Garmin's instructions](https://developer.garmin.com/gc-developer-program/personal/personal-api/))
2. Create a key and copy it. It is only shown once
3. Put it in `.env` as `GARMIN_API_KEY` (step 4)

The key expires after the period you choose, up to one year. Garmin emails you about a week before; create a new key and update `.env`.

Garmin allows the Personal API for personal, non-commercial use only.

#### Strava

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
GARMIN_API_KEY=""            # for Garmin
STRAVA_CLIENT_ID=""          # for Strava: strava.com/settings/api
STRAVA_CLIENT_SECRET=""      # for Strava: strava.com/settings/api
DEFAULT_SOURCE=""            # optional: garmin or strava
OLLAMA_BASE_URL=""           # optional, for Qwen: e.g. http://ollama:11434
OLLAMA_MODEL=""              # optional, for Qwen: exact name from "ollama list"
DEFAULT_MODEL=""             # optional: claude or qwen
TELEGRAM_BOT_TOKEN=""        # from @BotFather
TELEGRAM_ALLOWED_USER_ID=""  # from @userinfobot
```

If both sources are set up and `DEFAULT_SOURCE` is empty, Strava is used until you switch.

`POSTGRES_PASSWORD` and `TZ` are only needed for the Docker Compose deployment — see the deploying section below.

### 5. Authenticate with Strava (skip if using Garmin only)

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
| `/source` | Switch between Garmin and Strava. Clears the conversation but keeps memory |
| `/model` | Switch between Claude and Qwen. Keeps the conversation and memory |
| `/reset` | Clear conversation history and start fresh |
| `/memory` | View what the bot remembers about you |
| `/clearmemory` | Wipe all stored memory facts |

### CLI

```bash
python cli.py                   # uses the default source
python cli.py --source garmin   # or strava
python cli.py --model qwen      # or claude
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

`.tokens.json` must exist before the first start, even if you only use Garmin, and be owned by uid 1000, which the container runs as.

### 4. Create the bot's database

```bash
PW=$(grep ^POSTGRES_PASSWORD .env | cut -d'"' -f2)
docker exec postgres-postgres-1 psql -U postgres -c "CREATE USER coach PASSWORD '$PW'"
docker exec postgres-postgres-1 psql -U postgres -c "CREATE DATABASE coach OWNER coach"
docker exec postgres-postgres-1 psql -U postgres -c "REVOKE CONNECT ON DATABASE coach FROM PUBLIC"
```

### 5. Authenticate with Strava (skip if using Garmin only)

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
│   ├── agent.py                 # CoachSession: agent loop + MCP + memory (used by bot)
│   ├── cli.py                   # CLI agent loop
│   ├── models.py                # Sends requests to Claude or Qwen
│   └── prompts.py               # Shared system prompt
├── weather.py                   # Weather lookup shared by both MCP servers
├── garmin_mcp/
│   ├── server.py                # MCP server (Garmin tools)
│   ├── garmin_client.py         # Garmin Personal API HTTP client
│   └── fit.py                   # Reads laps from activity recordings
└── strava_mcp/
    ├── server.py                # MCP server (Strava tools)
    └── strava_client.py         # Strava API HTTP client
```

## Available Tools

The model gets the tools for the active source, plus `save_memory`, which stores an important fact about the athlete across conversations.

### Garmin

| Tool | Description |
|---|---|
| `get_athlete` | Measurement preference, training days, latest weight |
| `get_athlete_stats` | Running totals for the last 28 days and year to date |
| `get_athlete_zones` | Configured heart rate zones |
| `list_activities` | Activities by date range and type, with weather |
| `get_activity` | Full activity details including time in zones, fastest splits and effort rating |
| `get_activity_laps` | Lap-by-lap breakdown, read from the watch recording |
| `get_sleep` | Nightly sleep duration and stages |
| `get_hrv` | Overnight heart rate variability and baseline |
| `get_daily_summary` | Resting heart rate, stress, Body Battery and steps |
| `get_vo2max` | VO2 max estimates over time |

Sleep, HRV and some activity metrics depend on the watch and on wearing it.

### Strava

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

Strava can mark an API app as inactive, reportedly when its owner has no paid subscription. Requests then fail with `403 Forbidden` and `"code": "Inactive"`. If that happens, switch to Garmin.

## Your Data

The coach sends the training and health data it looks up to the active model. With Claude, that means Anthropic. With Qwen, it goes only to your Ollama server. Switching from Qwen to Claude sends the recent conversation to Anthropic, including data Qwen looked up, unless you use `/reset` first. With a database configured, recent lookups are also stored as part of the conversation in `chat_history`. Only the most recent messages are kept, and `/reset` deletes them. Activity recordings are read in memory and never saved.
