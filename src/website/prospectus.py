"""Facts from an IPO's Red Herring Prospectus: three years of financials, price against similar companies,
where the money goes, court cases, and how fast the sector is expected to grow.

SEBI prescribes most of these tables, so their wording is close to standard. The patterns were written from the
prospectuses of 58 IPOs of November and December 2026. Nothing here gives an opinion: see rating.py.

A financial table is used only when it agrees with itself: profit divided by revenue must match the profit
margin printed in the same table. A table that fails is dropped, and the page says the figures were not read.
"""

import io
import itertools
import re
import zipfile
from typing import Any, Dict, Iterable, List, Optional, Tuple

import pypdfium2 as pdfium

PARSER_VERSION = 1  # raise this when the patterns change, so that stored facts are read again
MAX_FILE_BYTES, MAX_PAGES = 120_000_000, 900
MAX_SECTOR_GROWTH = 35  # a forecast above this is for a tiny niche, not for the market

_MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
_UNITS = (("crore", r"crores?|\bcr\b"), ("million", r"millions?|\bmn\b"), ("lakh", r"lakhs?|lacs?"), ("thousand", r"thousands?|'000"))
_CRORE = {"crore": 1.0, "million": 0.1, "lakh": 0.01, "thousand": 0.0001}


def read_pages(content: bytes) -> List[str]:
    """Text of every page, each as one line. A zip may also hold the general document and forms: the prospectus is the longest PDF."""
    files = [content]
    if content[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            files = [
                archive.read(item) for item in archive.infolist()
                if item.filename.lower().endswith(".pdf") and item.file_size <= MAX_FILE_BYTES
            ]
    best: List[str] = []
    for data in files:
        if not data.lstrip()[:4] == b"%PDF":
            continue
        document = pdfium.PdfDocument(data)
        try:
            if len(document) <= len(best):
                continue
            best = []
            for number in range(min(len(document), MAX_PAGES)):
                page = document[number]
                text = page.get_textpage()
                best.append(flat(text.get_text_bounded()))
                text.close()
                page.close()
        finally:
            document.close()
    if not best:
        raise ValueError("no prospectus in the file")
    return best


def flat(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\u00a0", " ").replace("\ufffe", "-"))


# ------------------------------------------------------------------ periods and numbers
_SHORT_MONTHS = "Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec"
_PERIOD = re.compile(
    r"\b(?P<d4>\d{1,2})[-./](?P<m4>\d{1,2})[-./](?P<y4>20\d\d)\b|"
    rf"(?P<month>{_MONTHS})\s+(?P<day>\d{{1,2}})\s*,?\s*(?P<year>20\d\d)|"
    rf"(?P<day2>\d{{1,2}})(?:st|nd|rd|th)?\s+(?P<month2>{_MONTHS})\s*,?\s*(?P<year2>20\d\d)|"
    rf"\b(?P<month3>{_SHORT_MONTHS})[a-z]{{0,6}}\s?[-–'’]\s?(?P<year3>\d\d)(?!\d)|"
    r"(?:Fiscals?|F\.?Y\.?|Financial\s+Years?)(?:\s+Year)?\s*-?\s*(?:ended\s+)?(?P<from>20\d\d)\s*[-–/]\s*(?P<to>\d{2,4})|"
    r"(?:Fiscals?|F\.?Y\.?|Financial\s+Years?)(?:\s+Year)?\s*-?\s*['’]?(?P<fy>20\d\d|\d\d)(?!\d)|"
    r"\b(?P<from2>20\d\d)\s*[-–]\s*(?P<to2>\d\d)\b",
    re.IGNORECASE,
)


def find_periods(text: str) -> List[Dict[str, Any]]:
    """Periods in the order they are written: {year, month}. Month 3 is a full year, anything else a part year."""
    found = []
    for match in _PERIOD.finditer(text):
        part = match.groupdict()
        month = part["month"] or part["month2"]
        if part["y4"]:
            number, year = int(part["m4"]), int(part["y4"])
        elif month:
            number = _MONTHS.lower().split("|").index(month.lower()) + 1
            year = int(part["year"] or part["year2"])
        elif part["month3"]:
            number = _SHORT_MONTHS.lower().split("|").index(part["month3"].lower()) + 1
            year = 2000 + int(part["year3"])
        else:
            last = part["to"] or part["to2"] or part["fy"]
            number, year = 3, int(last) if len(last) == 4 else 2000 + int(last)
        found.append({"year": year, "month": number})
        # "March 31, 2026 2025 2024": the later years are printed without repeating the month.
        rest = text[match.end():]
        if number != 3:
            # "June 30, 2026 2026 2025 2024": at least two years in a row after a part year are full years.
            run = re.match(r"\s+(20\d\d)\s+(20\d\d)(?=\s)", rest)
            if run and int(run.group(1)) == year and int(run.group(2)) == year - 1:
                number = 3
        while number == 3:
            bare = re.match(r"(?:\s*,)?(?:\s*and)?\s+(20\d\d)(?=[\s,:]|$)(?!\s*[-–/]\s*\d)", rest)
            if not bare:
                break
            found.append({"year": int(bare.group(1)), "month": 3})
            rest = rest[bare.end():]
    return found


_NUMBER = r"\(?\s?[-–−]?\s?(?:₹\s?)?\d[\d,]*(?:\.\d+)?\s?%?\s?\)?\s?%?"
_BLANK = r"N\.?\s?A\.?|Nil|[-–—]|\[●\]"
_VALUE = re.compile(rf"\s*(?P<value>{_NUMBER}|{_BLANK})(?:\s*[*#^$@&]+)?(?=\s|$)", re.IGNORECASE)


def to_number(text: str) -> Optional[float]:
    digits = re.search(r"\d[\d,]*(?:\.\d+)?", text)
    if not digits:
        return None
    value = float(digits.group(0).replace(",", ""))
    return -value if re.search(r"^\s*\(|[-–−]\s?(?:₹\s?)?\d", text) else value


def _in_order(label: str, text: str) -> Iterable[Any]:
    """Matches of the first wording, then of the next one. Wordings are separated by a line break."""
    for wording in label.split("\n"):
        yield from re.finditer(wording, text, re.IGNORECASE)


_LEAD = re.compile(
    r"^(?:\s*(?:\((?:in\s|₹|rs|%|times|x\b|ratio)[^)]{0,40}\)|\([“\"'][^)]{2,30}\)|(?:non[- ]?)?gaap(?: measure)?|in\s?₹|₹|in|rs\.?|inr|millions?|mn\b|lakhs?|lacs?|"
    r"crores?|cr\b|thousands?|%|percentage|ratio|times|number|in times|x\b|\(\d{1,2}\)|\([ivx]+\)|\(%\)|[*#^:]+))*", re.IGNORECASE,
)


def _values(text: str, columns: int, exact: bool) -> List[Optional[float]]:
    """The values at the start of the text, after footnote marks and units. Empty when there are not enough.

    With exact, a row with more values than columns is refused, because the values may belong to other columns."""
    rest = text[:400]
    rest = rest[_LEAD.match(rest).end():]
    values: List[Optional[float]] = []
    while len(values) < columns:
        found = _VALUE.match(rest)
        if not found:
            return []
        values.append(to_number(found.group("value")))
        rest = rest[found.end():]
    if exact and _VALUE.match(rest) and not re.match(r"\s*(?:\(\d{1,2}\)|[-–—])", rest):
        return []
    return values if any(value is not None for value in values) else []


def read_row(text: str, label: str, columns: int, exact: bool = False) -> List[Optional[float]]:
    """The values printed after a row's label, one for each column. Empty when the text has no such row."""
    for match in _in_order(label, text):
        values = _values(text[match.end():], columns, exact)
        if values:
            return values
    return []


def find_unit(text: str) -> Optional[str]:
    """The unit named in a table's heading, such as "(₹ in lakhs)"."""
    match = re.search(r"(?:₹|rs\.?|inr|rupees|amounts?)\s*(?:are\s+)?(?:in\s+)?(?:indian\s+rupees\s+)?(?:₹\s*)?(crores?|cr\b|millions?|mn\b|lakhs?|lacs?|thousands?)|in\s+(?:₹|rs\.?|inr)?\s*(crores?|millions?|lakhs?|lacs?|thousands?)", text, re.IGNORECASE)
    if not match:
        return None
    word = (match.group(1) or match.group(2)).lower()
    return next(name for name, pattern in _UNITS if re.match(pattern, word, re.IGNORECASE))


# ------------------------------------------------------------------ financials
_LOSS = r"(?:\s*/?\s*\(\s*loss\s*\))?"
_SPAN = r"for\s+the\s+(?:financial\s+)?(?:year|period)(?:\s*/\s*(?:years?|periods?))?"
_NO_RATIO = r"(?!\s*(?:\([^)]{2,20}\)\s*)?(?:margins?|\(?%|growth|cagr|as\s+a))"
_SHARE_OF = r"(?:\s+as\s+(?:a\s+)?(?:%|percentage)\s+of\s+(?:total\s+income|revenue(?:\s+from\s+operations?)?))?"
# Different wordings for a row are on separate lines. The first wording found in the table is used.
_ROWS = {
    "revenue": "revenue\\s+(?:from\\s+)?operations?\noperating\\s+revenue\ntotal\\s+(?:revenue|income)\n\\brevenue\\b",
    "ebitda": r"(?<!adjusted )(?:operating\s+)?\bebitda\b" + _NO_RATIO,
    "profit": "\n".join((
        r"(?<!adjusted )\bpat\b(?:\s*\([^)]{6,60}\))?" + _NO_RATIO,
        rf"(?<!adjusted )profit{_LOSS}\s+after\s+tax(?:\s+{_SPAN})?(?:\s*\(pat\))?" + _NO_RATIO,
        rf"(?<!adjusted )profit{_LOSS}\s+{_SPAN}(?:\s*\(pat\))?" + _NO_RATIO,
    )),
    "profit_margin": rf"(?<!adjusted )(?:\bpat|profit{_LOSS}\s+after\s+tax|profit{_LOSS}\s+{_SPAN}|net\s+profit|restated\s+profit{_LOSS}|\bnet)\s*(?:\(pat\)\s*)?(?:margins?|%){_SHARE_OF}",
    "total_income": r"total\s+(?:income|revenue)(?!\s+growth)",
    "net_worth": "net\\s*worth\\b\ntotal\\s+equity\\b",
    "roe": r"return\s+on\s+(?:average\s+)?(?:equity|net\s*worth)|\broe\b|\bronw\b",
    "roce": r"return\s+on\s+(?:average\s+)?capital\s+employed|\broce\b",
    "debt_equity": r"(?:net\s+)?debt\s*(?:to|[-–/:])?\s*equity(?:\s+ratio)?",
}


def _columns(text: str, first_row: int) -> Iterable[List[Dict[str, Any]]]:
    """Possible headings above the first row, longest first: the last periods named, without a repeat."""
    named = find_periods(text[max(0, first_row - 1000):first_row])
    for length in range(min(5, len(named)), 1, -1):
        periods = named[-length:]
        if len({(period["year"], period["month"]) for period in periods}) == length and _in_sequence(periods):
            yield periods


def _in_sequence(periods: List[Dict[str, Any]]) -> bool:
    """Full years follow each other without a gap, in one direction. A heading read wrongly fails this."""
    years = [period["year"] for period in periods if period["month"] == 3]
    steps = {later - earlier for earlier, later in zip(years, years[1:])}
    full = [position for position, period in enumerate(periods) if period["month"] == 3]
    together = not full or full[-1] - full[0] == len(full) - 1
    return len(years) >= 2 and len(steps) == 1 and steps <= {1, -1} and together


def read_financials(pages: List[str]) -> Optional[Dict[str, Any]]:
    """The first self-consistent table with revenue and profit for at least two full years."""
    for index, page in enumerate(pages):
        text = page
        if not re.search(r"ebitda|return on|margin|\bro[en]w?\b", text, re.IGNORECASE) or len(find_periods(text)) < 2:
            continue
        for start in _in_order(_ROWS["revenue"], text):
            for columns in _columns(text, start.start()):
                # The revenue row must stand directly under this heading. A mention in a sentence does not count.
                revenue = _values(text[start.end():], len(columns), exact=True)
                if not revenue:
                    continue
                table = text[start.start():start.start() + 2600]
                rows = {
                    name: read_row(table, label, len(columns), exact=name in ("profit", "profit_margin"))
                    for name, label in _ROWS.items()
                }
                rows["revenue"] = revenue
                percent = _checked(rows)
                unit = _table_unit(text, start) if percent else None
                if percent and unit:
                    periods = _periods(columns, rows, _CRORE[unit], percent)
                    if len([item for item in periods if item["month"] == 3]) >= 2:
                        return {"page": index + 1, "unit": unit, "periods": periods}
    return None


_TO_VALUE = r"(?=\s\(?\s?-?\d|\s-\s)"  # the row's words end where its values start
_EPS_ROW = rf"\bbasic\b[^\d]{{0,130}}?{_TO_VALUE}"


def _noted(text: str, label: str, columns: int) -> List[Optional[float]]:
    """A row of a full profit statement, which may print a note number before the values."""
    for match in _in_order(label, text):
        rest = text[match.end():]
        values = _values(rest, columns, exact=True)
        if values:
            return values
        values = _values(rest, columns + 1, exact=True)
        if values and values[0] is not None and values[0] == int(values[0]) and 0 < values[0] < 100:
            return values[1:]
    return []


def read_statement(pages: List[str], eps: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Revenue and profit from the restated profit statement, for companies whose indicators print no margin.

    The statement ends with earnings per share. They must equal the separate EPS table in the same years. Without
    that table, revenue and other income must add up to total income, and profit must move with the EPS."""
    for index, page in enumerate(pages):
        if not re.search(r"profit|loss", page, re.IGNORECASE) or not re.search(r"total\s+income|revenue\s+from\s+operations", page, re.IGNORECASE):
            continue
        text = page + " " + (pages[index + 1] if index + 1 < len(pages) else "")
        for start in _in_order("revenue\\s+from\\s+operations?\ntotal\\s+income", page):
            for columns in _columns(text, start.start()):
                table = text[start.start():start.start() + 7000]
                count = len(columns)
                earnings = _noted(table, _EPS_ROW, count)
                if not earnings:
                    continue
                rows = {name: [] for name in _ROWS}
                rows["revenue"] = _noted(table, _ROWS["revenue"], count)
                rows["profit"] = _noted(table, rf"(?:net\s+)?profit\s*(?:/?\s*\(loss\))?\s*(?:after\s+tax\s*)?(?:{_SPAN})[^\d]{{0,70}}?{_TO_VALUE}", count)
                unit = _table_unit(text, start)
                if not rows["revenue"] or not rows["profit"] or not unit:
                    continue
                if eps:
                    proven = _same_years(columns, earnings, eps)
                else:
                    proven = _adds_up(table, rows["revenue"], count) and _steady(columns, rows["profit"], earnings)
                periods = _periods(columns, rows, _CRORE[unit], 1.0) if proven else []
                if len([item for item in periods if item["month"] == 3]) >= 2:
                    return {"page": index + 1, "unit": unit, "periods": periods}
    return None


def _same_years(columns: List[Dict[str, Any]], earnings: List[Optional[float]], eps: Dict[str, Any]) -> bool:
    known = [(value, eps["years"].get(str(column["year"]))) for column, value in zip(columns, earnings) if column["month"] == 3]
    return len(known) >= 2 and all(
        value is not None and year is not None and abs(value - year) <= max(0.02, abs(year) * 0.01) for value, year in known
    )


def _adds_up(table: str, revenue: List[Optional[float]], count: int) -> bool:
    other, total = _noted(table, r"other\s+income", count), _noted(table, r"total\s+income", count)
    return bool(other and total) and all(
        None not in (one, two, both) and abs(one + two - both) <= max(1.0, abs(both) * 0.002) for one, two, both in zip(revenue, other, total)
    )


def _steady(columns: List[Dict[str, Any]], profit: List[Optional[float]], earnings: List[Optional[float]]) -> bool:
    counts = [one / two for column, one, two in zip(columns, profit, earnings) if column["month"] == 3 and one is not None and two]
    return len(counts) >= 2 and min(counts) > 0 and max(counts) <= 1.5 * min(counts)


def read_cash(pages: List[str]) -> Optional[Dict[str, Any]]:
    """Cash from running the business in each full year, in crore.

    The three parts of the cash flow statement must add up to its net change in cash, in every year."""
    for index, page in enumerate(pages[40:], start=40):
        if not re.search(r"operating\s+activit", page, re.IGNORECASE) or not re.search(r"cash\s+flow", page, re.IGNORECASE):
            continue
        text = page + " " + (pages[index + 1] if index + 1 < len(pages) else "")
        start = re.search(r"operating\s+activit(?:y|ies)|profit[^\d]{0,40}before\s+tax", page, re.IGNORECASE)
        for columns in _columns(text, start.start()):
            count = len(columns)
            parts = [_noted(text, rf"net\s+cash[^\d]{{0,70}}?{kind}\s+activit(?:y|ies)[^\d]{{0,20}}?{_TO_VALUE}", count) for kind in ("operating", "investing", "financing")]
            change = _noted(text, rf"net\s+\(?(?:increase|decrease|change)[^\d]{{0,90}}?{_TO_VALUE}", count)
            unit = find_unit(text[:900]) or find_unit(text)
            if not all(parts) or not change or not unit:
                continue
            sums = [sum(part[place] or 0 for part in parts) for place in range(count)]
            if all(abs(total - (net or 0)) <= max(1.0, abs(total) * 0.01) for total, net in zip(sums, change)):
                years = {str(column["year"]): round((value or 0) * _CRORE[unit], 2) for column, value in zip(columns, parts[0]) if column["month"] == 3}
                return {"page": index + 1, "years": years}
    return None


def _table_unit(text: str, start: Any) -> Optional[str]:
    near = re.search(r"\b(crores?|millions?|mn|lakhs?|lacs?|thousands?)\b", text[start.end():start.end() + 45], re.IGNORECASE)
    if near:
        return next(name for name, pattern in _UNITS if re.match(pattern, near.group(1), re.IGNORECASE))
    return find_unit(text[max(0, start.start() - 600):start.start() + 200]) or find_unit(text)


def _checked(rows: Dict[str, List[Optional[float]]]) -> Optional[float]:
    """1 or 100, the factor that turns the table's ratios into percent, when the table agrees with itself."""
    if not rows["revenue"] or not rows["profit"]:
        return None
    for whole in ("revenue", "total_income"):
        for factor in (1.0, 100.0):
            if rows[whole] and _agrees(rows["profit"], rows[whole], rows["profit_margin"], factor):
                return factor
    # Lenders print no profit margin. Their return on equity must match profit and net worth instead.
    worth = rows["net_worth"]
    return 1.0 if worth and rows["roe"] and _agrees(rows["profit"], worth, rows["roe"], 1.0, tolerance=0.12) else None


def _agrees(part: List[Optional[float]], whole: List[Optional[float]], ratios: List[Optional[float]], factor: float, tolerance: float = 0.025) -> bool:
    """Every ratio in the table matches the figures beside it."""
    checked = 0
    for top, bottom, ratio in zip(part, whole, ratios):
        if top is None or not bottom or ratio is None:
            continue
        actual = top / bottom * 100
        if actual * ratio < 0:
            return False
        gap = abs(actual) - abs(ratio * factor)
        # Dividing by total income, which includes other income, gives a slightly smaller margin.
        if gap < -max(0.3, abs(actual) * tolerance) or gap > max(0.3, abs(actual) * max(tolerance, 0.09)):
            return False
        checked += 1
    return checked >= 2


def times(value: Optional[float], factor: float) -> Optional[float]:
    return None if value is None else round(value * factor, 2)


def _periods(columns: List[Dict[str, Any]], rows: Dict[str, List[Optional[float]]], scale: float, percent: float) -> List[Dict[str, Any]]:
    found = []
    for position, column in enumerate(columns):
        def value(name: str) -> Optional[float]:
            return rows[name][position] if rows.get(name) else None

        revenue, profit, ebitda = value("revenue"), value("profit"), value("ebitda")
        if revenue is None or profit is None:
            continue
        item = {
            "year": column["year"], "month": column["month"],
            "revenue_cr": round(revenue * scale, 2), "profit_cr": round(profit * scale, 2),
            "ebitda_cr": None if ebitda is None else round(ebitda * scale, 2),
            "profit_margin_pct": round(profit / revenue * 100, 1) if revenue else None,
            "roe_pct": times(value("roe"), percent), "roce_pct": times(value("roce"), percent), "debt_equity": value("debt_equity"),
        }
        found.append(item)
    return sorted(found, key=lambda item: (item["year"], item["month"]))


# ------------------------------------------------------------------ price against earnings and peers
def read_weighted(pages: List[str], heading: str) -> Optional[Dict[str, Any]]:
    """A "2026 7.84 3, 2025 5.44 2, 2024 4.51 1, Weighted Average 6.49" table.

    SEBI asks for these weights, so the printed average proves that the years and values were read correctly."""
    for index, page in enumerate(pages):
        text = page
        for end in re.finditer(r"weighted\s+average(?:\s+(?:eps|ronw|return|of)[^\d(]{0,40})?\s*[:*#]*\s*(\(?-?\d[\d,.]*\)?)", text, re.IGNORECASE):
            before = text[max(0, end.start() - 620):end.start()]
            if not re.search(heading, before, re.IGNORECASE):
                continue
            rows = {}
            for row in re.finditer(r"(20\d\d)(?:\s*[-–]\s*(\d\d))?[*#^]*\s*:?\s+((?:\(?-?\d[\d,]*(?:\.\d+)?\)?\s*%?[*#^]*\s+){1,3}?)([321])(?=\s|$)", before):
                year = 2000 + int(row.group(2)) if row.group(2) else int(row.group(1))
                rows[int(row.group(4))] = (year, to_number(row.group(3)))
            average = to_number(end.group(1))
            if set(rows) != {1, 2, 3} or average is None or any(value is None for _, value in rows.values()):
                continue
            expected = sum(weight * rows[weight][1] for weight in rows) / 6
            if rows[3][0] != rows[2][0] + 1 or rows[2][0] != rows[1][0] + 1 or abs(expected - average) > max(0.03, abs(average) * 0.02):
                continue
            return {"page": index + 1, "years": {str(year): value for year, value in rows.values()}, "latest": rows[3][1], "year": rows[3][0]}
    return None


def read_peers(pages: List[str]) -> Optional[Dict[str, Any]]:
    """Highest, lowest and average price-to-earnings ratio of the listed companies named as peers.

    Some companies state that no listed company is comparable: then none is true."""
    for index, page in enumerate(pages[50:260], start=50):
        start = re.search(r"industry\s+(?:peer\s+)?(?:group\s+)?(?:p\s?/\s?e|price)|particulars\s+(?:industry\s+)?p\s?/\s?e|average\s+p\s?/\s?e\s+ratio\s+is\s+as\s+follows", page, re.IGNORECASE)
        if not start:
            continue
        text = page[start.start():start.start() + 620]
        if re.search(r"\bno\s+(?:\w+\s+)?listed\s+(?:companies|peers|entit)|not\s+any\s+listed", text, re.IGNORECASE):
            return {"page": index + 1, "none": True}
        values = {}
        for name, label in (("high", "highest"), ("low", "lowest"), ("average", r"(?:industry\s+)?(?:average|composite)")):
            found = re.search(label + r"(?:\s*\([^)]*\))?\D{0,45}?\s(\d[\d,]*(?:\.\d+)?)(?=\s|$|x)", text, re.IGNORECASE)
            values[name] = to_number(found.group(1)) if found else None
        if values["high"] and values["low"]:
            low, high = sorted((values["low"], values["high"]))
            average = values["average"]
            return {"page": index + 1, "low": low, "high": high, "average": average if average and low <= average <= high else None}
    return None


# ------------------------------------------------------------------ the offer: size, sellers, use of the money
def read_shares(pages: List[str]) -> Dict[str, Any]:
    """Shares before and after the offer, and how many are new or sold by existing owners."""
    found: Dict[str, Any] = {}
    for index, page in enumerate(pages[:160]):
        text = page
        before = re.search(r"equity\s+shares[^.]{0,50}(?:outstanding|issued)[^.]{0,40}?(?:prior\s+to|before)\s+the\s+(?:offer|issue)[^\d]{0,90}([\d,]{7,})\s+(?:fully\s+paid[- ]?up\s+)?equity", text, re.IGNORECASE)
        if not before:
            continue
        found = {"page": index + 1, "shares_before": int(to_number(before.group(1)))}
        after = re.search(r"equity\s+shares[^.]{0,50}(?:outstanding|issued)[^.]{0,40}?(?:after|post)\s+the\s+(?:offer|issue)[^\d\[]{0,40}([\d,]{7,})\s+(?:fully\s+paid[- ]?up\s+)?equity", text, re.IGNORECASE)
        if after and to_number(after.group(1)) >= found["shares_before"]:
            found["shares_after"] = int(to_number(after.group(1)))
        break
    near = pages[:3] + (pages[max(0, found["page"] - 3):found["page"]] if found else [])
    for name, label in (("fresh", r"fresh\s+issue"), ("sale", r"offer\s+for\s+sale")):
        for text in near[::-1]:
            part = next((item for item in map(lambda place: _offer_part(text, place), re.finditer(label, text, re.IGNORECASE)) if item), None)
            if part:
                found.update({f"{name}_{key}": value for key, value in part.items()})
                break
    if not re.search(r"offer\s+for\s+sale|selling\s+shareholder", " ".join(near), re.IGNORECASE):
        found["sale_shares"] = 0
    return found


def _offer_part(text: str, place: Any) -> Dict[str, Any]:
    """Shares or rupees printed after "Fresh Issue" or "Offer for Sale". "Fresh Issue and Offer for Sale" names
    the kind of issue, not an amount, so it is passed over."""
    if re.search(r"fresh\s+issue\s*(?:\(\d\)\s*)?(?:and|&|cum|/|,)\s*(?:an?\s+)?$", text[max(0, place.start() - 40):place.start()], re.IGNORECASE):
        return {}
    rest = text[place.end():place.end() + 330]
    if re.match(r"\s*(?:\(\d\)\s*)?(?:and|&|cum|/|,)\s*(?:an?\s+)?offer\s+for\s+sale", rest, re.IGNORECASE):
        return {}
    shares = re.match(r"(?:\s*(?:\(\d\)|[*#^]))*[^.₹\d\[]{0,60}?(?:up\s?to\s*)?(\[●\]|[\d,]{6,})[*#^]*\s*(?:fully\s+paid[- ]?up\s+)?equity\s+shares", rest, re.IGNORECASE)
    if not shares:
        return {}
    found: Dict[str, Any] = {}
    if shares.group(1)[0] != "[":
        found["shares"] = int(to_number(shares.group(1)))
    amount = re.match(r".{0,120}?aggregating\s+(?:up\s?to|to)?\s*(?:₹|rs\.?)\s*([\d,]+(?:\.\d+)?)\s*(million|crore|lakh|thousand)", rest[shares.end():], re.IGNORECASE)
    if amount:
        found["cr"] = round(to_number(amount.group(1)) * _CRORE[amount.group(2).lower()], 2)
    return found


def read_offer_text(text: str, price: Optional[float]) -> Optional[Dict[str, float]]:
    """New shares and shares sold by owners, in crore, from the exchange's own sentence, such as "Fresh Issue
    aggregating up to Rs. 2,000 million and Offer for Sale of up to 26,437,236 Equity Shares"."""
    main = re.split(r"\(?\s*(?:including|anchor)\b", flat(text), maxsplit=1, flags=re.IGNORECASE)[0]
    found = {"fresh_cr": 0.0, "sale_cr": 0.0}
    for name, label in (("fresh_cr", r"fresh\s+issue"), ("sale_cr", r"offer\s+(?:for|of)\s+sales?")):
        part = re.search(label + r"[^\d]{0,60}?(?P<rupees>rs\.?\s*|₹\s*)?(?P<number>\d[\d,]*(?:\.\d+)?)\s*(?P<unit>million|crore|lakh|equity)?", main, re.IGNORECASE)
        if not part:
            continue
        number, unit = to_number(part.group("number")), (part.group("unit") or "").lower()
        if unit in _CRORE:
            found[name] = round(number * _CRORE[unit], 2)
        elif price:
            found[name] = round(number * price / 1e7, 2)
        else:
            return None
    return found if found["fresh_cr"] + found["sale_cr"] > 0 else None


def bse_offer(shares: Dict[str, Any], official: Optional[float], price: Optional[float]) -> Optional[Dict[str, float]]:
    """The same split for a BSE-only issue. BSE gives one number of shares, sometimes without the anchor part, so
    the prospectus says how many are new."""
    if not price:
        return None
    after, before = shares.get("shares_after"), shares.get("shares_before")
    fresh = after - before if after and before and after > before else shares.get("fresh_shares")
    if not fresh:
        return None
    sale = shares.get("sale_shares") or 0
    if sale == fresh:  # the same number read twice
        sale = 0
    if official and official > fresh:
        sale = official - fresh
    return {"fresh_cr": round(fresh * price / 1e7, 2), "sale_cr": round(sale * price / 1e7, 2)}


PURPOSES = (
    ("repay", "repay loans", r"re-?payment|pre-?payment|repay|borrowings|bridge loan"),
    ("working", "day-to-day working capital", r"working\s+capital"),
    ("buy", "buy other companies", r"inorganic|acquisitions?(?!\s+of\s[^.;]{0,60}?(?:machine|equipment|land\b|software|building|office|plant|vehicle|premises|property))"),
    ("build", "new plant, machines or outlets", r"capital\s+expenditure|capex|balance\s+payment|machiner|equipment|setting\s+up|construction|factory|plant|expansion|purchase\s+of|stores|outlets|warehouse|vehicles|land"),
    ("lend", "more money to lend", r"capital\s+base|capital\s+requirements\s+arising|onward\s+lending|tier[\s-]*i\b"),
    ("market", "marketing and brand", r"marketing|brand|advertis|customer\s+acquisition"),
    ("tech", "technology and research", r"technolog|software|research|product\s+development|cloud|digital"),
    ("general", "general company needs", r"general\s+corporate"),
)


def purpose_of(text: str) -> Optional[str]:
    return next((key for key, _, pattern in PURPOSES if re.search(pattern, text, re.IGNORECASE)), None)


def read_uses(pages: List[str]) -> Optional[Dict[str, Any]]:
    """What the new money is for. Amounts only where the table gives one for each purpose."""
    for index, page in enumerate(pages[:260]):
        text, best = page, []
        for end in re.finditer(r"general\s+corporate\s+purposes?[#*^@()\d\s;,.]*?(?:\[●\]|\d[\d,]*\.\d+)", text, re.IGNORECASE):
            before = text[max(0, end.start() - 1500):end.start()]
            head = list(re.finditer(r"(?:particulars|objects?)\b[^.]{0,160}?(?:₹|rs\.?|inr|amount)[^.\d]{0,40}?(crore|million|lakh|lac|thousand)s?\)?", before, re.IGNORECASE)) or list(
                re.finditer(r"\((?:₹|rs\.?|inr)[^()\d]{0,20}?(crore|million|lakh|lac|thousand)s?\)\s+(?:s(?:r|l)?\.?\s*no\.?\s+)?(?:particulars|objects?)\b", before, re.IGNORECASE))
            if not head:
                continue
            unit = find_unit("₹ in " + head[-1].group(1))
            uses = []
            for row in re.finditer(r"([A-Za-z][^\[\]]{12,420}?)\s+(\d[\d,]*\.\d+)[*#^]*(?:\(\d\))*(?:\s+(?:\d[\d,]*\.\d+[*#^]*(?:\(\d\))*|-|nil|\[●\]))*(?=\s|$)", before[head[-1].end():], re.IGNORECASE):
                kind = purpose_of(row.group(1))
                if kind and kind != "general":
                    use = {"kind": kind, "amount_cr": round(to_number(row.group(2)) * _CRORE[unit or "crore"], 2)}
                    if use not in uses:  # the same table can come twice
                        uses.append(use)
            best = uses if len(uses) > len(best) else best  # the first table is the plain one, without spending by year
        if best:
            return {"page": index + 1, "uses": best + [{"kind": "general", "amount_cr": None}]}
    for index, page in enumerate(pages[:260]):
        text = page
        said = re.search(r"(?:utili[sz]e|deploy|use)\s+the\s+net\s+proceeds[^.:]{0,140}?(?:towards|for|:)(.{20,900}?general\s+corporate\s+purposes?)", text, re.IGNORECASE)
        if said:
            kinds = []
            for part in re.split(r"\(?\b(?:[ivx]+|\d|[a-e])[).]\s|;", said.group(1)):
                kind = purpose_of(part)
                if kind and kind not in kinds:
                    kinds.append(kind)
            if any(kind != "general" for kind in kinds):  # the sentence always ends with general purposes
                return {"page": index + 1, "uses": [{"kind": kind, "amount_cr": None} for kind in [*(k for k in kinds if k != "general"), "general"]]}
    return None


# ------------------------------------------------------------------ court cases
_CELL = r"(?:nil|n\.?\s?/?\s?a\b\.?|not\s+applicable|[-–—]|\d[\d,]*(?:\.\d+)?)(?:\s?[*#^@$&]+)?(?:\s?\(\d\))*"


def _cells(text: str, label: str) -> List[float]:
    """Counts of cases by kind, then the amount. Four or five kinds, as some tables leave out disciplinary action."""
    row = re.search(label + rf"[*#^]*\s+((?:{_CELL}\s+){{4,5}}{_CELL})(?=\s|$)", text, re.IGNORECASE)
    if not row:
        return []
    cells = [to_number(re.sub(r"\(\d\)", "", cell)) or 0.0 for cell in re.findall(_CELL, row.group(1), re.IGNORECASE)]
    return cells[:3] + [0.0] + cells[3:] if len(cells) == 5 else cells


_CASE_ROWS = (
    ("criminal", r"criminal[a-z /]*?"), ("regulatory", r"(?:statutory|regulatory|actions?)[a-z /]*?"),
    ("tax", r"(?:direct|indirect|tax)[a-z /&-]*?"), ("civil", r"(?:other|civil|material)[a-z /]*?"),
)


def read_cases(pages: List[str]) -> Optional[Dict[str, Any]]:
    """Cases against the company and criminal cases against its promoters and directors. SEBI asks for the kinds:
    criminal, tax, regulatory, disciplinary, civil, and the amount."""
    for index, page in enumerate(pages[:100]):
        if not re.search(r"criminal", page, re.IGNORECASE):
            continue
        unit = find_unit(page[max(0, page.lower().find("criminal") - 250):]) or find_unit(page)
        if not unit:
            continue
        text = page + " " + (pages[index + 1] if index + 1 < len(pages) else "")
        company = _cells(page, r"against\s+(?:the|our)\s+company")
        people = [_cells(text, rf"against\s+(?:the|our)\s+{who}") for who in ("promoters?", "directors?")]
        if not company and re.search(r"by/\s?against", page, re.IGNORECASE):
            found = re.search(rf"company\s+by\s+(?:{_CELL}\s+){{4,6}}?against\s+((?:{_CELL}\s+){{4,5}}{_CELL})(?=\s|$)", page, re.IGNORECASE)
            if found:
                company = _cells("against our company " + found.group(1), "against our company")
                civil_first = re.search(r"civil\s+proceedings?\s+criminal\s+proceedings?\s+tax", page, re.IGNORECASE)
                if civil_first and company:
                    # Civil, criminal, tax, regulatory, (other): put them in the usual order.
                    other = company[4] if len(re.findall(_CELL, found.group(1), re.IGNORECASE)) >= 6 else 0.0
                    values = [value for value in (to_number(cell) or 0.0 for cell in re.findall(_CELL, found.group(1), re.IGNORECASE))]
                    company = [values[1], values[2], values[3], 0.0, values[0] + other, values[-1]]
        if company and any(count != int(count) for count in company[:5]):
            return None  # the table gives rupees instead of the number of cases
        if company:
            return {
                "page": index + 1, "criminal": int(company[0]), "tax": int(company[1]), "regulatory": int(company[2] + company[3]),
                "civil": int(company[4]), "amount_cr": round(company[5] * _CRORE[unit], 2),
                "people_criminal": int(max((cells[0] for cells in people if cells), default=0)),
            }
        block = re.search(
            r"(?:(?:cases|litigations?)\s+(?:against|involving)\s+(?:the|our)\s+company|against\s+our\s+company(?=\s+criminal))(.{0,900}?)"
            r"(?:(?:cases|litigations?)\s+involving\s|cases\s+(?:by|against)\s|(?<!civil\s)litigations?\s+by\s|litigations?\s+(?:by|against)\s+(?:the|our)\s+(?!company)"
            r"|by\s+our\s+company\s+(?:material|criminal)|$)",
            page, re.IGNORECASE,
        )
        if block:
            counts, amount = {}, 0.0
            for name, label in _CASE_ROWS:
                for cell in re.finditer(label + rf"[\s-]+({_CELL})\s+({_CELL})(?=\s|$)", block.group(1), re.IGNORECASE):
                    if not re.search(r"\bby\s+our\b", cell.group(0), re.IGNORECASE):
                        counts[name] = counts.get(name, 0) + int(to_number(cell.group(1)) or 0)
                        amount += to_number(cell.group(2)) or 0
            if len(counts) >= 3:
                return {"page": index + 1, "criminal": 0, "tax": 0, "regulatory": 0, "civil": 0, **counts, "amount_cr": round(amount * _CRORE[unit], 2), "people_criminal": None}
    return None


# ------------------------------------------------------------------ sector and business
def read_sector(pages: List[str]) -> Optional[Dict[str, Any]]:
    """Yearly growth the industry report expects for the Indian market: the middle of all its India forecasts."""
    found = []
    for index, page in enumerate(pages[90:330], start=90):
        for sentence in re.split(r"(?<=[a-z%)])\.\s+(?=[A-Z])", page):
            if not re.search(r"\bindia(?:n|['’]s)?\b", sentence, re.IGNORECASE) or re.search(r"\bgdp\b|population|global|world|per capita|econom(?:y|ic)\b|africa|asia|europe", sentence, re.IGNORECASE):
                continue
            growth = re.search(r"(?:expected|projected|estimated|likely|anticipated|forecast(?:ed)?|poised|set)\b.{0,220}?\bCAGR\b.{0,40}?(\d{1,2}(?:\.\d+)?)\s?%|(?:expected|projected|likely|anticipated|forecast(?:ed)?|poised|set)\b.{0,160}?(\d{1,2}(?:\.\d+)?)\s?%\s+CAGR", sentence, re.IGNORECASE)
            value = float(growth.group(1) or growth.group(2)) if growth else 0
            if 1 <= value <= MAX_SECTOR_GROWTH:
                found.append((value, index + 1))
    if not found:
        return None
    found.sort()
    value, page = found[(len(found) - 1) // 2]
    return {"page": page, "growth_pct": value, "low": found[0][0], "high": found[-1][0], "forecasts": len(found)}


def read_business(pages: List[str]) -> Optional[Dict[str, Any]]:
    """One sentence on what the company does, in its own words."""
    for index, page in enumerate(pages[15:280], start=15):
        for found in re.finditer(r"(?:^|[.)”:]\s|\b(?:Overview|Business)\s)((?:Our Company is|We are|We,? [A-Z][^.]{0,40} are|Our Company,? (?:is|has been))\s(?:primarily\s|mainly\s|currently\s)?(?:an?|one of|engaged|in the business|India|among|the)\b[^.]{35,330})\.", page):
            text = found.group(1)
            if re.search(r"engaged|manufactur|provid|offer(?:s|ing)\b|operat|platform|company|brand|player|business", text, re.IGNORECASE) and not re.search(r"risk|subject to|exposed|required|liable|dependent|unable|party to|incorporated|public limited|subsidiary|member of|certified|classification|SEBI|Act\b|qualified institutional|Securities|expos|governed|permitted|register", text, re.IGNORECASE):
                return {"page": index + 1, "text": text}
    return None


def read_prospectus(pages: List[str]) -> Dict[str, Any]:
    """Every fact that could be read and checked. A missing one stays None."""
    facts = {
        "parser": PARSER_VERSION, "pages": len(pages),
        "financials": read_financials(pages),
        "eps": read_weighted(pages, r"\beps\b|earnings?\s*(?:/\s*\(?loss\)?\s*)?per"),
        "ronw": read_weighted(pages, r"ro[en]w?\b|net\s*worth"),
        "cash": read_cash(pages), "peers": read_peers(pages), "shares": read_shares(pages), "uses": read_uses(pages),
        "cases": read_cases(pages), "sector": read_sector(pages), "business": read_business(pages),
    }
    if not facts["financials"] or not years_agree(facts["financials"], facts["eps"]):
        facts["financials"] = read_statement(pages, facts["eps"])
    return facts


def years_agree(financials: Dict[str, Any], eps: Optional[Dict[str, Any]]) -> bool:
    """Profit divided by earnings per share gives a number of shares, which changes slowly. When another order of
    the years gives steadier numbers, the figures were put under the wrong years."""
    if not eps:
        return True
    pairs = [
        (item["profit_cr"], eps["years"][str(item["year"])]) for item in financials["periods"]
        if item["month"] == 3 and eps["years"].get(str(item["year"])) and abs(item["profit_cr"]) >= 0.05
    ]
    if len(pairs) < 2:
        return True

    def spread(earnings: Iterable[float]) -> float:
        counts = [profit / earning for (profit, _), earning in zip(pairs, earnings)]
        return max(counts) / min(counts) if min(counts) > 0 else float("inf")

    given = tuple(earning for _, earning in pairs)
    best = min(spread(order) for order in itertools.permutations(given))
    return spread(given) < 1.5 or spread(given) <= best * 1.3
