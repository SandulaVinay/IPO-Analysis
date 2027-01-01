"""BSE issues, bids, prices and BSE-only watchlist companies. No network access."""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.cli.website import symbol_list
from src.ingestion import bse_ipos, scrapers
from src.ingestion.bse_ipos import parse_bids, parse_issue_list, parse_issue_symbol
from src.website.bse import BseData, name_key, parse_bse_price_file, parse_listing_dates
from src.website.build import build_ipo, build_site, recent_filings, untracked_issues, watchlist_price
from src.website.sources import bse_filing_title
from src.website.watchlist import apply_requests

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 28)


def feed_row(**overrides):
    row = {"Scrip_cd": 5005, "Scrip_Name": "NEPTUNE HOLIDAYS LIMITED", "Start_Dt": "2026-12-28T00:00:00",
           "End_Dt": "2026-12-30T00:00:00", "Price_Band": "68.00 - 72.00", "IR_flag": "IPO", "Status": "L",
           "eXCHANGE_PLATFORM": "SME", "IssueSize": 4608000, "IPO_NO": 8162}
    return {**row, **overrides}


def issue(**overrides):
    return parse_issue_list({"Table": [feed_row(**overrides)]})[0]


# ---------------------------------------------------------------- BSE feeds
def test_issue_list_reads_live_and_past_rows():
    live, past = parse_issue_list({"Table": [
        feed_row(), feed_row(Start_Dt="22 Dec 2026", End_Dt="24 Dec 2026", Price_Band="84.00", IR_flag="FPO", IssueSize=None)]})
    assert (live["company_name"], live["opens"], live["closes"]) == ("Neptune Holidays Limited", TODAY, date(2026, 12, 30))
    assert (live["min_price"], live["max_price"], live["issue_size_cr"], live["issue_type"]) == (68.0, 72.0, 33.18, "SME")
    assert (past["opens"], past["min_price"], past["max_price"], past["issue_size_cr"]) == (date(2026, 12, 22), 84.0, 84.0, None)
    assert "IPONo=8162" in past["url"]


@pytest.mark.parametrize("row", [
    {"IR_flag": "RI"}, {"IR_flag": "OTB"}, {"IR_flag": "BuyBack"},
    {"IR_flag": "FPO", "eXCHANGE_PLATFORM": "MainBoard"}, {"Price_Band": None}, {"End_Dt": None},
])
def test_issue_list_leaves_out_everything_that_is_not_a_usable_ipo(row):
    assert parse_issue_list({"Table": [feed_row(**row)]}) == []


def test_bids_come_from_the_total_row():
    rows = [{"col2": "Category", "col3": "No.of shares offered/reserved", "col4": "bid", "col5": "times"},
            {"col2": "Retail", "col3": "100", "col4": "900", "col5": "9"},
            {"col2": "Total", "col3": "11334050", "col4": "18447800", "col5": "1.6276"}]
    assert parse_bids({"Table": rows}) == 1.63
    # Fixed-price issues leave the offer size at 0, so the size from the issue list is used.
    fixed = {"table1": [{"col2": "Total", "col3": "0", "col4": "7260800", "col5": ""}]}
    assert parse_bids(fixed, shares=5651200) == 1.28
    assert parse_bids(fixed) is None
    assert parse_bids({}) is None


def test_a_zero_answer_is_asked_again_and_never_reported(monkeypatch):
    def answer(bid):
        return {"table1": [{"col2": "Total", "col3": "4608000", "col4": bid, "col5": ""}]}

    answers = iter([answer("0"), answer("5121600")])
    monkeypatch.setattr(bse_ipos, "bse_get", lambda path, params: next(answers))
    assert bse_ipos.issue_bids(issue()) == {"times": 1.11, "both": False}
    monkeypatch.setattr(bse_ipos, "bse_get", lambda path, params: answer("0"))
    assert bse_ipos.issue_bids(issue()) is None


