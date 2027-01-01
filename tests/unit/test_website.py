"""Website data build and watchlist requests. No network access."""

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.state.store import StateStore
from src.website import build as site_build
from src.website.build import build_ipo, build_site, pick_filings, read_quarter, recent_filings, track_record
from src.website.sources import (
    drop_repeats,
    mentions_company,
    parse_bse_summary,
    parse_company_list,
    parse_news,
    parse_price_file,
)
from src.website.watchlist import apply_requests, parse_title

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 28)


def snapshot(hours_old=1, **values):
    return SimpleNamespace(captured_at=(NOW - timedelta(hours=hours_old)).replace(tzinfo=None), **values)


def ipo(**overrides):
    values = dict(
        symbol="ACME", company_name="Acme Limited", issue_type="MAINBOARD", status="IPO_DISCOVERED",
        verified_open_date=TODAY, verified_close_date=TODAY + timedelta(days=2),
        announced_open_date=None, announced_close_date=None,
        min_price=95.0, max_price=100.0, issue_size_cr=500.0, gmp_snapshots=[], subscription_snapshots=[],
    )
    return SimpleNamespace(**{**values, **overrides})


def record(entity, live=None, prices=None, companies=None):
    return build_ipo(entity, now=NOW, live_subscription=live or {}, prices=prices or {}, companies=companies or {})


# ---------------------------------------------------------------- IPO calls
def test_open_ipo_uses_live_bids_and_explains_an_apply_call():
    result = record(ipo(gmp_snapshots=[snapshot(gmp_value=20.0)]), live={"ACME": {"overall_times": 14.0}})
    assert (result["phase"], result["call"]) == ("open", "APPLY")
    assert "20.0% listing gain" in result["reason"] and "14.0x" in result["reason"]


def test_open_ipo_ignores_a_stale_grey_market_price():
    result = record(ipo(gmp_snapshots=[snapshot(hours_old=49, gmp_value=20.0)]), live={"ACME": {"overall_times": 14.0}})
    assert result["call"] == "UNABLE_TO_ASSESS"
    assert result["gmp"] is None


def test_neutral_reason_names_what_fell_short():
    result = record(ipo(gmp_snapshots=[snapshot(gmp_value=5.0)]), live={"ACME": {"overall_times": 2.0}})
    assert result["call"] == "NEUTRAL"
    assert result["reason"] == "Expected gain is 5.0% (needs 10%) and bids cover 2.0x of the shares (needs 10x)."


def test_negative_grey_market_price_is_avoid():
    assert record(ipo(gmp_snapshots=[snapshot(gmp_value=-4.0)]))["call"] == "AVOID"


def test_listed_ipo_keeps_its_closing_call_and_shows_the_price_since():
    entity = ipo(
        verified_open_date=TODAY - timedelta(days=12), verified_close_date=TODAY - timedelta(days=10),
        gmp_snapshots=[snapshot(hours_old=250, gmp_value=30.0)],
        subscription_snapshots=[snapshot(hours_old=300, overall_times=3.0), snapshot(hours_old=250, overall_times=40.0)],
    )
    result = record(entity, prices={"ACME": {"close": 125.0, "previous": 120.0}}, companies={"ACME": {"listed": "2026-12-22"}})
    assert (result["phase"], result["call"], result["vs_issue_pct"]) == ("listed", "APPLY", 25.0)
    assert result["listed_on"] == "2026-12-22"


@pytest.mark.parametrize("entity", [
    ipo(symbol="AELNCD4"),
    ipo(verified_open_date=TODAY - timedelta(days=90), verified_close_date=TODAY - timedelta(days=88)),
    ipo(verified_open_date=None, verified_close_date=None),
])
def test_bond_issues_old_issues_and_undated_issues_are_left_out(entity):
    assert record(entity) is None


def test_track_record_counts_only_listed_ipos():
    rows = [{"call": "APPLY", "vs_issue_pct": 10.0}, {"call": "APPLY", "vs_issue_pct": -4.0}, {"call": "APPLY", "vs_issue_pct": None}]
    assert track_record(rows) == {"APPLY": {"count": 2, "above_issue": 1, "average_pct": 3.0}}


