"""IPO ratings: the points, the suggestion, and how prospectuses are read over several builds. No network access."""

from datetime import date

import pytest

from src.website import ipo_facts
from src.website.ipo_facts import add_ratings, find_source, rating_record, read_facts, update_facts
from src.website.prospectus import PARSER_VERSION
from src.website.rating import WEIGHTS, rate_ipo, suggest

TODAY = "2027-01-01"


def record(symbol="ACME", **changes):
    return {
        "symbol": symbol, "name": f"{symbol} Limited", "kind": "Main board", "exchange": "NSE and BSE", "phase": "closed", "closes": "2026-12-30",
        "price_high": 100.0, "size_cr": 200.0, "gmp": None, "expected_gain_pct": None, "subscription": None, "vs_issue_pct": None, **changes,
    }


def period(year, revenue, profit, month=3, **changes):
    return {
        "year": year, "month": month, "revenue_cr": revenue, "profit_cr": profit, "ebitda_cr": None,
        "profit_margin_pct": round(profit / revenue * 100, 1), "roe_pct": 22.0, "roce_pct": 20.0, "debt_equity": 0.3, **changes,
    }


def facts(**changes):
    return {
        "parser": PARSER_VERSION, "pages": 400,
        "financials": {"page": 90, "unit": "million", "periods": [period(2024, 200, 20), period(2025, 260, 28), period(2026, 340, 40)]},
        "eps": None, "ronw": None, "cash": {"page": 80, "years": {"2024": 18.0, "2025": 25.0, "2026": 36.0}},
        "peers": {"page": 95, "low": 20.0, "high": 40.0, "average": 30.0},
        "shares": {"page": 60, "shares_before": 60_000_000, "shares_after": 80_000_000, "sale_shares": 0},
        "uses": {"page": 70, "uses": [{"kind": "build", "amount_cr": 150.0}, {"kind": "general", "amount_cr": None}]},
        "cases": {"page": 40, "criminal": 0, "tax": 1, "regulatory": 0, "civil": 0, "amount_cr": 0.2, "people_criminal": 0},
        "sector": {"page": 150, "growth_pct": 12.0, "low": 10.0, "high": 14.0, "forecasts": 3}, "business": None, **changes,
    }


OFFER = {"fresh_cr": 200.0, "sale_cr": 0.0}


def scores(rating):
    return {factor["key"]: factor["score"] for factor in rating["factors"]}


# ---------------------------------------------------------------- points
def test_a_sound_company_scores_well_and_every_factor_has_a_reason():
    rating = rate_ipo(record(subscription=25.0), facts(), OFFER)
    assert rating["score"] >= 7
    assert [factor["key"] for factor in rating["factors"]] == list(WEIGHTS) and sum(WEIGHTS.values()) == 100
    assert all(factor["reason"] for factor in rating["factors"])
    assert all(0 <= score <= 10 for score in scores(rating).values() if score is not None)


def test_a_loss_maker_scores_lower_on_finance_than_a_growing_company():
    weak = facts(financials={"page": 9, "unit": "crore", "periods": [
        period(2024, 200, -5, roe_pct=-4.0, debt_equity=2.5), period(2025, 190, -9, roe_pct=-8.0, debt_equity=2.8), period(2026, 180, -15, roe_pct=-15.0, debt_equity=3.4),
    ]}, cash=None)
    assert scores(rate_ipo(record(), weak, OFFER))["finance"] <= 2
    assert scores(rate_ipo(record(), facts(), OFFER))["finance"] >= 7


def test_profit_that_never_became_cash_costs_points():
    burnt = facts(cash={"page": 80, "years": {"2024": -30.0, "2025": -40.0, "2026": -20.0}})
    good, bad = rate_ipo(record(), facts(), OFFER), rate_ipo(record(), burnt, OFFER)
    assert scores(bad)["finance"] < scores(good)["finance"]
    assert "cash" in bad["factors"][0]["reason"]


