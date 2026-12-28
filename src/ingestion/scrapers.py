"""Official-source IPO discovery adapters for NSE/BSE public-issue pages.

Only values actually present in the source HTML are emitted. If the page layout
changes or the table is not available, the adapter returns no rows rather than
manufacturing a sample IPO.
"""
import asyncio
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional
import re
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
import httpx

from src.common.logging import logger
from src.ingestion.bse_ipos import BSE_SUFFIX, issue_bids, issue_symbol, open_issues
from src.ingestion.client import http_client, HTTPClient


NSE_IPO_URL = "https://www.nseindia.com/market-data/all-upcoming-issues-ipo"
NSE_IPO_API_URL = "https://www.nseindia.com/api/ipo-current-issue"
BSE_IPO_URL = "https://www.bseindia.com/markets/PublicIssues/IPOIssues_new.aspx?id=1&Type=p"
IPOWATCH_GMP_URL = "https://ipowatch.cc/gmp"


def _norm(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip().lower()


def _ipo_name_key(value: str) -> str:
    """Normalize an issuer name conservatively for exact cross-source matching."""
    normalized = re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()
    normalized = re.sub(r"\b(?:limited|ltd|private|pvt)\b", " ", normalized)
    return re.sub(r"\s+", " ", normalized).strip()


def _parse_currency_cell(value: str) -> Optional[float]:
    text = str(value or "").replace(",", "").replace("₹", " ").replace("−", "-").replace("–", "-")
    # Handle legacy mojibake too, while parsing actual Unicode from HTTP responses.
    text = text.replace("â‚¹", " ").replace("âˆ’", "-").replace("â€“", "-").strip()
    parenthesized_negative = text.startswith("(") and text.endswith(")")
    if parenthesized_negative:
        text = text[1:-1].strip()
    match = re.search(r"([+-])?\s*(?:rs\.?\s*)?(\d+(?:\.\d+)?)", text, re.IGNORECASE)
    if not match:
        return None
    number = float(match.group(2))
    return -number if parenthesized_negative or match.group(1) == "-" else number

def parse_ipowatch_gmp_rows(html: str) -> List[Dict[str, Any]]:
    """Parse IPOWATCH's table as unofficial sentiment data, never as an exchange quote."""
    soup = BeautifulSoup(html or "", "lxml")
    parsed: List[Dict[str, Any]] = []
    for table in soup.find_all("table"):
        header_row = table.find("tr")
        if header_row is None:
            continue
        headers = [_norm(cell.get_text(" ", strip=True)) for cell in header_row.find_all(["th", "td"])]

        def index_for(*aliases: str) -> Optional[int]:
            return next((index for index, header in enumerate(headers) if any(alias in header for alias in aliases)), None)

        company_index = index_for("ipo", "company", "name")
        type_index = index_for("type", "segment", "board")
        status_index = index_for("status")
        band_index = index_for("band", "price range")
        gmp_index = index_for("gmp", "premium")
        if None in (company_index, status_index, band_index, gmp_index):
            continue

        for row in table.find_all("tr")[1:]:
            cells = row.find_all(["td", "th"])
            if any(index is None or index >= len(cells) for index in (company_index, status_index, band_index, gmp_index)):
                continue
            company_name = re.sub(r"\s+", " ", cells[company_index].get_text(" ", strip=True)).strip()
            status = re.sub(r"\s+", " ", cells[status_index].get_text(" ", strip=True)).strip()
            band_text = cells[band_index].get_text(" ", strip=True)
            band_values = [float(value.replace(",", "")) for value in re.findall(r"\d[\d,]*(?:\.\d+)?", band_text)]
            gmp_value = _parse_currency_cell(cells[gmp_index].get_text(" ", strip=True))
            if not company_name or not status or len(band_values) < 2 or gmp_value is None:
                continue
            type_value = cells[type_index].get_text(" ", strip=True).upper() if type_index is not None and type_index < len(cells) else ""
            parsed.append({
                "company_name": company_name,
                "name_key": _ipo_name_key(company_name),
                "status": status,
                "issue_type": "SME" if "SME" in type_value else "MAINBOARD" if type_value else "UNKNOWN",
                "min_price": band_values[0],
                "max_price": band_values[1],
                "gmp_value": gmp_value,
                "source_url": IPOWATCH_GMP_URL,
                "source_timestamp": None,
            })
    return parsed

def _parse_date_value(value: str):
    if not value:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d-%b-%Y", "%d-%b-%y", "%d/%m/%Y", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(value.strip(), fmt).date()
        except ValueError:
            continue
    return None



def _has_recognized_issue_table(html: str) -> bool:
    """Distinguish a valid empty issue table from a changed/unrecognized page layout."""
    soup = BeautifulSoup(html, "lxml")
    company_aliases = ("company name", "name of company", "company", "issuer name", "issuer")
    open_aliases = ("issue start date", "open date", "opening date", "issue opening date", "start date")
    close_aliases = ("issue end date", "close date", "closing date", "issue closing date", "end date")
    for table in soup.find_all("table"):
        header_row = table.find("tr")
        if header_row is None:
            continue
        headers = [_norm(cell.get_text(" ", strip=True)) for cell in header_row.find_all(["th", "td"])]
        has_company = any(any(alias in header for alias in company_aliases) for header in headers)
        has_date = any(
            any(alias in header for alias in open_aliases + close_aliases)
            for header in headers
        )
        if has_company and has_date:
            return True
    return False


def _extract_prospectus_links(row, source_url: str) -> List[Dict[str, str]]:
    """Find prospectus/addendum links from the same official exchange issue row."""
    documents: List[Dict[str, str]] = []
    seen = set()
    for anchor in row.find_all("a", href=True):
        href = urljoin(source_url, anchor["href"].strip())
        if not href.startswith("https://"):
            continue
        label = re.sub(r"\s+", " ", anchor.get_text(" ", strip=True)).strip()
        descriptor = f"{label} {urlparse(href).path}".lower()
        if any(term in descriptor for term in ("draft red herring prospectus", "drhp")):
            document_type = "DRHP"
        elif any(term in descriptor for term in ("red herring prospectus", "rhp")):
            document_type = "RHP"
        elif "addendum" in descriptor or "corrigendum" in descriptor:
            document_type = "ADDENDUM"
        elif "prospectus" in descriptor:
            document_type = "PROSPECTUS"
        elif "price band" in descriptor or "price-band" in descriptor:
            document_type = "PRICE_BAND_AD"
        else:
            continue
        if href in seen:
            continue
        seen.add(href)
        documents.append({
            "document_type": document_type,
            "document_title": label or document_type,
            "source_url": href,
        })
    return documents


def _parse_official_issue_tables(html: str, *, source_name: str, source_url: str) -> List[Dict[str, Any]]:
    soup = BeautifulSoup(html, "lxml")
    rows: List[Dict[str, Any]] = []
    seen = set()

    company_aliases = ("company name", "name of company", "company", "issuer name", "issuer")
    open_aliases = ("issue start date", "open date", "opening date", "issue opening date", "start date")
    close_aliases = ("issue end date", "close date", "closing date", "issue closing date", "end date")
    type_aliases = ("security type", "issue type", "board", "market")
    status_aliases = ("status", "issue status")
    price_aliases = ("price band", "price range", "issue price", "offer price")
    issue_size_aliases = ("issue size", "issue amount", "offer size")
    lot_size_aliases = ("lot size", "market lot")
    symbol_aliases = ("trading symbol", "symbol", "nse symbol")

    for table in soup.find_all("table"):
        header_row = table.find("tr")
        if header_row is None:
            continue
        headers = [_norm(cell.get_text(" ", strip=True)) for cell in header_row.find_all(["th", "td"])]
        if not headers:
            continue

        def find_index(aliases):
            return next((i for i, header in enumerate(headers) if any(alias in header for alias in aliases)), None)

        company_idx = find_index(company_aliases)
        open_idx = find_index(open_aliases)
        close_idx = find_index(close_aliases)
        type_idx = find_index(type_aliases)
        status_idx = find_index(status_aliases)
        price_idx = find_index(price_aliases)
        issue_size_idx = find_index(issue_size_aliases)
        lot_size_idx = find_index(lot_size_aliases)
        symbol_idx = find_index(symbol_aliases)
        if company_idx is None or (open_idx is None and close_idx is None):
            continue

        for tr in table.find_all("tr")[1:]:
            cells = tr.find_all(["td", "th"])
            if not cells or company_idx >= len(cells):
                continue
            company_name = re.sub(r"\s+", " ", cells[company_idx].get_text(" ", strip=True)).strip()
            normalized_company = _norm(company_name)
            # Some live exchange layouts accidentally expose a table label as a body row.
            invalid_company_labels = {
                "company name", "name of company", "company", "issuer", "issuer name",
                "offered reserved", "offered / reserved", "offered/ reserved",
                "offered", "reserved", "total", "grand total", "no records found",
                "no data available", "no records available", "no upcoming issues",
            }
            if (
                not company_name
                or normalized_company in invalid_company_labels
                or len(re.sub(r"[^a-z]", "", normalized_company)) < 4
            ):
                continue
            key = _norm(company_name)
            if key in seen:
                continue

            def cell_text(index):
                return cells[index].get_text(" ", strip=True) if index is not None and index < len(cells) else ""

            issue_type_text = cell_text(type_idx).upper()
            issue_type = "SME" if "SME" in issue_type_text or "EMERGE" in issue_type_text else ("MAINBOARD" if issue_type_text else "UNKNOWN")
            row = {
                "company_name": company_name,
                "industry": None,
                "document_links": _extract_prospectus_links(tr, source_url),
                "issue_type": issue_type,
                "source_name": source_name,
                "source_tier": "TIER_1",
                "source_url": source_url,
                "captured_at": datetime.now(timezone.utc).isoformat(),
            }
            if cell_text(symbol_idx):
                row["symbol"] = cell_text(symbol_idx).upper()
            if cell_text(price_idx):
                price_text = cell_text(price_idx)
                price_values = [float(value.replace(",", "")) for value in re.findall(r"\d[\d,]*(?:\.\d+)?", price_text)]
                if len(price_values) >= 2:
                    row["min_price"], row["max_price"] = price_values[0], price_values[1]
                elif len(price_values) == 1:
                    row["min_price"] = row["max_price"] = price_values[0]
            if cell_text(issue_size_idx):
                issue_size_text = cell_text(issue_size_idx)
                issue_size_header = headers[issue_size_idx] if issue_size_idx < len(headers) else ""
                if re.search(r"\bcr\b|crore", issue_size_text + " " + issue_size_header, re.IGNORECASE):
                    issue_size_values = re.findall(r"\d[\d,]*(?:\.\d+)?", issue_size_text)
                    if issue_size_values:
                        row["issue_size_cr"] = float(issue_size_values[0].replace(",", ""))
            if cell_text(lot_size_idx):
                lot_values = re.findall(r"\d[\d,]*", cell_text(lot_size_idx))
                if lot_values:
                    row["lot_size"] = int(lot_values[0].replace(",", ""))
            if cell_text(open_idx):
                row["announced_open_date"] = cell_text(open_idx)
                row["verified_open_date"] = cell_text(open_idx)
            if cell_text(close_idx):
                row["announced_close_date"] = cell_text(close_idx)
                row["verified_close_date"] = cell_text(close_idx)
            if cell_text(status_idx):
                row["source_status"] = cell_text(status_idx)
            seen.add(key)
            rows.append(row)

    return rows


def parse_nse_current_issues_payload(payload: Any) -> List[Dict[str, Any]]:
    """Parse NSE's official /api/ipo-current-issue JSON feed."""
    if not isinstance(payload, list):
        return []
    invalid_labels = {
        "company name", "name of company", "company", "issuer", "issuer name",
        "offered reserved", "offered / reserved", "offered/ reserved",
        "offered", "reserved", "total", "grand total", "no records found",
        "no data available", "no records available", "no upcoming issues",
    }
    parsed: List[Dict[str, Any]] = []
    seen = set()
    for item in payload:
        if not isinstance(item, dict):
            continue
        company_name = re.sub(r"\s+", " ", str(item.get("companyName") or "")).strip()
        norm_key = _norm(company_name)
        if (
            not company_name
            or norm_key in invalid_labels
            or len(re.sub(r"[^a-z]", "", norm_key)) < 4
        ):
            continue
        if norm_key in seen:
            continue
        seen.add(norm_key)

        symbol = (item.get("symbol") or "").strip().upper() or None
        series = str(item.get("series") or item.get("segment") or "").upper()
        issue_type = "SME" if ("SME" in series or "EMERGE" in series) else "MAINBOARD"

        price_text = str(item.get("issuePrice") or "")
        price_values = [float(v.replace(",", "")) for v in re.findall(r"\d[\d,]*(?:\.\d+)?", price_text)]
        min_price = price_values[0] if len(price_values) >= 1 else None
        max_price = price_values[1] if len(price_values) >= 2 else min_price

        open_date = str(item.get("issueStartDate") or "").strip() or None
        close_date = str(item.get("issueEndDate") or "").strip() or None

        issue_size_val = None
        shares_str = str(item.get("noOfSharesOffered") or item.get("issueSize") or "").strip()
        try:
            shares_num = float(shares_str.replace(",", ""))
            if max_price and shares_num > 0:
                issue_size_val = round((shares_num * max_price) / 10_000_000, 2)
        except (ValueError, TypeError):
            pass

        row = {
            "company_name": company_name,
            "symbol": symbol,
            "industry": None,
            "issue_type": issue_type,
            "source_name": "NSE India",
            "source_tier": "TIER_1",
            "source_url": NSE_IPO_URL,
            "announced_open_date": open_date,
            "verified_open_date": open_date,
            "announced_close_date": close_date,
            "verified_close_date": close_date,
            "min_price": min_price,
            "max_price": max_price,
            "issue_size_cr": issue_size_val,
            "source_status": str(item.get("status") or "Active"),
            "document_links": [],
            "captured_at": datetime.now(timezone.utc).isoformat(),
        }
        parsed.append(row)
    return parsed


class BaseScraper:
    source_name: str = "BaseScraper"
    source_tier: str = "TIER_1"


class PortalScraper(BaseScraper):
    """Collect IPO candidates from official exchange public-issue pages."""

    source_name = "NSE/BSE Official Public Issues"
    source_tier = "TIER_1"

    def __init__(self):
        self.last_source_status = "NOT_RUN"
        self.last_source_errors = []
        self._gmp_rows_by_name: Optional[Dict[str, List[Dict[str, Any]]]] = None
        self._bse_issues: Dict[str, Dict[str, Any]] = {}

    def _read_bse_issues(self, nse_rows: List[Dict[str, Any]], source_errors: List[str]) -> List[Dict[str, Any]]:
        """BSE's open and upcoming issues. One that NSE also lists takes NSE's name, so the two rows merge."""
        nse_names = {_ipo_name_key(row["company_name"]): row["company_name"] for row in nse_rows}
        rows = []
        for issue in open_issues():
            opens, closes = f"{issue['opens']:%d-%b-%Y}", f"{issue['closes']:%d-%b-%Y}"
            row = {
                "company_name": issue["company_name"],
                "industry": None,
                "issue_type": issue["issue_type"],
                "source_name": "BSE India",
                "source_tier": "TIER_1",
                "source_url": issue["url"],
                "announced_open_date": opens,
                "verified_open_date": opens,
                "announced_close_date": closes,
                "verified_close_date": closes,
                "min_price": issue["min_price"],
                "max_price": issue["max_price"],
                "document_links": [],
                "captured_at": datetime.now(timezone.utc).isoformat(),
            }
            nse_name = nse_names.get(_ipo_name_key(issue["company_name"]))
            if nse_name:
                # NSE's issue size stays. BSE's is only needed when NSE has no row for the issue.
                row["company_name"] = nse_name
            else:
                try:
                    symbol = issue_symbol(issue["ipo_no"])
                except Exception as exc:
                    logger.warning("BSE symbol lookup failed for %s (%s).", issue["company_name"], type(exc).__name__)
                    symbol = None
                if not symbol:  # a made-up symbol would create a second record on the next run
                    source_errors.append("BSE India:SYMBOL_NOT_AVAILABLE")
                    continue
                row["symbol"] = symbol + (BSE_SUFFIX if issue["issue_type"] == "SME" else "")
                row["issue_size_cr"] = issue["issue_size_cr"]
                self._bse_issues[row["symbol"]] = issue
            rows.append(row)
        return rows

    async def _fetch_nse_api_current_issues(self) -> List[Dict[str, Any]]:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://www.nseindia.com/market-data/all-upcoming-issues-ipo",
        }
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            await client.get("https://www.nseindia.com", headers=headers)
            response = await client.get(NSE_IPO_API_URL, headers=headers)
            if response.status_code == 200:
                data = response.json()
                return parse_nse_current_issues_payload(data)
        return []

    async def fetch_upcoming_ipos(self) -> List[Dict[str, Any]]:
        collected: List[Dict[str, Any]] = []
        successful_sources = 0
        recognized_sources = 0
        source_errors = []

        # 1. Attempt official NSE API feed first (unless http_client has been mocked for unit tests)
        is_client_mocked = getattr(http_client.get, "__func__", None) is not HTTPClient.get
        if not is_client_mocked:
            try:
                api_rows = await self._fetch_nse_api_current_issues()
                if api_rows:
                    collected.extend(api_rows)
                    successful_sources += 1
                    recognized_sources += 1
                    logger.info("Official NSE API yielded %s live IPO records.", len(api_rows))
            except Exception as exc:
                logger.info("NSE API feed not available (%s); checking HTML sources.", type(exc).__name__)

        # 2. BSE's own feed. Its public-issue page is built in the browser, so its HTML holds no table.
        nse_read, bse_read = bool(collected), False
        if not is_client_mocked:
            try:
                bse_rows = await asyncio.to_thread(self._read_bse_issues, list(collected), source_errors)
                collected.extend(bse_rows)
                bse_read = True
                successful_sources += 1
                recognized_sources += 1
                logger.info("Official BSE API yielded %s open or upcoming IPO records.", len(bse_rows))
            except Exception as exc:
                source_errors.append(f"BSE India:{type(exc).__name__}")
                logger.warning("BSE API feed not available (%s); checking its HTML page.", type(exc).__name__)

        # 3. Query official HTML pages for any exchange whose feed did not answer
        sources = (
            ("NSE India", NSE_IPO_URL),
            ("BSE India", BSE_IPO_URL),
        )
        for source_name, url in sources:
            if (source_name == "NSE India" and nse_read) or (source_name == "BSE India" and bse_read):
                continue
            try:
                headers = {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                    "Referer": "https://www.nseindia.com/" if source_name == "NSE India" else "https://www.bseindia.com/",
                }
                if source_name == "BSE India":
                    headers["Origin"] = "https://www.bseindia.com"
                response = await http_client.get(url, headers=headers, timeout=45.0)
                successful_sources += 1
                if _has_recognized_issue_table(response.text):
                    recognized_sources += 1
                    parsed = _parse_official_issue_tables(response.text, source_name=source_name, source_url=url)
                    logger.info("Official IPO source %s yielded %s table rows.", source_name, len(parsed))
                    collected.extend(parsed)
                else:
                    if collected:
                        logger.info("Official IPO source %s returned SPA/unrecognized table; exchange coverage fulfilled.", source_name)
                    else:
                        source_errors.append(f"{source_name}:UNRECOGNIZED_LAYOUT")
            except Exception as exc:
                source_errors.append(f"{source_name}:{type(exc).__name__}")
                logger.warning("Official IPO source %s could not be retrieved or parsed (%s).", source_name, type(exc).__name__)

        if successful_sources == 0:
            raise RuntimeError("All official IPO sources failed: " + ", ".join(source_errors))
        if recognized_sources == 0:
            raise RuntimeError("No official IPO source layout was recognized: " + ", ".join(source_errors))
        self.last_source_errors = list(source_errors)
        self.last_source_status = "PARTIAL" if source_errors else "SUCCESS"
        if source_errors:
            logger.warning("IPO discovery has partial source coverage; some official sources were unavailable or unrecognized.")

        deduped: Dict[str, Dict[str, Any]] = {}
        for row in collected:
            key = _norm(row["company_name"])
            if key not in deduped:
                deduped[key] = row
            else:
                # Preserve both source references for later verification.
                previous = deduped[key]
                previous["additional_source_url"] = row.get("source_url")
                previous["additional_source_name"] = row.get("source_name")
                existing_links = previous.setdefault("document_links", [])
                known_urls = {item.get("source_url") for item in existing_links if isinstance(item, dict)}
                for document in row.get("document_links", []):
                    if document.get("source_url") not in known_urls:
                        existing_links.append(document)
                        known_urls.add(document.get("source_url"))
                conflicts = previous.setdefault("source_conflicts", [])
                for date_key in ("verified_open_date", "verified_close_date"):
                    existing_value = previous.get(date_key)
                    incoming_value = row.get(date_key)
                    if existing_value and incoming_value:
                        existing_date = _parse_date_value(existing_value)
                        incoming_date = _parse_date_value(incoming_value)
                        if existing_date and incoming_date and existing_date != incoming_date:
                            conflicts.append({
                                "field": date_key,
                                "source_a": previous.get("source_name"),
                                "value_a": existing_value,
                                "source_b": row.get("source_name"),
                                "value_b": incoming_value,
                            })
                            previous.pop(date_key, None)
                        elif not existing_date and not incoming_date and str(existing_value).strip() != str(incoming_value).strip():
                            conflicts.append({
                                "field": date_key,
                                "source_a": previous.get("source_name"),
                                "value_a": existing_value,
                                "source_b": row.get("source_name"),
                                "value_b": incoming_value,
                            })
                            previous.pop(date_key, None)
                    elif incoming_value and not existing_value:
                        previous[date_key] = incoming_value
                    announced_key = date_key.replace("verified", "announced")
                    if previous.get(date_key) and not previous.get(announced_key):
                        previous[announced_key] = previous[date_key]
                if not conflicts:
                    previous.pop("source_conflicts", None)

                field_conflicts = previous.setdefault("field_conflicts", [])
                for field in ("min_price", "max_price", "lot_size", "issue_size_cr"):
                    existing_value = previous.get(field)
                    incoming_value = row.get(field)
                    if existing_value is not None and incoming_value is not None:
                        try:
                            left = float(existing_value)
                            right = float(incoming_value)
                        except (TypeError, ValueError):
                            continue
                        tolerance = max(0.01, abs(left) * 0.01) if field == "issue_size_cr" else (0.01 if field in ("min_price", "max_price") else 0.0)
                        if abs(left - right) > tolerance:
                            field_conflicts.append({
                                "field": field,
                                "source_a": previous.get("source_name"),
                                "value_a": existing_value,
                                "source_b": row.get("source_name"),
                                "value_b": incoming_value,
                            })
                            previous.pop(field, None)
                    elif incoming_value is not None and existing_value is None and field not in {
                        item.get("field") for item in field_conflicts
                    }:
                        previous[field] = incoming_value
                if not field_conflicts:
                    previous.pop("field_conflicts", None)

        if not deduped:
            logger.warning("No official IPO rows were parsed. No candidate or recommendation will be fabricated.")
        return list(deduped.values())

    async def _load_gmp_rows(self) -> Dict[str, List[Dict[str, Any]]]:
        if self._gmp_rows_by_name is not None:
            return self._gmp_rows_by_name
        try:
            response = await http_client.get(
                IPOWATCH_GMP_URL,
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; IPO-Analysis/2.0)",
                    "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                    "Referer": "https://ipowatch.cc/",
                },
                timeout=30.0,
            )
            rows = parse_ipowatch_gmp_rows(response.text)
            for row in rows:
                # Record the raw tracker wording so the open-status vocabulary can be checked later.
                logger.info("IPOWATCH status for %s: %r", row.get("company_name"), row.get("status"))
            indexed: Dict[str, List[Dict[str, Any]]] = {}
            for row in rows:
                if row.get("name_key"):
                    indexed.setdefault(row["name_key"], []).append(row)
            self._gmp_rows_by_name = indexed
            logger.info("Loaded %s IPOWATCH GMP rows as unofficial sentiment data.", len(rows))
        except Exception as exc:
            # GMP is supplementary. A site outage must not prevent official IPO discovery.
            self._gmp_rows_by_name = {}
            logger.warning("Unofficial IPOWATCH GMP source unavailable (%s).", type(exc).__name__)
        return self._gmp_rows_by_name

    async def fetch_live_gmp_for_company(self, company_name: str) -> Optional[Dict[str, Any]]:
        """Return one current/upcoming exact-name quote; zero means no fresh quote."""
        key = _ipo_name_key(company_name)
        if not key:
            return None
        rows = (await self._load_gmp_rows()).get(key, [])
        active = [
            row for row in rows
            if _norm(row.get("status", "")) in {"open", "upcoming", "closing today", "opening soon"}
        ]
        if len(active) != 1:
            return None
        quote = dict(active[0])
        if quote.get("gmp_value") in (None, 0):
            return None
        quote["captured_at"] = datetime.now(timezone.utc).isoformat()
        return quote

    async def fetch_live_gmp(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Compatibility wrapper for callers that have a company name as the symbol."""
        return await self.fetch_live_gmp_for_company(symbol)

    async def _load_nse_subscription_rows(self) -> Dict[str, Dict[str, Any]]:
        """Fetch NSE's current-issue feed once per run (official NSE site, owner-confirmed)."""
        if getattr(self, "_nse_subscription_rows", None) is not None:
            return self._nse_subscription_rows
        self._nse_subscription_rows = {}
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://www.nseindia.in/market-data/all-upcoming-issues-ipo",
        }
        try:
            from src.ingestion.nse_subscription import NSE_SUBSCRIPTION_URL, parse_nse_subscription_payload

            async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
                await client.get("https://www.nseindia.in/market-data/all-upcoming-issues-ipo", headers=headers)
                response = await client.get(NSE_SUBSCRIPTION_URL, headers=headers)
                if response.status_code == 200:
                    self._nse_subscription_rows = parse_nse_subscription_payload(response.json())
                else:
                    logger.warning("NSE subscription feed returned HTTP %s; no subscription data this run.", response.status_code)
        except Exception as exc:
            # Subscription is supplementary. A failure must not block IPO discovery.
            logger.warning("NSE subscription feed unavailable (%s).", type(exc).__name__)
        return self._nse_subscription_rows

    async def fetch_subscription_status(self, symbol: str) -> Optional[Dict[str, Any]]:
        """Latest bid multiple for one issue: NSE's figure, or BSE's when the issue is not on NSE."""
        symbol = str(symbol or "").strip().upper()
        rows = await self._load_nse_subscription_rows()
        if symbol in rows or symbol not in self._bse_issues:
            return rows.get(symbol)
        bids = await asyncio.to_thread(issue_bids, self._bse_issues[symbol])
        return {"overall_times": bids["times"]} if bids else None
