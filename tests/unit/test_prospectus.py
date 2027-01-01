"""Reading facts from prospectus text. The samples copy the wording and layout of real red herring prospectuses."""

import io
import zipfile

import pytest

from src.website.prospectus import (
    bse_offer, purpose_of, read_cases, read_cash, read_financials, read_offer_text, read_pages, read_peers, read_prospectus,
    read_uses, read_weighted,
)

KPI = (
    "Key Performance Indicator Metric September 30, 2026 Fiscal 2026 Fiscal 2025 Fiscal 2024 "
    "Revenue from Operations(1) ₹ In Million 6,468.44 6,147.69 6,304.24 4,877.51 "
    "EBITDA(2) ₹ In Million 674.16 569.66 536.26 342.78 EBITDA Margin(3) % 10.42 9.27 8.51 7.03 "
    "PAT(4) ₹ In Million 442.30 289.29 297.72 267.40 PAT Margin(5) % {margins} "
    "Debt to Equity Ratio(7) Times 1.73 1.70 1.09 1.32 ROE(10) % 24.33 21.05 27.42 33.87 ROCE(11) % 13.53 15.27 24.67 18.67"
)
MARGINS = "6.73 4.62 4.66 5.30"


def test_financials_are_read_in_crore_and_in_the_order_of_time():
    found = read_financials(["", KPI.format(margins=MARGINS)])
    assert found["page"] == 2
    assert [(row["year"], row["month"]) for row in found["periods"]] == [(2024, 3), (2025, 3), (2026, 3), (2026, 9)]
    last_year = found["periods"][2]
    assert (last_year["revenue_cr"], last_year["profit_cr"]) == (614.77, 28.93)
    assert (last_year["roe_pct"], last_year["debt_equity"]) == (21.05, 1.7)


def test_financials_that_do_not_agree_with_their_own_margins_are_refused():
    # Profit over revenue must equal the printed margin. Here the margins belong to other years.
    assert read_financials([KPI.format(margins="5.30 9.90 1.20 6.73")]) is None


EPS = (
    "1. Basic and Diluted Earnings Per Equity Share (“EPS”) of face value of ₹5 each: Financial Year/Period Basic & Diluted EPS* (in ₹) Weight "
    "Financial Year ended March 31, 2026 1.53 3 Financial Year ended March 31, 2025 1.58 2 Financial Year ended March 31, 2024 1.41 1 "
    "Weighted Average {} For the six months period ended September 30, 2026** 2.34"
)


def test_earnings_per_share_need_the_printed_average_to_be_right():
    assert read_weighted([EPS.format("1.53")], r"\beps\b")["years"] == {"2026": 1.53, "2025": 1.58, "2024": 1.41}
    assert read_weighted([EPS.format("2.90")], r"\beps\b") is None


def test_court_cases_against_the_company_only():
    page = (
        "A summary of outstanding litigation is provided below: (₹ in Lakhs) Nature of Cases Number of outstanding cases Amount Involved* "
        "Litigation involving our Company Criminal proceedings against our Company Nil Nil Criminal proceedings by our Company Nil Nil "
        "Material civil litigation against our Company 2 4.31 Material civil litigation by our Company 4 480.28 "
        "Actions by statutory or regulatory Authorities Nil Nil Direct and indirect tax proceedings 142 1,055.61 "
        "Litigation involving our Directors Criminal proceedings against our Directors 3 Nil Direct and indirect tax proceedings 9 77.00"
    )
    cases = read_cases([page])
    assert (cases["criminal"], cases["civil"], cases["tax"], cases["regulatory"]) == (0, 2, 142, 0)
    assert cases["amount_cr"] == 10.6  # the 4 cases it filed itself and the directors' cases are not in it