def test_money_that_goes_only_to_sellers_scores_low():
    sold = rate_ipo(record(), facts(), {"fresh_cr": 0.0, "sale_cr": 200.0})
    assert scores(sold)["issue"] <= 4
    assert "none to the company" in next(factor for factor in sold["factors"] if factor["key"] == "issue")["reason"]


def test_missing_data_gets_no_score_instead_of_a_guess():
    rating = rate_ipo(record(), facts(sector=None, cases=None), OFFER)
    assert scores(rating)["sector"] is None and scores(rating)["risks"] is None
    assert rating["weight"] < 100 and rating["score"] is not None


def test_no_rating_without_financials():
    rating = rate_ipo(record(subscription=30.0, gmp=40.0, expected_gain_pct=40.0), facts(financials=None), OFFER)
    assert (rating["score"], rating["view"]) == (None, "NO_RATING")
    assert rate_ipo(record(), None, None)["view"] == "NO_RATING"


# ---------------------------------------------------------------- suggestion
@pytest.mark.parametrize("score, finance, changes, view", [
    (8.0, 8, {"expected_gain_pct": 25.0, "subscription": 30.0}, "APPLY"),
    (8.0, 8, {"expected_gain_pct": 25.0, "subscription": 2.0}, "NEUTRAL"),
    (8.0, 8, {"expected_gain_pct": None, "subscription": 30.0}, "NEUTRAL"),
    (8.0, 8, {"phase": "open"}, "WAIT"),
    (8.0, 8, {"phase": "open", "expected_gain_pct": -4.0}, "AVOID"),
    (5.5, 8, {"expected_gain_pct": 25.0, "subscription": 30.0}, "NEUTRAL"),
    (7.0, 3, {"expected_gain_pct": 25.0, "subscription": 30.0}, "NEUTRAL"),
    (4.0, 3, {"expected_gain_pct": 50.0, "subscription": 90.0}, "AVOID"),
])
def test_apply_needs_a_sound_company_and_a_sign_of_a_gain(score, finance, changes, view):
    assert suggest(score, finance, record(**changes))[0] == view


# ---------------------------------------------------------------- reading over several builds
def source(record, client, ipo_no):
    return {"url": f"https://nsearchives.nseindia.com/{record['symbol']}.zip", "size_text": "Fresh Issue of Rs. 2,000 million"}


def update(records, stored, **options):
    reads = []

    def read(urls):
        reads.extend(urls)
        return [facts() for _ in urls]

    options = {"read": read, "source": source, **options}
    problems = []
    result = update_facts(records, stored, client=None, ipo_numbers={}, today=TODAY, problems=problems, **options)
    return result, [url.rsplit("/", 1)[1].split(".")[0] for url in reads], problems


def test_each_prospectus_is_read_once_and_open_issues_come_first():
    records = [record("OLD", phase="listed", closes="2026-11-02"), record("NEW", phase="listed", closes="2026-12-20"), record("NOW", phase="open", closes="2027-01-04")]
    stored, reads, problems = update(records, {})
    assert reads == ["NOW", "NEW", "OLD"] and not problems
    _, again, _ = update(records, stored)
    assert again == []


def test_the_build_stops_when_its_time_is_used_up_and_says_so():
    clock = iter([0, 0, 500, 500])
    records = [record(f"S{number}") for number in range(7)]
    stored, reads, problems = update(records, {}, clock=lambda: next(clock), seconds=240)
    assert len(reads) == 3
    assert problems == ["4 IPO prospectuses are still to be read"]
    _, later, problems = update(records, stored)
    assert len(later) == 4 and not problems


def test_a_file_that_cannot_be_read_is_tried_again_the_next_day_only():
    stored, _, _ = update([record()], {}, read=lambda urls: [None for _ in urls])
    assert "facts" not in stored["ACME"]
    assert update([record()], stored)[1] == []
    stored["ACME"]["checked_on"] = "2026-12-31"
    assert update([record()], stored)[1] == ["ACME"]


def test_an_open_issue_is_tried_again_in_the_next_build():
    def silent(*_):
        raise TimeoutError
    stored, _, _ = update([record(phase="open")], {}, source=silent)
    assert update([record(phase="open")], stored)[1] == ["ACME"]


