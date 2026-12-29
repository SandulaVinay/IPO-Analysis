"""BSE data for the website: issues, bids, closing prices, listing dates and the company list."""

import csv
import io
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from src.common.logging import logger
from src.ingestion.bse_ipos import bse_get, issue_bids, open_issues, past_issues
from src.ingestion.scrapers import _ipo_name_key as name_key
from src.results.monitor import bse_api_headers
from src.website.sources import bse_companies

PRICE_FILE = "https://www.bseindia.com/download/BhavCopy/Equity/BhavCopy_BSE_CM_0_0_0_{day:%Y%m%d}_F_0000.CSV"


@dataclass
class BseData:
    """Issues, companies and listing dates are keyed by company name: a new issue has no scrip code yet."""
    issues: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    bids: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    companies: Dict[str, Dict[str, str]] = field(default_factory=dict)
    listed: Dict[str, str] = field(default_factory=dict)
    prices: Dict[str, Dict[str, float]] = field(default_factory=dict)  # by scrip code
    price_date: Optional[date] = None


def parse_bse_price_file(text: str) -> Tuple[Optional[date], Dict[str, Dict[str, float]]]:
    prices: Dict[str, Dict[str, float]] = {}
    file_date: Optional[date] = None
    for row in csv.DictReader(io.StringIO(text)):
        try:
            close, previous = float(row["ClsPric"]), float(row["PrvsClsgPric"])
            row_date = date.fromisoformat(row["TradDt"].strip())
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        file_date = file_date or row_date
        prices[row["FinInstrmId"].strip()] = {"close": close, "previous": previous}
    return file_date, prices


def bse_closing_prices(today: date, max_days_back: int = 8) -> Tuple[Optional[date], Dict[str, Dict[str, float]]]:
    """Latest published end-of-day price file, walking back over weekends and holidays."""
    with requests.Session() as session:
        session.headers.update(bse_api_headers())
        for back in range(max_days_back):
            day = today - timedelta(days=back)
            if day.weekday() >= 5:
                continue
            response = session.get(PRICE_FILE.format(day=day), timeout=30)
            if response.status_code != 200 or not response.text.startswith("TradDt"):
                continue
            file_date, prices = parse_bse_price_file(response.text)
            if file_date == day and prices:
                return day, prices
    raise RuntimeError("No BSE price file was found.")


def parse_listing_dates(payload: Any) -> Dict[str, str]:
    listed = {}
    for row in (payload.get("Table") if isinstance(payload, dict) else None) or []:
        try:
            when = datetime.fromisoformat(str(row.get("ListedOn"))[:19]).date()
        except ValueError:
            continue
        listed[name_key(str(row.get("CompanyName") or ""))] = when.isoformat()
    return listed


def _listing_dates(years: set) -> Dict[str, str]:
    listed: Dict[str, str] = {}
    for year in sorted(years):
        listed.update(parse_listing_dates(bse_get("MoreCompanyN", {"Fromdt": year, "company": "", "flag": 1, "type": 1})))
    return listed


def load_bse_data(
    attempt: Callable[[str, Callable[[], Any], Any], Any], *, today: date, since: date,
) -> Tuple[BseData, Dict[str, Dict[str, str]]]:
    """Read every BSE feed. `attempt(label, read, empty)` records a failed one and returns `empty`.

    Also returns the company list by ISIN, which is what tells a BSE-only company from one on both exchanges.
    """
    with ThreadPoolExecutor(max_workers=3) as pool:
        current = pool.submit(attempt, "BSE IPO list", open_issues, [])
        past = pool.submit(attempt, "BSE past IPOs", lambda: past_issues(since), [])
        companies = pool.submit(attempt, "BSE company list", bse_companies, {})
        prices = pool.submit(attempt, "BSE closing prices", lambda: bse_closing_prices(today), (None, {}))
        listed = pool.submit(attempt, "BSE listing dates", lambda: _listing_dates({since.year, today.year}), {})
        by_isin = companies.result()
        data = BseData(
            issues={name_key(issue["company_name"]): issue for issue in [
                *sorted(past.result(), key=lambda item: item["closes"]), *current.result()]},
            companies={name_key(company["name"]): company for company in by_isin.values()},
            listed=listed.result(),
        )
        data.price_date, data.prices = prices.result()

        def bids(item: Tuple[str, Dict[str, Any]]) -> Tuple[str, Optional[Dict[str, Any]]]:
            try:
                return item[0], issue_bids(item[1])
            except Exception as exc:  # bids are an extra: the issue is still shown without them
                logger.warning("Website: BSE bids failed for %s (%s).", item[1]["company_name"], type(exc).__name__)
                return item[0], None

        live: List[Tuple[str, Dict[str, Any]]] = [
            (key, issue) for key, issue in data.issues.items() if issue["opens"] <= today <= issue["closes"]
        ]
        data.bids = {key: found for key, found in pool.map(bids, live) if found}
    return data, by_isin
