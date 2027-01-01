"""Network reads for the website build. Every function returns plain data or raises; nothing is stored here."""

import csv
import io
import re
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus, urlsplit

import requests

from src.common.logging import logger
from src.ingestion.bse_ipos import bse_get
from src.results.monitor import (
    BSE_ATTACHMENT_BASE_URL,
    BSE_RESULTS_API_URL,
    bse_api_headers,
    bse_results_request_params,
    parse_bse_financial_results_payload,
)
from src.website.briefs import MAX_PDF_BYTES, read_pdf

NSE_SITE = "https://www.nseindia.com"
NSE_WARMUP_URL = f"{NSE_SITE}/market-data/all-upcoming-issues-ipo"
NSE_ARCHIVE = "https://nsearchives.nseindia.com"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36"
)
# Equity series, in order of preference, when a symbol appears more than once in the price file.
PRICE_SERIES = ("EQ", "BE", "BZ", "SM", "ST", "SZ", "IV", "RR")

# Headlines are limited to established business and general press. Anything else is dropped.
PRESS_DOMAINS = (
    "economictimes.indiatimes.com", "economictimes.com", "livemint.com", "business-standard.com",
    "moneycontrol.com", "thehindubusinessline.com", "ndtvprofit.com", "cnbctv18.com", "reuters.com",
    "bloomberg.com", "financialexpress.com", "businesstoday.in", "thehindu.com", "indianexpress.com",
    "timesofindia.indiatimes.com", "hindustantimes.com", "ndtv.com", "fortuneindia.com",
)


class NseClient:
    """A cookie-bearing NSE session with short retries."""

    def __init__(self, timeout: float = 25.0):
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": USER_AGENT,
            "Accept": "application/json,text/html,*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": f"{NSE_SITE}/",
        })
        self.session.get(NSE_WARMUP_URL, timeout=timeout)

    def get(self, url: str, attempts: int = 3) -> requests.Response:
        for attempt in range(1, attempts + 1):
            try:
                response = self.session.get(url, timeout=self.timeout)
                if response.status_code in {429, 500, 502, 503, 504} and attempt < attempts:
                    time.sleep(attempt)
                    continue
                response.raise_for_status()
                return response
            except (requests.Timeout, requests.ConnectionError):
                if attempt == attempts:
                    raise
                time.sleep(attempt)
        raise RuntimeError("unreachable")

    def api(self, path: str) -> Any:
        return self.get(f"{NSE_SITE}/api/{path}").json()

    def current_issues(self) -> Any:
        return self.api("ipo-current-issue")

    def integrated_results(self, symbol: str) -> List[Dict[str, Any]]:
        payload = self.api(f"integrated-filing-results?index=equities&symbol={quote_plus(symbol)}")
        rows = payload.get("data") if isinstance(payload, dict) else payload
        return [row for row in rows or [] if isinstance(row, dict)]

    def announcements(self, symbol: str) -> List[Dict[str, Any]]:
        payload = self.api(f"corporate-announcements?index=equities&symbol={quote_plus(symbol)}")
        return [row for row in payload if isinstance(row, dict)] if isinstance(payload, list) else []

    def events(self, symbol: str) -> List[Dict[str, Any]]:
        payload = self.api(f"event-calendar?index=equities&symbol={quote_plus(symbol)}")
        return [row for row in payload if isinstance(row, dict)] if isinstance(payload, list) else []

    def listed_companies(self) -> Dict[str, Dict[str, str]]:
        """Every NSE main-board and SME company: {symbol: {name, listed}}."""
        companies: Dict[str, Dict[str, str]] = {}
        for path in ("content/equities/EQUITY_L.csv", "emerge/corporates/content/SME_EQUITY_L.csv"):
            companies.update(parse_company_list(self.get(f"{NSE_ARCHIVE}/{path}").text))
        return companies

    def closing_prices(self, today: date, max_days_back: int = 8) -> Tuple[Optional[date], Dict[str, Dict[str, float]]]:
        """Latest published end-of-day price file, walking back over holidays."""
        for back in range(max_days_back):
            day = today - timedelta(days=back)
            if day.weekday() >= 5:
                continue
            url = f"{NSE_ARCHIVE}/products/content/sec_bhavdata_full_{day:%d%m%Y}.csv"
            response = self.session.get(url, timeout=self.timeout)
            if response.status_code != 200 or not response.text.startswith("SYMBOL"):
                continue
            file_date, prices = parse_price_file(response.text)
            if file_date == day:  # NSE has published files carrying another day's data
                return day, prices
        return None, {}