def test_facts_survive_a_build_in_which_the_ipo_is_missing():
    kept = {"ACME": {"facts": facts(), "checked_on": "2026-12-01"}, "GONE": {"facts": facts(), "checked_on": "2026-08-01"}}
    assert list(update([], kept)[0]) == ["ACME"]


def test_a_newer_reader_reads_again():
    stored = {"ACME": {"url": source(record(), None, None)["url"], "checked_on": "2026-12-20", "facts": {**facts(), "parser": PARSER_VERSION - 1}}}
    assert update([record()], stored)[1] == ["ACME"]


def test_trusts_are_not_read():
    records = [record(kind="InvIT")]
    assert update(records, {})[1] == []
    add_ratings(records, {})
    assert "investment trust" in records[0]["rating"]["reason"]


def test_only_exchange_addresses_are_downloaded():
    for url in ("https://example.com/a.pdf", "http://nsearchives.nseindia.com/a.pdf", "https://nseindia.com.example.com/a.pdf"):
        with pytest.raises(ValueError):
            read_facts(url)


# ---------------------------------------------------------------- sources
def test_nse_details_give_the_link_and_the_size():
    class Client:
        def api(self, path):
            assert path == "ipo-detail?symbol=M%26M&series=SME"
            return {"issueInfo": {"dataList": [
                {"title": "Issue Size", "value": "Fresh Issue of  10,00,000 Equity Shares"},
                {"title": "Red Herring Prospectus", "value": '<a href="https://nsearchives.nseindia.com/RHP.zip">Click here</a>'},
            ]}}
    assert find_source(record("M&M", kind="SME", exchange="NSE"), Client(), None) == {
        "url": "https://nsearchives.nseindia.com/RHP.zip", "size_text": "Fresh Issue of 10,00,000 Equity Shares",
    }


def test_bse_details(monkeypatch):
    monkeypatch.setattr(ipo_facts, "bse_get", lambda path, params: {"IPONO_0": [{"Prospectus_GID": " https://www.bseindia.com/a.zip ", "Issue_Size_No_of_shares": "25,00,000"}]})
    found = find_source(record("ACME.BSE", exchange="BSE"), None, 7)
    assert found == {"url": "https://www.bseindia.com/a.zip", "shares": 2_500_000}
    assert find_source(record("ACME.BSE", exchange="BSE"), None, None) == {}


# ---------------------------------------------------------------- what the page gets
def test_ratings_bring_the_charts_and_the_true_issue_size():
    records = [record(size_cr=140.0)]
    with_part = facts()
    with_part["financials"]["periods"].append(period(2026, 90, 11, month=6))
    add_ratings(records, {"ACME": {"facts": with_part, "url": "https://nsearchives.nseindia.com/a.zip", "size_text": "Fresh Issue aggregating up to Rs. 2,000 million"}})
    assert records[0]["size_cr"] == 200.0  # the exchange's list leaves out the anchor investors' part
    assert [(year["year"], year["months"], year["cash_cr"]) for year in records[0]["years"]] == [(2024, 12, 18.0), (2025, 12, 25.0), (2026, 12, 36.0), (2026, 3, None)]
    bars = {factor["key"]: factor["bars"] for factor in records[0]["rating"]["factors"]}
    assert bars["issue"]["rows"][0] == ["To the company", 200.0, True]
    assert bars["price"]["rows"][1][1] == 30.0


def test_results_after_listing_are_grouped_by_rating():
    rows = [
        {"vs_issue_pct": move, "rating": {"score": score}}
        for move, score in ((10.0, 8.0), (-4.0, 7.0), (5.0, 6.9), (-20.0, 3.0), (None, 9.0), (50.0, None))
    ]
    assert rating_record(rows) == [
        {"band": "7 or more", "count": 2, "above_issue": 1, "average_pct": 3.0},
        {"band": "5 to 6.9", "count": 1, "above_issue": 1, "average_pct": 5.0},
        {"band": "under 5", "count": 1, "above_issue": 0, "average_pct": -20.0},
    ]