# ---------------------------------------------------------------- quarterly results
@pytest.mark.parametrize("current, year_ago, view", [
    ((120, 24), (100, 20), "STRONG"),
    ((105, 24), (100, 20), "MIXED"),
    ((120, 17), (100, 20), "WEAK"),
    ((120, -2), (100, 20), "WEAK"),
    ((120, 5), (100, -3), "STRONG"),
    ((120, 5), None, "NO_VIEW"),
])
def test_quarter_view(current, year_ago, view):
    def figures(pair):
        return pair and {"revenue_cr": pair[0], "profit_cr": pair[1]}
    result = read_quarter(figures(current), figures(year_ago))
    assert result["view"] == view
    assert result["reason"].endswith(".")


def test_loss_is_never_given_a_percentage():
    result = read_quarter({"revenue_cr": 127.5, "profit_cr": -15}, {"revenue_cr": 100, "profit_cr": 9})
    assert result["profit_yoy_pct"] is None
    assert result["reason"] == "Made a loss, after a profit in the same quarter last year. Revenue was up 27.5%."


def filing(quarter, basis, kind="Original", url="https://x/a.xml", filed="31-Oct-2026 16:56:16"):
    return {"qe_Date": quarter, "consolidated": basis, "type": "Integrated Filing- Financials", "type_Sub": kind,
            "xbrl": url, "ixbrl": url, "broadcast_Date": filed}


def test_revised_consolidated_filing_wins_and_keeps_the_original_filing_time():
    rows = [
        filing("30-SEP-2026", "Consolidated", "Revision", "https://x/revised.xml", None),
        filing("30-SEP-2026", "Consolidated", url="https://x/first.xml"),
        filing("30-SEP-2026", "Standalone", url="https://x/alone.xml"),
        filing("30-SEP-2025", "Standalone", url="https://x/old-alone.xml"),
    ]
    picked = pick_filings(rows)
    assert list(picked) == [date(2026, 9, 30)]  # a standalone year-ago quarter is not comparable
    assert picked[date(2026, 9, 30)]["url"] == "https://x/revised.xml"
    assert picked[date(2026, 9, 30)]["filed"].day == 31


# ---------------------------------------------------------------- filings, news, prices
def test_dividend_flag_needs_an_actual_dividend():
    assert site_build.classify_flag("Acme announces record date for 3rd interim dividend")["label"] == "Dividend or bonus"
    assert site_build.classify_flag("What a dividend investor should know about Acme") is None


def test_news_flag_applies_only_when_the_company_is_the_subject():
    def flag(title):
        return site_build.classify_flag(title, lambda before: mentions_company(before, "Reliance Industries Limited", "RELIANCE"))
    assert flag("LCC Projects bags Rs 46 crore order from Reliance Industries") is None
    assert flag("Reliance Industries bags Rs 46 crore order")["label"] == "Order win"


def test_routine_filings_are_dropped_and_important_ones_flagged():
    def row(title, detail):
        return {"an_dt": "24-Dec-2026 11:36:33", "desc": title, "attchmntText": detail, "attchmntFile": "https://x/f.pdf"}
    result = recent_filings([
        row("Trading Window", "closure of trading window"),
        row("General Updates", "Acme Limited has informed the Exchange regarding receipt of order worth Rs 90 crore"),
    ], today=TODAY)
    assert [item["title"] for item in result] == ["General Updates"]
    assert result[0]["detail"].startswith("receipt of order")
    assert result[0]["flag"] == {"tone": "good", "label": "Order win"}


@pytest.mark.parametrize("title, name, symbol, expected", [
    ("Reliance to acquire 52% stake in Hathway", "Reliance Industries Limited", "RELIANCE", True),
    ("Tata Group is building a cyber defence platform", "Tata Consultancy Services Limited", "TCS", False),
    ("TCS wins Agfa deal", "Tata Consultancy Services Limited", "TCS", True),
    ("Hindustan Zinc hits record", "Hindustan Unilever Limited", "HINDUNILVR", False),
    ("Gary Trent Jr. signs with Trail Blazers", "Trent Limited", "TRENT", False),
    ("Trent shares jump as Zudio adds stores", "Trent Limited", "TRENT", True),
    ("EaseMyTrip announces winter sale", "Easy Trip Planners Limited", "EASEMYTRIP", True),
    ("MCX gold rate today falls 1%", "Multi Commodity Exchange of India Limited", "MCX", False),
    ("MCX stock rallies after JM Financial starts coverage", "Multi Commodity Exchange of India Limited", "MCX", True),
    ("How to clean a cast-iron pan", "Clean Science and Technology Limited", "CLEAN", False),
])
def test_headlines_must_name_the_company(title, name, symbol, expected):
    assert mentions_company(title, name, symbol) is expected


