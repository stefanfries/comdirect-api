"""Standalone entrypoint for the Comdirect → MongoDB Atlas sync.

Run from the project root:
    uv run python -m functions.sync.run
    uv run python -m functions.sync.run --accounts DEPOT11,DEPOT22

Required environment variables (or .env file):
    CLIENT_ID, CLIENT_SECRET
    ACCOUNTS__<NAME>__ZUGANGSNUMMER, ACCOUNTS__<NAME>__PIN  (one pair per account)
    MONGODB_CONNECTION_STRING, MONGODB_DATABASE (default: finance)
"""

import argparse
import asyncio
import json
import logging
import os
import sys
from datetime import date, timedelta

from functions.sync.mongo_repo import MongoRepo
from functions.sync.settings import settings
from functions.sync.sync_service import run_account_syncs

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s — %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
logger = logging.getLogger(__name__)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Comdirect → MongoDB Atlas sync")
    parser.add_argument(
        "--accounts",
        default="",
        help="Comma-separated account names to sync (e.g. DEPOT11,DEPOT22). "
             "Omit or leave blank to sync all configured accounts.",
    )
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=None,
        help="Override DEPOT_TRANSACTIONS_LOOKBACK_DAYS for this run.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable DEBUG logging, including raw Comdirect JSON payloads.",
    )
    return parser.parse_args()


async def main() -> None:
    args = _parse_args()
    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    selected = (
        {name.strip().lower() for name in args.accounts.split(",")}
        if args.accounts.strip()
        else None
    )
    lookback = (
        (date.today() - timedelta(days=args.lookback_days)).isoformat()
        if args.lookback_days is not None
        else settings.depot_transactions_lookback
    )

    repo = MongoRepo(
        connection_string=settings.mongodb_connection_string.get_secret_value(),
        database=settings.mongodb_database,
    )
    await repo.initialize()

    try:
        accounts = {
            name: account for name, account in settings.accounts.items()
            if selected is None or name in selected
        }
        if not accounts:
            logger.warning("No accounts matched. Check --accounts filter or .env configuration.")
            return

        result = await run_account_syncs(repo, accounts, lookback)
        print(json.dumps(result, default=str, indent=2))
        if any(account["status"] == "partial" for account in result.values()):
            message = "Sync completed partially: execution details are incomplete"
            logger.warning(message)
            if os.environ.get("GITHUB_ACTIONS") == "true":
                print(f"::warning::{message}", flush=True)
        else:
            logger.info("Sync completed successfully")
    finally:
        await repo.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        logger.exception("Sync failed: %s", exc)
        sys.exit(1)