def test_symbol_price_file_and_listing_dates():
    assert parse_issue_symbol({"IPONO_0": [{"Symbol": " nep "}]}) == "NEP"
    assert parse_issue_symbol({"IPONO_0": []}) is None
    day, prices = parse_bse_price_file(
        "TradDt,FinInstrmId,TckrSymb,ClsPric,PrvsClsgPric\n2026-12-28,517286,RNITAI,86.65,88.11\n2026-12-28,500002,ABB,,7572.00\n")
    assert (day, prices) == (TODAY, {"517286": {"close": 86.65, "previous": 88.11}})
    assert parse_listing_dates({"Table": [{"CompanyName": "Sobo Films Ltd", "ListedOn": "2026-12-16T00:00:00"}]}) == {
        name_key("Sobo Films Limited"): "2026-12-16"}


# ---------------------------------------------------------------- discovery
@pytest.fixture
def discovery(monkeypatch):
    nse = {"company_name": "Acme Limited", "symbol": "ACME", "issue_type": "MAINBOARD", "source_name": "NSE India",
           "source_url": "https://nse", "verified_open_date": "28-Dec-2026", "verified_close_date": "30-Dec-2026",
           "min_price": 68.0, "max_price": 72.0, "issue_size_cr": 500.0}

    async def nse_feed(self):
        return [dict(nse)]

    async def no_html(url, headers=None, timeout=None):
        raise AssertionError(f"the HTML page should not be needed: {url}")

    monkeypatch.setattr(scrapers.PortalScraper, "_fetch_nse_api_current_issues", nse_feed)
    monkeypatch.setattr(scrapers, "HTTPClient", SimpleNamespace(get=getattr(scrapers.http_client.get, "__func__", None)))
    monkeypatch.setattr(scrapers, "issue_symbol", lambda ipo_no: "FOCUS")
    return monkeypatch


@pytest.mark.asyncio
async def test_discovery_merges_shared_issues_and_adds_bse_only_ones(discovery):
    shared = issue(Scrip_Name="ACME LTD", eXCHANGE_PLATFORM="MainBoard")
    discovery.setattr(scrapers, "open_issues", lambda: [shared, issue()])
    discovery.setattr(scrapers, "issue_bids", lambda item: {"times": 1.11, "both": False})
    scraper = scrapers.PortalScraper()
    rows = {row["symbol"]: row for row in await scraper.fetch_upcoming_ipos()}
    assert set(rows) == {"ACME", "FOCUS.BSE"}  # the suffix keeps it apart from NSE's FOCUS
    assert rows["ACME"]["issue_size_cr"] == 500.0 and "source_conflicts" not in rows["ACME"] and "field_conflicts" not in rows["ACME"]
    assert scraper.last_source_status == "SUCCESS"
    scraper._nse_subscription_rows = {"FOCUS": {"overall_times": 99.0}}
    assert await scraper.fetch_subscription_status("FOCUS.BSE") == {"overall_times": 1.11}


@pytest.mark.asyncio
async def test_discovery_reports_a_conflict_between_the_exchanges(discovery):
    discovery.setattr(scrapers, "open_issues", lambda: [
        issue(Scrip_Name="Acme Limited", eXCHANGE_PLATFORM="MainBoard", End_Dt="2026-12-31T00:00:00")])
    row = (await scrapers.PortalScraper().fetch_upcoming_ipos())[0]
    assert row["source_conflicts"][0]["field"] == "verified_close_date"


@pytest.mark.asyncio
async def test_discovery_skips_a_bse_issue_without_a_symbol_and_says_so(discovery):
    discovery.setattr(scrapers, "open_issues", lambda: [issue()])
    discovery.setattr(scrapers, "issue_symbol", lambda ipo_no: None)
    scraper = scrapers.PortalScraper()
    assert [row["symbol"] for row in await scraper.fetch_upcoming_ipos()] == ["ACME"]
    assert scraper.last_source_status == "PARTIAL"