def parse_company_list(text: str) -> Dict[str, Dict[str, str]]:
    companies: Dict[str, Dict[str, str]] = {}
    for row in csv.DictReader(io.StringIO(text)):
        clean = {str(k or "").strip().upper().replace(" ", "_"): str(v or "").strip() for k, v in row.items()}
        symbol = clean.get("SYMBOL", "").upper()
        name = clean.get("NAME_OF_COMPANY", "")
        if not symbol or not name or symbol.endswith("-RE"):  # rights entitlements are not companies
            continue
        listed = ""
        for fmt in ("%d-%b-%Y", "%d-%b-%y"):
            try:
                listed = datetime.strptime(clean.get("DATE_OF_LISTING", "").title(), fmt).date().isoformat()
                break
            except ValueError:
                continue
        companies[symbol] = {"name": name, "listed": listed, "isin": clean.get("ISIN_NUMBER", "")}
    return companies


def parse_price_file(text: str) -> Tuple[Optional[date], Dict[str, Dict[str, float]]]:
    prices: Dict[str, Dict[str, float]] = {}
    ranks: Dict[str, int] = {}
    file_date: Optional[date] = None
    for row in csv.DictReader(io.StringIO(text), skipinitialspace=True):
        clean = {str(k or "").strip(): str(v or "").strip() for k, v in row.items()}
        series = clean.get("SERIES", "")
        if series not in PRICE_SERIES:
            continue
        try:
            close = float(clean["CLOSE_PRICE"])
            previous = float(clean["PREV_CLOSE"])
            row_date = datetime.strptime(clean["DATE1"], "%d-%b-%Y").date()
        except (KeyError, ValueError):
            continue
        file_date = file_date or row_date
        symbol, rank = clean["SYMBOL"].upper(), PRICE_SERIES.index(series)
        if symbol in ranks and ranks[symbol] <= rank:
            continue
        ranks[symbol] = rank
        prices[symbol] = {"close": close, "previous": previous}
    return file_date, prices


def short_company_name(name: str) -> str:
    """'Reliance Industries Limited' -> 'Reliance Industries', which is how the press writes it."""
    return re.sub(r"[\s,]+(limited|ltd)\.?$", "", name.strip(), flags=re.IGNORECASE).strip()


def is_press(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == domain or host.endswith("." + domain) for domain in PRESS_DOMAINS)


# First words shared by many unrelated companies; on their own they do not identify one.
COMMON_FIRST_WORDS = {
    "national", "general", "hindustan", "gujarat", "maharashtra", "southern", "northern", "eastern", "western",
    "central", "premier", "supreme", "standard", "capital", "digital", "international", "mahindra", "universal",
}
LISTICLE = re.compile(r"\bstocks? (to watch|radar|in focus|in (the )?news)\b|dividend yield|\| ?stockiq|share price (live|today)", re.IGNORECASE)


# A one-word name such as Trent is also a surname and a river. It needs a business word beside it.
BUSINESS_WORDS = re.compile(
    r"\b(shares?|stocks?|results?|q[1-4]|profits?|revenue|sales|stores?|retail|dividend|brokerages?|target|crore|"
    r"nifty|sensex|tata|investors?|ipo|earnings|quarter|orders?|rating|market cap)\b",
    re.IGNORECASE,
)


def symbol_is_a_name(company_name: str, symbol: str) -> bool:
    """TCS and EASEMYTRIP are names the press uses. CLEAN and TRENT are only the first word of one."""
    words = re.findall(r"[a-z0-9&]+", short_company_name(company_name).lower())
    return not words or not words[0].startswith(symbol.lower())


