"""Website commands: apply watchlist requests, and rebuild the public data file."""

import argparse
import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, List, Optional

from src.common.logging import logger
from src.database.connection import AsyncSessionLocal, init_db
from src.database.repository import IPORepository
from src.ingestion.nse_subscription import parse_nse_subscription_payload
from src.state.store import StateStore
from src.website.build import IST, build_site
from src.website.sources import NseClient, bse_companies
from src.website.watchlist import apply_requests


def _attempt(problems: List[str], label: str, read: Any, empty: Any) -> Any:
    try:
        return read()
    except Exception as exc:
        logger.warning("Website: %s failed (%s).", label, type(exc).__name__)
        problems.append(f"{label} could not be refreshed")
        return empty


async def build() -> None:
    store = StateStore()
    problems: List[str] = []
    await init_db()
    async with AsyncSessionLocal() as session:
        repository = IPORepository(session)
        ipos = await repository.list_all_ipos()
        if not ipos:  # no shared database here: fall back to the public registry
            await store.restore_ipo_registry(session)
            session.expire_all()
            ipos = await repository.list_all_ipos()

        client: Optional[NseClient] = _attempt(problems, "NSE", NseClient, None)
        today = datetime.now(timezone.utc).astimezone(IST).date()
        companies, live, price_date, prices = {}, {}, None, {}
        if client:
            companies = _attempt(problems, "Company list", client.listed_companies, {})
            live = _attempt(problems, "Live bids", lambda: parse_nse_subscription_payload(client.current_issues()), {})
            price_date, prices = _attempt(problems, "Closing prices", lambda: client.closing_prices(today), (None, {}))
        site = build_site(
            ipos=ipos,
            watchlist=store.load_watchlist(),
            client=client,
            previous=store._read("site.json", {"schema_version": 1}),
            companies=companies,
            live_subscription=live,
            price_date=price_date,
            prices=prices,
            problems=problems,
        )
    store._write("site.json", site)
    if companies:
        listing = sorted([symbol, item["name"]] for symbol, item in companies.items())
        store._write("symbols.json", {"schema_version": 1, "companies": listing})
    print(f"Website data: {len(site['ipos'])} IPOs, {len(site['watchlist'])} companies, {len(site['problems'])} problems.")


def watchlist(requests_path: str, replies_path: str) -> None:
    requests = json.loads(Path(requests_path).read_text(encoding="utf-8-sig"))
    replies: List[dict] = []
    if requests:
        store, client = StateStore(), NseClient()

        companies = client.listed_companies()

        def lookup(symbol: str) -> dict:
            """Some companies trade on NSE but file only with BSE. Alerts for those must watch BSE."""
            announcements = client.announcements(symbol)
            names = [str(row.get("sm_name") or "") for row in announcements[:1]]
            if client.integrated_results(symbol) or len(announcements) >= 10:
                return {"names": names}
            match = bse_companies().get(companies[symbol]["isin"])
            return {"names": [*names, match["name"]], "bse_code": match["code"]} if match else {"names": names}

        payload = store._read("watchlist.json", {"schema_version": 1, "companies": []})
        payload["companies"], replies = apply_requests(
            payload.get("companies", []), requests, owner=os.environ["GITHUB_REPOSITORY_OWNER"],
            companies=companies, lookup=lookup,
        )
        if replies:
            store._write("watchlist.json", payload)
            store.load_watchlist()  # refuse to continue with a file the results monitor cannot read
    Path(replies_path).write_text(json.dumps(replies), encoding="utf-8")
    print(f"Watchlist requests handled: {len(replies)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("build")
    edit = commands.add_parser("watchlist")
    edit.add_argument("requests")
    edit.add_argument("replies")
    args = parser.parse_args()
    if args.command == "build":
        asyncio.run(build())
    else:
        watchlist(args.requests, args.replies)


if __name__ == "__main__":
    main()