# ---------------------------------------------------------------- website
def stored(**overrides):
    values = dict(
        symbol="ACME", company_name="Acme Limited", issue_type="MAINBOARD", status="IPO_DISCOVERED",
        verified_open_date=TODAY, verified_close_date=TODAY + timedelta(days=2), announced_open_date=None,
        announced_close_date=None, min_price=68.0, max_price=72.0, issue_size_cr=500.0, gmp_snapshots=[], subscription_snapshots=[])
    return SimpleNamespace(**{**values, **overrides})


def ipo_record(entity, bse, live=None, prices=None):
    return build_ipo(entity, now=NOW, live_subscription=live or {}, prices=prices or {}, companies={}, bse=bse)


def test_shared_issue_shows_total_bids_but_the_call_still_uses_nse():
    key = name_key("Acme Limited")
    bse = BseData(issues={key: issue(Scrip_Name="Acme Limited", eXCHANGE_PLATFORM="MainBoard")}, bids={key: {"times": 12.0, "both": True}})
    entity = stored(gmp_snapshots=[SimpleNamespace(captured_at=NOW, gmp_value=20.0)])
    result = ipo_record(entity, bse, live={"ACME": {"overall_times": 8.0}})
    assert (result["exchange"], result["subscription"], result["subscription_both"]) == ("NSE and BSE", 8.0, 12.0)
    assert result["call"] == "NEUTRAL"


def test_bse_only_ipo_never_takes_an_nse_company_s_price():
    key = name_key("Focus Business Solution Limited")
    past = dict(verified_open_date=date(2026, 12, 7), verified_close_date=date(2026, 12, 9))
    entity = stored(symbol="FOCUS.BSE", company_name="Focus Business Solution Limited", issue_type="SME", **past)
    nse_prices = {"FOCUS": {"close": 999.0, "previous": 999.0}}
    waiting = ipo_record(entity, BseData(), prices=nse_prices)
    assert (waiting["phase"], waiting["price_now"], waiting["exchange"]) == ("closed", None, "BSE")
    bse = BseData(companies={key: {"code": "543312", "symbol": "FOCUS"}}, prices={"543312": {"close": 90.0, "previous": 88.0}},
                  listed={key: "2026-12-14"})
    listed = ipo_record(entity, bse, prices=nse_prices)
    assert (listed["phase"], listed["price_now"], listed["vs_issue_pct"], listed["listed_on"]) == ("listed", 90.0, 25.0, "2026-12-14")
    assert "bseindia.com" in listed["url"] and "543312" in listed["url"]


def test_issues_missed_before_bse_was_tracked_are_added_without_a_call():
    past = dict(Start_Dt="07 Dec 2026", End_Dt="09 Dec 2026")
    issues = [issue(**past), issue(Scrip_Name="Old Main Limited", eXCHANGE_PLATFORM="MainBoard", **past),
              issue(Scrip_Name="Acme Ltd", eXCHANGE_PLATFORM="MainBoard")]
    bse = BseData(issues={name_key(item["company_name"]): item for item in issues})
    added = untracked_issues([stored()], bse, today=TODAY)
    assert [item.symbol for item in added] == ["ISSUE8162.BSE"]
    result = ipo_record(added[0], bse)
    assert result["call"] == "UNABLE_TO_ASSESS" and "not tracking BSE-only IPOs" in result["reason"]


def test_a_new_nse_ipo_shows_before_the_twice_daily_check_stores_it():
    row = {"company_name": "New Sme Limited", "symbol": "NEWSME", "issue_type": "SME", "verified_open_date": "28-Dec-2026",
           "verified_close_date": "30-Dec-2026", "min_price": 77.0, "max_price": 81.0, "issue_size_cr": 15.1}
    rows = [row, {**row, "company_name": "Acme Ltd", "symbol": "ACME"}, {**row, "company_name": "Old Limited", "verified_close_date": "24-Dec-2026"},
            {**row, "company_name": "No Dates Limited", "verified_open_date": None}]
    both = BseData(issues={name_key("New Sme Limited"): issue(Scrip_Name="New Sme Ltd", eXCHANGE_PLATFORM="MainBoard")})
    added = untracked_issues([stored()], both, today=TODAY, nse_issues=rows)
    assert [item.symbol for item in added] == ["NEWSME"]  # once, although BSE lists it too
    result = ipo_record(added[0], BseData(), live={"NEWSME": {"overall_times": 3.0}})
    assert (result["phase"], result["exchange"], result["subscription"], result["call"]) == ("open", "NSE", 3.0, "UNABLE_TO_ASSESS")


