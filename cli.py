"""Entry point for the Running Coach CLI.

Usage:
    # First time setup, for Strava only (Garmin just needs GARMIN_API_KEY in .env):
    python auth.py

    # Every subsequent run:
    python cli.py
    python cli.py --source garmin
"""
import argparse
import asyncio
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent
sys.path.insert(0, str(PROJECT_ROOT))

from config import SOURCE_NAMES, SOURCE_SETUP_HELP, get_config


def check_setup(source: str | None) -> str:
    """Return the data source to use, or exit with instructions if it isn't set up."""
    try:
        config = get_config()
    except KeyError as e:
        print(f"Missing environment variable: {e}")
        print("Copy .env.example to .env and fill in your credentials.")
        sys.exit(1)

    source = source or config.default_source()
    if source not in config.available_sources():
        if source:
            print(f"{SOURCE_NAMES[source]} is not set up yet.")
        print(SOURCE_SETUP_HELP)
        sys.exit(1)
    return source


def main():
    parser = argparse.ArgumentParser(description="Running Coach CLI")
    parser.add_argument(
        "--source",
        choices=list(SOURCE_NAMES),
        help="where to read training data from (default: DEFAULT_SOURCE, or the first one set up)",
    )
    source = check_setup(parser.parse_args().source)

    from coach.cli import run_agent

    try:
        asyncio.run(run_agent(source))
    except KeyboardInterrupt:
        print("\nGoodbye! Keep running!")


if __name__ == "__main__":
    main()
