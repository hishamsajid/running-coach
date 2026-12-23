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
- PostgreSQL database (optional — for persistent chat history; included in the Docker Compose setup)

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

Runs the bot and PostgreSQL on your own server. The bot polls Telegram, so no inbound ports or domain are needed. Only run one copy of the bot per Telegram token.

### 1. Configure

On the server, clone the repo and create the two files that are not committed:

```bash
cp .env.example .env
echo '{"access_token": null, "refresh_token": null, "expires_at": 0}' > .tokens.json
chmod 600 .env .tokens.json
```

Fill in `.env`, including `POSTGRES_PASSWORD` (letters and digits only) and `TZ`. The container runs as uid 1000, which must own `.tokens.json`.

### 2. Build and authenticate with Strava

```bash
docker compose build
```

Then, from a computer with a browser, connect with the callback port forwarded and run the login:

```bash
ssh -L 8282:127.0.0.1:8282 <user>@<server>
cd running-coach
docker compose run --rm auth
```

Open the printed URL in your browser and approve access. Tokens are saved to `.tokens.json` and refreshed automatically.

### 3. Start

```bash
docker compose up -d
docker compose logs -f bot
```

The database tables are created on first startup, and both containers restart after a reboot.

### Updating and backups

```bash
git pull && docker compose up -d --build
docker compose exec -T db pg_dump -U coach coach > backup.sql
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
├── docker-compose.yml           # Bot + PostgreSQL for self-hosting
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