def test_site_lists_an_open_bse_ipo_with_its_bids():
    key = name_key("Neptune Holidays Limited")
    site = build_site(ipos=[], watchlist=[], client=None, previous={}, companies={}, live_subscription={}, price_date=TODAY,
                      prices={}, bse=BseData(issues={key: issue()}, bids={key: {"times": 1.11, "both": False}}), now=NOW)
    entry = site["ipos"][0]
    assert (entry["phase"], entry["exchange"], entry["subscription"], entry["subscription_on"]) == ("open", "BSE", 1.11, "BSE")
    assert "Bids on BSE so far cover 1.11x" in entry["reason"]


def test_watchlist_price_uses_the_bse_code_and_checks_the_name_before_using_nse():
    entry = {"symbol": "FOCUS", "exchange": "BSE", "bse_scrip_code": "543312", "company_name": "Focus Business Solution Limited"}
    nse = {"prices": {"FOCUS": {"close": 999.0, "previous": 1.0}}}
    other = {"FOCUS": {"name": "Focus Lighting and Fixtures Limited"}}
    same = {"FOCUS": {"name": "Focus Business Solution Ltd"}}
    assert watchlist_price(entry, **nse, companies=other, bse=BseData()) is None
    assert watchlist_price(entry, **nse, companies=same, bse=BseData())["close"] == 999.0
    assert watchlist_price(entry, **nse, companies=other, bse=BseData(prices={"543312": {"close": 90.0, "previous": 88.0}}))["close"] == 90.0


# ---------------------------------------------------------------- search and watchlist requests
def test_search_list_marks_companies_that_are_only_on_bse():
    companies = {"ACME": {"name": "Acme Limited", "isin": "INE1"}}
    by_isin = {"INE1": {"symbol": "ACME", "name": "Acme Ltd", "code": "500001"}, "INE2": {"symbol": "RNITAI", "name": "RNIT AI", "code": "517286"},
               "INF1": {"symbol": "08ABB", "name": "Nippon India Mutual Fund", "code": "543151"}}
    full = [["ACME", "Acme Limited"], ["RNITAI", "RNIT AI", "517286"]]
    assert symbol_list(companies, by_isin, []) == full
    assert symbol_list(companies, {}, full) == full  # a failed BSE read keeps the last list


BSE_CODES = {
    "517286": {"code": "517286", "symbol": "RNITAI", "name": "RNIT AI Solutions Limited", "nse_symbol": None},
    "543312": {"code": "543312", "symbol": "FOCUS", "name": "Focus Business Solution Limited", "nse_symbol": None},
    "500209": {"code": "500209", "symbol": "INFY", "name": "Infosys Limited", "nse_symbol": "INFY"},
}


def ask(title, entries=()):
    return apply_requests(
        list(entries), [{"number": 1, "title": title, "author": {"login": "owner"}}], owner="owner",
        companies={"INFY": {"name": "Infosys Limited"}, "FOCUS": {"name": "Focus Lighting and Fixtures Limited"}},
        bse_company=BSE_CODES.get)


def test_bse_only_companies_are_added_and_removed_by_code():
    entries, replies = ask("watchlist: +517286 +999999 +517286")
    assert [(entry["symbol"], entry["exchange"], entry["bse_scrip_code"]) for entry in entries] == [("RNITAI", "BSE", "517286")]
    assert "watched on BSE" in replies[0]["comment"] and "999999 was not added" in replies[0]["comment"]
    assert "RNITAI is already on the watchlist." in replies[0]["comment"]
    assert ask("watchlist: -517286", entries)[0] == []