def test_news_keeps_known_press_and_drops_duplicates_and_listicles():
    def item(title, site="https://www.livemint.com"):
        return (f"<item><title>{title} - Mint</title><link>https://n/x</link>"
                f"<pubDate>Mon, 28 Dec 2026 05:00:00 GMT</pubDate><source url='{site}'>Mint</source></item>")
    feed = "".join([item("Acme wins order"), item("Acme wins order"), item("Top stocks to watch today: Acme"),
                    item("Acme among stocks with highest dividend yield"),
                    item("Acme tips", "https://random.example")])
    items = parse_news(f"<rss><channel>{feed}</channel></rss>".encode(), today=TODAY, max_age_days=14)
    assert [entry["title"] for entry in items] == ["Acme wins order"]


def test_one_story_from_several_outlets_is_shown_once():
    titles = ["Tata Power's Mundra plant to run at full capacity till May 2027",
              "Govt extends full-capacity mandate for Tata Power's Mundra plant till May",
              "Tata Power wins solar order in Rajasthan"]
    assert [item["title"] for item in drop_repeats([{"title": title} for title in titles])] == [titles[0], titles[2]]


def test_price_file_prefers_the_equity_series():
    text = ("SYMBOL, SERIES, DATE1, PREV_CLOSE, CLOSE_PRICE\nACME, GB, 28-Dec-2026, 1, 1\n"
            "ACME, BE, 28-Dec-2026, 90, 95\nACME, EQ, 28-Dec-2026, 100, 110\n")
    assert parse_price_file(text) == (TODAY, {"ACME": {"close": 110.0, "previous": 100.0}})


def test_company_list_reads_both_exchange_layouts():
    assert parse_company_list("SYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, ISIN NUMBER\nTCS,Tata Consultancy,EQ,25-AUG-2004,INE1\n") == {
        "TCS": {"name": "Tata Consultancy", "listed": "2004-08-25", "isin": "INE1"}}
    assert parse_company_list("SYMBOL,NAME_OF_COMPANY,SERIES,DATE_OF_LISTING,ISIN_NUMBER\nADD,Alps,ST,22-Dec-26,INE2\nX-RE,X,ST,22-Dec-26,INE3\n") == {
        "ADD": {"name": "Alps", "listed": "2026-12-22", "isin": "INE2"}}