def mentions_company(title: str, company_name: str, symbol: str) -> bool:
    """A search hit is kept only when its headline names the company itself."""
    if symbol == "MCX" and re.search(r"\b(gold|silver|crude|copper|natural gas|commodit(y|ies) (price|rate)s?)\b", title, re.IGNORECASE):
        return False  # "MCX gold rate" is a commodity quote, not news about the exchange
    words = re.findall(r"[a-z0-9&]+", short_company_name(company_name).lower())
    text = " ".join(re.findall(r"[a-z0-9&]+", title.lower()))
    names = {" ".join(words[:2])}
    if symbol_is_a_name(company_name, symbol):
        names.add(symbol.lower())
    if words and len(words[0]) >= 7 and words[0] not in COMMON_FIRST_WORDS:
        names.add(words[0])
    if not any(name and re.search(rf"\b{re.escape(name)}\b", text) for name in names):
        return False
    return len(words) > 1 or len(words[0]) >= 7 or bool(BUSINESS_WORDS.search(title))


# ------------------------------------------------------------------ BSE
def bse_companies() -> Dict[str, Dict[str, str]]:
    """Active BSE equities by ISIN, the only identifier both exchanges share."""
    rows = bse_get("ListofScripData", {"Group": "", "Scripcode": "", "industry": "", "segment": "Equity", "status": "Active"})
    return {
        row["ISIN_NUMBER"]: {
            "code": str(row["SCRIP_CD"]),
            "symbol": str(row.get("scrip_id") or "").strip().upper(),
            "name": re.sub(r"\s+", " ", str(row.get("Issuer_Name") or row.get("Scrip_Name") or "")).strip(),
        }
        for row in rows if row.get("ISIN_NUMBER") and re.fullmatch(r"\d{6}", str(row.get("SCRIP_CD")))
    }