def test_use_of_money_with_amounts_from_the_plain_table():
    page = (
        "The Net Proceeds are proposed to be utilized as follows: (₹ in million) Particulars Estimated Amount "
        "Funding capital expenditure towards setting up the Proposed Facility 2,433.97 "
        "Part funding of the incremental working capital requirements of our Company 1,659.52 General corporate purposes (1) [●] Net Proceeds (1) [●] "
        "Schedule of deployment: (₹ in million) Particulars Total estimated cost Amount deployed "
        "Funding capital expenditure towards setting up the Proposed Facility 3,174.00(1) 451.21 288.82 2,433.97 "
        "Part funding of the incremental working capital requirements of our Company 1,659.52 - - 1,659.52 General corporate purposes (3) [●]"
    )
    assert read_uses([page])["uses"] == [
        {"kind": "build", "amount_cr": 243.4}, {"kind": "working", "amount_cr": 165.95}, {"kind": "general", "amount_cr": None},
    ]


def test_a_sentence_that_names_only_general_purposes_is_not_taken_as_the_plan():
    assert read_uses(["We will utilize the Net Proceeds towards the aforementioned objects and for general corporate purposes."]) is None


@pytest.mark.parametrize("text, kind", [
    ("Funding inorganic growth through unidentified acquisitions", "buy"),
    ("acquisition of advanced jewellery design software", "tech"),
    ("the acquisition of machinery and equipment", "build"),
    ("Pre-payment or scheduled re-payment of certain outstanding borrowings", "repay"),
])
def test_purposes(text, kind):
    assert purpose_of(text) == kind


def test_cash_flow_must_add_up():
    page = (
        "Restated statement of cash flows (₹ in million) Particulars Fiscal 2026 Fiscal 2025 Fiscal 2024 "
        "Profit before tax 400.00 390.00 350.00 Net cash generated from / (used in) operating activities (A) (525.00) 492.20 168.10 "
        "Net cash used in investing activities (B) (100.00) (200.00) (50.00) Net cash from financing activities (C) 700.00 (250.00) (100.00) "
        "Net increase / (decrease) in cash and cash equivalents (A+B+C) {} 42.20 18.10"
    )
    blank = [""] * 40
    assert read_cash([*blank, page.format("75.00")])["years"] == {"2026": -52.5, "2025": 49.22, "2024": 16.81}
    assert read_cash([*blank, page.format("975.00")]) is None


def test_exchange_sentence_on_the_size():
    text = "Fresh Issue aggregating up to Rs. 2,000 million and Offer for Sale of up to 1,000,000 Equity Shares (including anchor portion of 500,000 Equity Shares)"
    assert read_offer_text(text, 100.0) == {"fresh_cr": 200.0, "sale_cr": 10.0}
    assert read_offer_text("Details to be announced", 100.0) is None


def test_bse_issue_size_uses_the_share_counts_in_the_prospectus():
    shares = {"shares_before": 10_000_000, "shares_after": 14_000_000, "sale_shares": 0}
    assert bse_offer(shares, 5_000_000, 50.0) == {"fresh_cr": 20.0, "sale_cr": 5.0}
    assert bse_offer(shares, None, None) is None


def test_peers_range():
    page = (
        "Industry Peer Group P/E ratio Particulars P/E ratio* Name of the Company Highest 63.80 Apar Industries Limited "
        "Lowest 19.37 Dynamic Cables Limited Average 36.15 * As certified by the Independent Chartered Accountant"
    )
    found = read_peers([*[""] * 60, page])
    assert (found["page"], found["low"], found["high"], found["average"]) == (61, 19.37, 63.8, 36.15)


def test_nothing_is_invented_for_an_empty_or_strange_document():
    facts = read_prospectus(["This page has no figures."] * 5)
    assert {facts[name] for name in ("financials", "eps", "ronw", "cash", "peers", "uses", "cases", "sector", "business")} == {None}


def test_files_that_are_not_a_prospectus_are_refused():
    with pytest.raises(Exception):
        read_pages(b"<html>not found</html>")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as packed:
        packed.writestr("readme.txt", "no pdf here")
    with pytest.raises(Exception):
        read_pages(archive.getvalue())