# ---------------------------------------------------------------- whole file
def test_a_failed_source_keeps_the_previous_copy(monkeypatch):
    class Broken:
        def __getattr__(self, name):
            def fail(*args, **kwargs):
                raise TimeoutError
            return fail

    def no_news(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(site_build, "fetch_news", no_news)
    old = {"symbol": "TCS", "results": {"view": "MIXED"}, "filings": [{"title": "Old"}], "next_event": None, "news": []}
    site = build_site(
        ipos=[ipo()], watchlist=[{"symbol": "TCS", "exchange": "NSE", "company_name": "TCS Limited"}], client=Broken(),
        previous={"watchlist": [old]}, companies={}, live_subscription={}, price_date=None, prices={}, now=NOW,
    )
    assert site["watchlist"][0]["results"] == {"view": "MIXED"}
    assert site["watchlist"][0]["filings"] == [{"title": "Old"}]
    assert len(site["problems"]) == 4
    json.dumps(site)


# ---------------------------------------------------------------- watchlist requests
COMPANIES = {"INFY": {"name": "Infosys Limited"}, "M&M": {"name": "Mahindra & Mahindra Limited"}}


def request(number, title, login="Owner"):
    return {"number": number, "title": title, "author": {"login": login}}


def test_title_parsing():
    assert parse_title("Watchlist: +infy -BAJAJ-AUTO, +M&M $(rm) INFY") == [("+", "INFY"), ("-", "BAJAJ-AUTO"), ("+", "M&M")]
    assert parse_title("Bug: +INFY") == []


def test_requests_add_remove_and_reject(tmp_path):
    entries, replies = apply_requests(
        [{"symbol": "TCS", "company_name": "TCS Limited"}],
        [request(2, "watchlist: +INFY +NOPE"), request(1, "watchlist: -TCS")],
        owner="owner", companies=COMPANIES, lookup=lambda symbol: {"names": ["INFOSYS LTD."]},
    )
    assert [entry["symbol"] for entry in entries] == ["INFY"]
    assert "Infosys Ltd" in entries[0]["company_name_aliases"]
    assert [reply["number"] for reply in replies] == [1, 2]
    assert "NOPE was not added" in replies[1]["comment"]
    # The Telegram results monitor must be able to read what was written.
    (tmp_path / "watchlist.json").write_text(json.dumps({"schema_version": 1, "companies": entries}), encoding="utf-8")
    assert StateStore(str(tmp_path)).load_watchlist()[0]["symbol"] == "INFY"


def test_a_company_that_files_only_with_bse_is_watched_there(tmp_path):
    entries, replies = apply_requests(
        [], [request(1, "watchlist: +INFY")], owner="owner", companies=COMPANIES,
        lookup=lambda symbol: {"names": [], "bse_code": "500209"},
    )
    assert "files its results with BSE" in replies[0]["comment"]
    (tmp_path / "watchlist.json").write_text(json.dumps({"schema_version": 1, "companies": entries}), encoding="utf-8")
    loaded = StateStore(str(tmp_path)).load_watchlist()[0]
    assert (loaded["exchange"], loaded["bse_scrip_code"]) == ("BSE", "500209")


def test_bse_summary_reads_the_newest_quarter():
    payload = {"col2": "Sep-26", "col3": "Jun-26", "resultinCr": [
        {"title": "Revenue", "v1": "1,765.61", "v2": "666.59"}, {"title": "Net Profit", "v1": "-4.35", "v2": "327.32"}]}
    summary = parse_bse_summary(payload)
    assert summary["quarter_ended"] == date(2026, 9, 30)
    assert summary["current"] == {"revenue_cr": 1765.61, "profit_cr": -4.35}
    assert parse_bse_summary({"col2": "-", "resultinCr": []}) is None


def test_serious_filings_are_flagged():
    assert site_build.classify_flag("Cybersecurity Update Unauthorized Access to Internal IT Assets")["label"] == "Cyber incident"
    assert site_build.classify_flag("Rescue Operations Continue at Chinakuri mine")["label"] == "Accident"
    filing = "Pendency of Litigation(s)/dispute(s) or the outcome impacting the Company"
    assert site_build.classify_flag(filing)["label"] == "Legal or tax case"


def test_requests_from_anyone_else_are_ignored():
    entries, replies = apply_requests([], [request(1, "watchlist: +INFY", login="stranger")], owner="owner", companies=COMPANIES)
    assert (entries, replies) == ([], [])


def test_website_workflow_is_owner_only_and_sends_nothing():
    text = Path(".github/workflows/website.yml").read_text(encoding="utf-8")
    assert "github.event.issue.user.login == github.repository_owner" in text
    assert "github.event.issue.title }}" not in text  # an issue title must never be pasted into a script
    assert 'ENABLE_TELEGRAM: "false"' in text and "TELEGRAM_BOT_TOKEN" not in text


def test_refresh_timer_waits_stays_in_hours_and_cannot_run_away():
    workflows = Path(__file__).resolve().parents[2] / ".github" / "workflows"
    timer, website = ((workflows / name).read_text(encoding="utf-8") for name in ("refresh_timer.yml", "website.yml"))
    assert "name: refresh-timer" in timer and "cancel-in-progress: false" in timer
    # The check that the wait really happened comes before the step that starts the next run.
    assert timer.index('"$waited" -lt 20') < timer.index("gh workflow run refresh_timer.yml")
    assert '"$now" -ge 800' in timer and '"$now" -le 2300' in timer
    assert "secrets." not in timer and "ipo_scheduler" not in timer
    assert "gh workflow run refresh_timer.yml" in website  # a stopped timer is started again