def parse_bse_summary(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """BSE's result table: newest quarter, the one before it, and the last full year, in crore."""
    def number(value: Any) -> Optional[float]:
        try:
            return float(str(value).replace(",", ""))
        except ValueError:
            return None

    rows = {row.get("title"): row for row in payload.get("resultinCr") or [] if isinstance(row, dict)}
    try:
        month = datetime.strptime(str(payload.get("col2")), "%b-%y").date()
    except ValueError:
        return None
    revenue, profit = rows.get("Revenue", {}), rows.get("Net Profit", {})
    if number(revenue.get("v1")) is None or number(profit.get("v1")) is None:
        return None
    ended = (month.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    return {
        "quarter_ended": ended,
        "current": {"revenue_cr": number(revenue["v1"]), "profit_cr": number(profit["v1"])},
        "previous": {"revenue_cr": number(revenue.get("v2")), "profit_cr": number(profit.get("v2"))},
    }


def fetch_bse_summary(code: str) -> Optional[Dict[str, Any]]:
    payload = bse_get("TabResults_PAR", {"scripcode": code, "tabtype": "RESULTS"})
    return parse_bse_summary(payload) if isinstance(payload, dict) else None


def bse_filing_title(row: Dict[str, Any]) -> str:
    """BSE leaves the sub-category blank on some filings. The subject line then says what kind it is."""
    title = str(row.get("SUBCATNAME") or "").strip()
    if not title:
        subject = re.sub(r"\s+", " ", str(row.get("NEWSSUB") or "")).strip()
        title = re.sub(r"^announcement under regulation 30 ?\(lodr\) ?-? ?", "", subject, flags=re.IGNORECASE)
    return title or str(row.get("CATEGORYNAME") or "Announcement").strip()


def fetch_bse_filings(code: str, *, today: date, days: int = 30) -> List[Dict[str, Any]]:
    """BSE announcements in the shape of NSE's feed, so both go through the same filter."""
    payload = bse_get("AnnSubCategoryGetData", {
        "pageno": 1, "strCat": "-1", "strPrevDate": f"{today - timedelta(days=days):%Y%m%d}", "strScrip": code,
        "strSearch": "P", "strToDate": f"{today:%Y%m%d}", "strType": "C", "subcategory": "-1",
    })
    rows = []
    for row in payload.get("Table") or []:
        try:
            at = datetime.fromisoformat(str(row.get("NEWS_DT") or row.get("DT_TM"))[:19])
        except ValueError:
            continue
        attachment = str(row.get("ATTACHMENTNAME") or "")
        rows.append({
            "an_dt": f"{at:%d-%b-%Y %H:%M:%S}",
            "desc": bse_filing_title(row),
            "attchmntText": re.sub(r"\s+", " ", str(row.get("HEADLINE") or row.get("NEWSSUB") or "")),
            "attchmntFile": BSE_ATTACHMENT_BASE_URL + attachment if attachment else "",
        })
    return rows


def fetch_filing_text(url: str) -> str:
    """The words of a filing on NSE or BSE, empty for a scanned one. Raises when it cannot be read. Nothing is saved."""
    host = urlsplit(url).hostname or ""
    if not host.endswith((".nseindia.com", ".nseindia.in", ".bseindia.com")):  # NSE's feed links its files on .in
        raise ValueError(f"not an exchange address: {host}")
    headers = bse_api_headers() if host.endswith("bseindia.com") else {"User-Agent": USER_AGENT, "Accept": "application/pdf,*/*"}
    for address in dict.fromkeys((url, url.replace("/AttachLive/", "/AttachHis/"))):  # BSE moves older filings
        with requests.get(address, headers=headers, timeout=(8, 20), stream=True) as response:
            if response.status_code == 404:
                continue
            response.raise_for_status()
            if int(response.headers.get("Content-Length") or 0) > MAX_PDF_BYTES:
                raise ValueError("the filing is too large to read")
            return read_pdf(response.content)
    raise ValueError("the filing is no longer at its address")


def fetch_bse_result_filings(entry: Dict[str, Any], *, today: date, days: int = 150) -> List[Dict[str, Any]]:
    code = str(entry["bse_scrip_code"])
    with requests.Session() as session:
        session.headers.update(bse_api_headers())
        response = session.get(
            BSE_RESULTS_API_URL,
            params=bse_results_request_params(1, code, today - timedelta(days=days), today),
            timeout=30,
        )
        response.raise_for_status()
        return parse_bse_financial_results_payload(response.json(), entry["symbol"], entry, code)


def drop_repeats(items: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """Several outlets often run one story. Keep the newest when half of the longer words match."""
    kept: List[Tuple[set, Dict[str, str]]] = []
    for item in items:
        words = {word for word in re.findall(r"[a-z0-9]+", item["title"].lower()) if len(word) > 3}
        if all(len(words & other) < 0.5 * max(1, min(len(words), len(other))) for other, _ in kept):
            kept.append((words, item))
    return [item for _, item in kept]


def parse_news(xml_content: bytes, *, today: date, max_age_days: int) -> List[Dict[str, str]]:
    items: List[Dict[str, str]] = []
    seen = set()
    for node in ET.fromstring(xml_content).iter("item"):
        source = node.find("source")
        link = (node.findtext("link") or "").strip()
        if source is None or not is_press(source.get("url") or "") or not link.startswith("https://"):
            continue
        try:
            published = parsedate_to_datetime(node.findtext("pubDate") or "")
        except (TypeError, ValueError):
            continue
        if not 0 <= (today - published.date()).days <= max_age_days:
            continue
        outlet = (source.text or "").strip()
        title = (node.findtext("title") or "").strip()
        if outlet and title.endswith(f" - {outlet}"):
            title = title[: -len(outlet) - 3].strip()
        key = re.sub(r"\W+", "", title.lower())
        if not title or key in seen or LISTICLE.search(title):
            continue
        seen.add(key)
        items.append({"title": title, "url": link, "source": outlet, "at": published.isoformat()})
    items.sort(key=lambda item: item["at"], reverse=True)
    return items


def fetch_news(company_name: str, symbol: str, *, today: date, max_age_days: int = 14) -> List[Dict[str, str]]:
    name = short_company_name(company_name)
    spellings = dict.fromkeys([name, " ".join(name.split()[:2])])  # press often drops the tail of long names
    if symbol_is_a_name(company_name, symbol):
        spellings[symbol] = None  # EaseMyTrip, not "Easy Trip Planners"
    context = " (shares OR stock OR results)" if " " not in name and len(name) < 7 else ""
    query = quote_plus("(" + " OR ".join(f'"{item}"' for item in spellings) + f"){context} when:{max_age_days}d")
    url = f"https://news.google.com/rss/search?q={query}&hl=en-IN&gl=IN&ceid=IN:en"
    response = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=20)
    response.raise_for_status()
    items = [
        item for item in parse_news(response.content, today=today, max_age_days=max_age_days)
        if mentions_company(item["title"], company_name, symbol)
    ]
    items = drop_repeats(items)
    logger.info("Press headlines kept for %s: %s", symbol, len(items))
    return items