def test_a_code_for_a_company_on_both_exchanges_uses_nse():
    entries, _ = ask("watchlist: +500209")
    assert entries[0]["symbol"] == "INFY" and "exchange" not in entries[0]


def test_two_companies_sharing_a_symbol_cannot_both_be_listed():
    entries, _ = ask("watchlist: +FOCUS")
    after, replies = ask("watchlist: +543312", entries)
    assert after == entries
    assert "another company with the symbol FOCUS" in replies[0]["comment"]


# ---------------------------------------------------------------- filings (wording taken from real BSE filings, 29-31 December 2026)
def filing(title, detail):
    rows = [{"an_dt": "28-Dec-2026 17:09:25", "desc": title, "attchmntText": detail, "attchmntFile": "https://x/f.pdf"}]
    return recent_filings(rows, today=TODAY)[0]


def test_a_blank_bse_category_takes_its_title_from_the_subject():
    row = {"SUBCATNAME": None, "CATEGORYNAME": "Others",
           "NEWSSUB": "Announcement under Regulation 30 (LODR) - Awarding of order(s) or contract(s)"}
    assert bse_filing_title(row) == "Awarding of order(s) or contract(s)"
    assert bse_filing_title({**row, "SUBCATNAME": "Press Release / Media Release"}) == "Press Release / Media Release"
    assert bse_filing_title({**row, "NEWSSUB": ""}) == "Others"


ORDER_HEADING = "Award of Order / Receipt of Order"


@pytest.mark.parametrize("title, detail", [
    ("Awarding of order(s) or contract(s)", "Receipt of Paid Pilot Work Order from the Department of Skill Development, Government of Andhra Pradesh"),
    (ORDER_HEADING, "Company has received order worth Rs. 11.7 Crore from Maharastra State Electricity Distribution Company Limited"),
    (ORDER_HEADING, "Received an order worth Rs 90 crore (excluding GST and taxes) from NHAI"),
    ("Press Release / Media Release", "Press release of the company on securing an order from state forensic science laboratory"),
])
def test_order_wins_are_tagged(title, detail):
    assert filing(title, detail)["flag"] == {"tone": "good", "label": "Order win"}


@pytest.mark.parametrize("detail", [
    "Intimation of Order Received from GST Authority",
    "Receipt of Final GST Adjudication Order dated 29.12.2026 from Directorate of Revenue Intelligence",
    "Intimation regarding receipt of the orders from the Goods and Services Tax Department",
    "Receipt of order under section 143(3)", "Received letter for termination of contract", "Intimation", "As per attached intimation letter.",
])
def test_official_orders_and_unclear_filings_are_not_called_order_wins(detail):
    assert (filing(ORDER_HEADING, detail)["flag"] or {}).get("label") != "Order win"


def test_the_routine_default_form_is_not_called_a_default():
    form = "Quarterly Disclosures by listed entities of defaults on payment of interest/ repayment of principal amount on loans"
    assert filing(form, form)["flag"] is None
    assert filing("General", "The company has defaulted on its loan repayment")["flag"]["label"] == "Debt default"


def test_filing_text_starts_with_the_news_not_the_regulation():
    result = filing(ORDER_HEADING, "Pursuant to Regulation 30 of SEBI (LODR) Regulation, 2015, this is to inform you that the company has received an order valued at INR 9.75 Crores")
    assert result["detail"] == "The company has received an order valued at INR 9.75 Crores"
    law = "Disclosure under Regulation 30 of SEBI (Listing Obligations and Disclosure Requirements), Regulations 2015"
    assert filing("Change in Management", f"{law}- Change in Senior Management")["detail"] == "Change in Senior Management"
    assert filing("Change in Management", f"{law}.")["detail"] == ""
