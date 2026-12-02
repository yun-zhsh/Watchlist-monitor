"""Tata Consultancy Services (TCS.NS): the NSE provider and the nse_indas layout (Ind AS XBRL and the results statement PDF).

The text fixtures below are abridged from TCS's filings on NSE (figures in INR crore, as filed); the saved-data tests at the end run on
data/filings/TCS.NS once the scheduled workflow has saved it."""

import io
import json
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest
import requests
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DictionaryObject, NameObject, StreamObject

from valuation_monitor import nse_indas as nse
from valuation_monitor.config import parse_config
from valuation_monitor.filings import PERIOD_END_SHARES, build_history, parse_announcement
from valuation_monitor.market_calendar import IN, get_market
from valuation_monitor.providers import nse as provider_module
from valuation_monitor.providers.base import Filing
from valuation_monitor.providers.nse import NseProvider, nse_time, results_period, same_figures

FOLDER = Path(__file__).parent.parent / "data" / "filings" / "TCS.NS"


def xbrl(end="2026-09-30", start="2026-07-01", revenue="731880000000", profit="138840000000", eps="38.37", equity="1189860000000",
         capital="3620000000", face="1", nature="Consolidated", prefix="in-capmkt", extra="") -> bytes:
    """A minimal XBRL instance in NSE's form (contexts OneD for the quarter, FourD for the year to date, OneI for the quarter end)."""
    def fact(tag, ctx, value):
        return f'<{prefix}:{tag} contextRef="{ctx}" unitRef="INR" decimals="-7">{value}</{prefix}:{tag}>' if value is not None else ""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:{prefix}="http://example/{prefix}">
<xbrli:context id="OneD"><xbrli:period><xbrli:startDate>{start}</xbrli:startDate><xbrli:endDate>{end}</xbrli:endDate></xbrli:period></xbrli:context>
{fact("NatureOfReportStandaloneConsolidated", "OneD", nature)}
{fact("DateOfStartOfReportingPeriod", "OneD", start)}{fact("DateOfEndOfReportingPeriod", "OneD", end)}
{fact("DateOfStartOfReportingPeriod", "FourD", "2026-04-01")}{fact("DateOfEndOfReportingPeriod", "FourD", end)}
{fact("RevenueFromOperations", "OneD", revenue)}{fact("RevenueFromOperations", "FourD", "1454630000000")}
{fact("ProfitOrLossAttributableToOwnersOfParent", "OneD", profit)}
{fact("BasicEarningsLossPerShareFromContinuingOperations", "OneD", eps)}
{fact("BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations", "OneD", eps)}
{fact("PaidUpValueOfEquityShareCapital", "OneD", capital)}{fact("FaceValueOfEquityShareCapital", "OneD", face)}
{fact("EquityAttributableToOwnersOfParent", "OneI", equity)}{extra}
</xbrli:xbrl>""".encode()


STATEMENT = """TATA CONSULTANCY SERVICES LIMITED
September 30, June 30, September 30, September 30, September 30, March 31,
2026 2026 2025 2026 2025 2026
Revenue from operations 73,188 72,275 65,799 1,45,463 1,29,236 2,67,021
Other income 1,337 1,568 867 2,905 2,527 4,402
TOTAL INCOME 74,525 73,843 66,666 1,48,368 1,31,763 2,71,423
PROFIT FOR THE PERIOD 13,934 13,420 12,131 27,354 24,950 49,454
Profit for the period attributable to:
Shareholders of the Company 13,884 13,349 12,075 27,233 24,835 49,210
Non-controlling interests 50 71 56 121 115 244
Other comprehensive income for the period attributable to:
Shareholders of the Company (163) 253 420 90 1,701 2,750
Non-controlling interests 3 (5) 7 9 12 39
Paid up equity share capital (Face value: 1 per share) 362 362 362 362 362 362
Audited Consolidated Interim Statement of Financial Results
Earnings per equity share:- Basic and diluted (t) 38.37 36.90 33.37 75.27 68.64 135.92"""

BALANCE = """As at As at
September 30, 2026 March 31, 2026
EQUITY AND LIABILITIES
Equity
Share capital 362 362
Other equity 1,18,624 1,06,878
Equity attributable to shareholders of the Company 1,18,986 1,07,240
Non-controlling interests 1,008 1,238
TATA CONSULTANCY SERVICES LIMITED
Audited Consolidated Interim Balance Sheet"""

STANDALONE = """Revenue from operations 60,441 59,553 54,531
Other income 3,049 3,406 1,768
TOTAL INCOME 63,490 62,959 56,299
PROFIT FOR THE PERIOD 14,104 13,642 11,828
Paid up equity share capital (Face value: 1 per share) 362 362 362
Audited Standalone Interim Statement of Financial Results
Earnings per equity share:- Basic and diluted (t) 38.98 37.70 32.70"""


def text_pdf(pages: list[str]) -> bytes:
    """A PDF whose pages show these lines of text in Helvetica (a standard font, nothing embedded)."""
    writer = PdfWriter()
    font = writer._add_object(DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                                NameObject("/BaseFont"): NameObject("/Helvetica")}))
    for text in pages:
        page = writer.add_blank_page(600, 800)
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        content = StreamObject()
        lines = text.splitlines()
        ops = [f"BT /F1 7 Tf 20 {780 - 11 * i} Td ({line.replace('(', chr(92) + '(').replace(')', chr(92) + ')')}) Tj ET" for i, line in enumerate(lines)]
        content._data = "\n".join(ops).encode("latin-1")
        page[NameObject("/Contents")] = writer._add_object(content)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


# --- XBRL ---


def test_xbrl_gives_the_quarter_in_millions_and_the_period_end_shares():
    parsed = nse.parse_xbrl(xbrl())
    assert parsed.period == pd.Period("2026Q3") and parsed.currency == "INR" and parsed.quarterly
    assert parsed.values == {"revenue": [731880.0], "profit": [138840.0], "eps": [38.37], "equity": [1189860.0], "wa_shares": [3620.0]}


def test_xbrl_of_the_older_taxonomy_and_a_quarter_without_a_balance_sheet():
    parsed = nse.parse_xbrl(xbrl(end="2020-09-30", start="2020-07-01", revenue="401350000000.00", profit="74750000000.00", eps="19.93",
                                 equity=None, capital="3750000000.00", prefix="in-bse-fin"))
    assert parsed.period == pd.Period("2020Q3")
    assert parsed.values == {"revenue": [401350.0], "profit": [74750.0], "eps": [19.93], "wa_shares": [3750.0]}


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"nature": "Standalone"}, "standalone"),
        ({"start": "2026-04-01"}, "not a quarter"),
        ({"profit": None}, "profit attributable"),
        ({"extra": '<in-capmkt:BasicEarningsLossPerShareFromContinuingOperations contextRef="OneD">38.73</in-capmkt:BasicEarningsLossPerShareFromContinuingOperations>'}, "different values"),
    ],
)
def test_xbrl_that_cannot_be_used(kwargs, message):
    with pytest.raises(ValueError, match=message):
        nse.parse_xbrl(xbrl(**kwargs))


# --- the results statement ---


def test_statement_gives_the_quarter_column():
    found = nse.read_statement(["auditor's report", STANDALONE, STATEMENT, BALANCE])
    comparatives, march = found.pop("comparatives"), found.pop("march_equity")  # the other columns, read and checked the same way
    assert comparatives["previous"]["eps"] == 36.9 and set(comparatives) == {"previous", "prior_year"} and march > 0
    assert found == {"revenue": 73188, "other_income": 1337, "total_income": 74525, "profit_total": 13934, "profit": 13884, "minority": 50,
                     "capital": 362, "eps": 38.37, "equity": 118986}


def test_parsed_statement_is_in_millions_with_the_period_end_shares():
    parsed = nse.parse_statement(text_pdf([STATEMENT, BALANCE]), pd.Period("2026Q3"))
    assert parsed.values == {"revenue": [731880.0], "profit": [138840.0], "eps": [38.37], "wa_shares": [3620.0], "equity": [1189860.0]}


@pytest.mark.parametrize(
    "old, new, message",
    [
        ("Revenue from operations 73,188", "Revenue from operations 73,138", "is not the total income"),  # a misread digit
        ("Shareholders of the Company 13,884", "Shareholders of the Company 13,834", "is not the profit for the period"),
        ("Basic and diluted (t) 38.37", "Basic and diluted (t) 33.37", "net profit / EPS"),
        ("Basic and diluted (t) 38.37", "Basic and diluted (t) 38.3?", "not a well-formed number"),
        ("TOTAL INCOME 74,525", "TOTAL INCOME 74,52S", "not a well-formed number"),
        ("Non-controlling interests 50 71", "Non controlling_ 50 71", "is not the profit for the period"),  # the next split (OCI) is not the profit's
    ],
)
def test_a_statement_that_fails_a_check_is_unreadable(old, new, message):
    with pytest.raises(nse.StatementUnreadable, match=message):
        nse.read_statement([STATEMENT.replace(old, new, 1), BALANCE])


def test_a_statement_without_the_split_of_the_profit_is_unreadable():
    rows = STATEMENT.replace("Non-controlling interests 50", "Non controlling 50").replace("Non-controlling interests 3", "Non controlling 3")
    with pytest.raises(nse.StatementUnreadable, match="no split of the profit"):
        nse.read_statement([rows + "\nNon-controlling interests", BALANCE])


def test_a_balance_sheet_that_fails_its_check_only_drops_the_equity():
    found = nse.read_statement([STATEMENT, BALANCE.replace("1,18,986", "1,18,936")])
    assert "equity" not in found and "is not the equity attributable" in found["equity_unreadable"]
    assert found["profit"] == 13884


def test_press_release_balance_sheet():
    page = press_release("June 30, 2026", "March 31, 2026", ("1,07,240", "1,09,633"))
    assert nse.read_press_release_balance(["cover", page], pd.Period("2026Q2")) == (107240.0, 109633.0, 1)
    year_end = page.replace("As at March 31, 2026 and June 30, 2026", "As at March 31, 2025, and March 31, 2026")  # with a comma (April 2026)
    assert nse.read_press_release_balance([year_end], pd.Period("2026Q1"))[:2] == (107240.0, 109633.0)
    with pytest.raises(nse.StatementUnreadable, match="not at the last March 31 and the quarter end"):
        nse.read_press_release_balance([page], pd.Period("2026Q3"))
    with pytest.raises(nse.StatementUnreadable, match="not a well-formed number"):
        nse.read_press_release_balance([page.replace("1,09,633", "1,09,6S3")], pd.Period("2026Q2"))
    with pytest.raises(nse.StatementUnreadable, match="no Ind AS consolidated balance sheet"):
        nse.read_press_release_balance([BALANCE, STATEMENT], pd.Period("2026Q3"))  # the results statement's own balance sheet is not it
    assert nse.parse_press_release(text_pdf([page]), pd.Period("2026Q2")).values == {"equity": [1096330.0]}


def test_a_statement_with_images_only_is_unreadable():
    with pytest.raises(nse.StatementUnreadable, match="no consolidated statement"):
        nse.read_statement(["", "", "Independent Auditor's Report"])


def test_row_numbers_notes_and_formulas_are_not_figures():
    assert nse._row("3 TOTAL INCOME (1+2) 35,486 33,069") == ("totalincome", ["35,486", "33,069"])
    assert nse._row("12 Paid up equity share capital (Face value: 1 per share) 383 191") == ("paidupequitysharecapital", ["383", "191"])
    assert nse._row("Deferred tax (254) (66)") == ("deferredtax", ["(254)", "(66)"])
    assert nse._row("Reve nue from opera tions 70,698 67,087") == ("revenuefromoperations", ["70,698", "67,087"])


# --- announcements and the provider ---


def test_nse_times():
    assert nse_time("08-Oct-2026 15:40:12", "08-Oct-2026 15:40:15") == pd.Timestamp("2026-10-08 15:40:15")
    assert nse_time("09-Jul-2020 17:52:00", "-") == pd.Timestamp("2020-07-09 17:52:00")
    assert results_period(pd.Timestamp("2026-10-08 15:40")) == pd.Period("2026Q3")
    assert results_period(pd.Timestamp("2026-04-09 15:55")) == pd.Period("2026Q1")


def test_market_in_closes_at_1530():
    assert get_market("IN") is IN
    assert IN.available_date(pd.Timestamp("2026-10-08 15:40")) == pd.Timestamp("2026-10-09")
    assert IN.available_date(pd.Timestamp("2026-10-08 15:29")) == pd.Timestamp("2026-10-08")


def test_config_for_an_indian_stock():
    config = parse_config({"stocks": [{"symbol": "TCS.NS", "name": "Tata Consultancy Services", "metrics": ["pe", "ps", "pb"], "fiscal_year_end": 3}]})
    stock = config.stocks[0]
    assert (stock.market, stock.filing_format, stock.fiscal_year_end) == ("IN", "nse_indas", 3)
    assert stock.filing_source.startswith("NSE")
    with pytest.raises(ValueError, match="does not match market"):
        parse_config({"stocks": [{"symbol": "TCS.NS", "name": "x", "filing_format": "cn_report"}]})


ANN = "https://www.nseindia.com/api/corporate-announcements?index=equities&symbol=TCS"
FIN = "https://www.nseindia.com/api/corporates-financial-results?index=equities&symbol=TCS&period=Quarterly"
INT = "https://www.nseindia.com/api/integrated-filing-results?index=equities&symbol=TCS&type=Integrated%20Filing-%20Financials"
ARCHIVE = "https://nsearchives.nseindia.in/corporate/"


def announcements():
    return [
        {"an_dt": "08-Oct-2026 15:40:12", "exchdisstime": "08-Oct-2026 15:40:13", "desc": "Outcome of Board Meeting", "attchmntFile": ARCHIVE + "Q3_results.pdf",
         "attchmntText": "Tata Consultancy Services Limited has submitted to the Exchange, the financial results for the period ended September 30, 2026."},
        {"an_dt": "08-Oct-2026 15:43:32", "exchdisstime": "-", "desc": "Press Release", "attchmntFile": ARCHIVE + "press.pdf", "attchmntText": "press release"},
        {"an_dt": "09-Jul-2026 15:52:21", "exchdisstime": "09-Jul-2026 15:52:23", "desc": "Outcome of Board Meeting", "attchmntFile": ARCHIVE + "Q2_scan.pdf",
         "attchmntText": "submitted to the Exchange, the financial results for the period ended June 30, 2026."},
        {"an_dt": "09-Jul-2026 15:56:21", "exchdisstime": "09-Jul-2026 15:56:23", "desc": "Financial Result Updates", "attchmntFile": ARCHIVE + "Q2_scan_again.pdf",
         "attchmntText": "submitted to the Exchange, the financial results for the period ended June 30, 2026."},
        {"an_dt": "09-Jul-2026 15:58:06", "exchdisstime": "09-Jul-2026 15:58:07", "desc": "Press Release", "attchmntFile": ARCHIVE + "press_q2.pdf", "attchmntText": "press release"},
        {"an_dt": "14-Jul-2026 11:30:12", "exchdisstime": "-", "desc": "Press Release", "attchmntFile": ARCHIVE + "deal.pdf", "attchmntText": "a deal"},  # not a results day
    ]


def press_release(end: str, march: str, funds: tuple[str, str], assets: tuple[str, str] = ("1,82,351", "1,84,150")) -> str:
    """The Ind AS balance sheet page of a press release (abridged from TCS's)."""
    return f"""Ind-AS & IFRS
Consolidated Statements of Financial Position
(In millions of INR)
Shareholders' Funds 1,093,760 1,117,690
Earnings per share in INR 35.27 37.92 38.28
Consolidated Balance Sheet
As at {march} and {end}
(In crores of INR)
ASSETS
Property and equipment 13,697 14,029
Total Assets {assets[0]} {assets[1]}
EQUITY AND LIABILITIES
Shareholders' Funds {funds[0]} {funds[1]}
Non-controlling interests 1,238 995
Total Liabilities {assets[0]} {assets[1]}"""


def responses():
    q2 = xbrl(end="2026-06-30", start="2026-04-01", revenue="722750000000", profit="133490000000", eps="36.9", equity=None)
    return {
        ANN: json.dumps(announcements()).encode(),
        FIN: b"[]",
        INT: json.dumps({"data": [
            {"consolidated": "Consolidated", "qe_Date": "30-SEP-2026", "broadcast_Date": "08-Oct-2026 22:07:33", "creation_Date": "08-Oct-2026 22:08:10", "xbrl": ARCHIVE + "xbrl/q3.xml"},
            {"consolidated": "Standalone", "qe_Date": "30-SEP-2026", "broadcast_Date": "08-Oct-2026 22:07:30", "creation_Date": "08-Oct-2026 22:07:48", "xbrl": ARCHIVE + "xbrl/q3s.xml"},
            {"consolidated": "Consolidated", "qe_Date": "30-JUN-2026", "broadcast_Date": "09-Jul-2026 18:36:12", "creation_Date": "09-Jul-2026 18:36:20", "xbrl": ARCHIVE + "xbrl/q2.xml"},
            {"consolidated": "Consolidated", "qe_Date": "31-MAR-2026", "broadcast_Date": "09-Apr-2026 23:42:16", "creation_Date": "09-Apr-2026 23:42:18", "xbrl": ARCHIVE + "xbrl/q1.xml"},
        ]}).encode(),
        ARCHIVE + "xbrl/q1.xml": xbrl(end="2026-03-31", start="2026-01-01", revenue="706980000000", profit="137180000000", eps="37.92", equity="1072400000000"),
        ARCHIVE + "press.pdf": text_pdf(["TCS press release", press_release("September 30, 2026", "March 31, 2026", ("1,07,240", "1,18,986"))]),
        ARCHIVE + "press_q2.pdf": text_pdf(["TCS press release", press_release("June 30, 2026", "March 31, 2026", ("1,07,240", "1,09,633"))]),
        ARCHIVE + "xbrl/q3.xml": xbrl(),
        ARCHIVE + "xbrl/q2.xml": q2,
        ARCHIVE + "Q3_results.pdf": text_pdf(["Dear Sirs", STATEMENT, "Notes", BALANCE]),
        ARCHIVE + "Q2_scan.pdf": text_pdf(["", ""]),  # statement pages as images only
        ARCHIVE + "Q2_scan_again.pdf": text_pdf(["", ""]),
    }


class FakeHttp:
    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def get_bytes(self, url, params=None, immutable=False, cache=True, retries=3):
        self.calls.append(url)
        answer = self.answers.get(url)
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            raise requests.HTTPError(f"404 {url}")
        return answer


XBRL_Q1 = ("Ind AS XBRL of the consolidated results for the quarter ended March 31, 2026", "2026-04-09 23:42:18", False, False, False)
XBRL_Q2 = ("Ind AS XBRL of the consolidated results for the quarter ended June 30, 2026", "2026-07-09 18:36:20", False, False, False)
PRESS_Q2 = ("Press release (PDF) for the quarter ended June 30, 2026", "2026-07-09 15:58:07", False, False, True)
STATEMENT_Q3 = ("Results statement (PDF) for the quarter ended September 30, 2026", "2026-10-08 15:40:13", False, False, False)
PRESS_Q3 = ("Press release (PDF) for the quarter ended September 30, 2026", "2026-10-08 15:43:32", False, False, True)


def view(filings):
    return [(f.title, f"{f.published}", f.provisional, f.correction, f.supplement) for f in filings]


def provider_filings(tmp_path, answers=None, http=None):
    return NseProvider(http or FakeHttp(answers or responses()), tmp_path).results_announcements("TCS.NS", datetime(2026, 1, 1))


@pytest.fixture(autouse=True)
def from_the_first_quarter_of_2026(monkeypatch):
    monkeypatch.setitem(provider_module.FIRST_QUARTER, "TCS.NS", pd.Period("2026Q1"))


def test_provider_pairs_each_statement_with_its_xbrl_and_press_release(tmp_path):
    filings = provider_filings(tmp_path)
    assert view(filings) == [XBRL_Q1, PRESS_Q2, XBRL_Q2, STATEMENT_Q3, PRESS_Q3]  # the statement's XBRL adds nothing: not a record of its own
    assert filings[3].note == "figures confirmed by the Ind AS XBRL of the consolidated results for the quarter ended September 30, 2026 published 2026-10-08 22:08"
    assert filings[1].url == ARCHIVE + "press_q2.pdf#page=2"  # the page of the press release's balance sheet in the original
    index = json.loads((tmp_path / "TCS.NS" / "index.json").read_text())
    unreadable = [(e["kind"], e["url"]) for e in index if e.get("unreadable")]
    assert unreadable == [  # checked, not saved: the June statement's attachments are images only; the September statement holds no press release
        ("press_release", ARCHIVE + "Q2_scan.pdf"), ("statement", ARCHIVE + "Q2_scan.pdf"),
        ("press_release", ARCHIVE + "Q2_scan_again.pdf"), ("statement", ARCHIVE + "Q2_scan_again.pdf"),
        ("press_release", ARCHIVE + "Q3_results.pdf"),
    ]
    statement = next(e for e in index if e["kind"] == "statement" and e.get("file"))
    assert statement["pages"] == [2, 4] and len(PdfReader(tmp_path / "TCS.NS" / statement["file"]).pages) == 2  # only the pages read
    june = next(e for e in index if e["kind"] == "press_release" and e.get("file") and e["period"] == "2026-06-30")
    assert june["figures"] == {"equity": 1096330.0} and june["march_equity"] == {"2026-03-31": 1072400.0} and june["page"] == 2
    assert len(PdfReader(tmp_path / "TCS.NS" / june["file"]).pages) == 1
    assert ARCHIVE + "deal.pdf" not in [e["url"] for e in index]  # a press release of another day is not a results press release
    assert ARCHIVE + "xbrl/q3s.xml" not in [e["url"] for e in index]  # the standalone XBRL is not taken


def test_the_june_quarter_has_a_pb_from_the_press_release(tmp_path):
    parsed = [parse_announcement(f, "nse_indas", IN) for f in provider_filings(tmp_path)]
    history = build_history(parsed, fiscal_year_end=3, preliminary_kind="results statement")
    equity = history.quarters["equity"][pd.Period("2026Q2")]
    assert equity.value == 1096330.0 and equity.published == pd.Timestamp("2026-07-09 15:58:07")
    assert equity.note == "equity from the Ind AS consolidated balance sheet of the press release"
    june = history.ttm[history.ttm["report_date"] == pd.Timestamp("2026-06-30")].iloc[-1]
    assert june["book_value_per_share"] == pytest.approx(1096330 / 3620, abs=1e-4)
    detail = history.ttm_detail[list(history.ttm["report_date"]).index(pd.Timestamp("2026-06-30"))]
    assert detail["equity_note"] == "equity from the Ind AS consolidated balance sheet of the press release"  # shown with the PB formula


@pytest.mark.parametrize(
    "funds, assets, reason",
    [
        (("1,07,250", "1,09,633"), ("1,82,351", "1,84,150"), "is not the known"),  # the March column misread
        (("1,07,240", "1,09,633"), ("1,82,351", "1,84,160"), "are not its total liabilities"),
    ],
)
def test_a_press_release_that_fails_a_check_is_unreadable(tmp_path, funds, assets, reason):
    answers = responses()
    answers[ARCHIVE + "press_q2.pdf"] = text_pdf(["TCS", press_release("June 30, 2026", "March 31, 2026", funds).replace(
        "Total Assets 1,82,351 1,84,150", f"Total Assets {assets[0]} {assets[1]}")])
    assert PRESS_Q2 not in view(provider_filings(tmp_path, answers))
    index = json.loads((tmp_path / "TCS.NS" / "index.json").read_text())
    assert reason in next(e for e in index if e["url"] == ARCHIVE + "press_q2.pdf")["unreadable"]


def test_a_press_release_whose_march_equity_is_unknown_is_not_used(tmp_path, monkeypatch):
    monkeypatch.setitem(provider_module.FIRST_QUARTER, "TCS.NS", pd.Period("2026Q2"))  # the March 2026 XBRL is not read
    assert PRESS_Q2 not in view(provider_filings(tmp_path))
    index = json.loads((tmp_path / "TCS.NS" / "index.json").read_text())
    assert "cannot be checked" in next(e for e in index if e["url"] == ARCHIVE + "press_q2.pdf")["unreadable"]
    assert PRESS_Q3 in view(provider_filings(tmp_path))  # a half year's is checked against the statement's equity instead


def test_a_press_release_that_differs_from_the_statement_is_unreadable(tmp_path):
    answers = responses()
    answers[ARCHIVE + "press.pdf"] = text_pdf(["TCS", press_release("September 30, 2026", "March 31, 2026", ("1,07,240", "1,18,936"))])
    assert PRESS_Q3 not in view(provider_filings(tmp_path, answers))
    index = json.loads((tmp_path / "TCS.NS" / "index.json").read_text())
    assert "is not the 1,189,860 of the results statement or XBRL" in next(e for e in index if e["url"] == ARCHIVE + "press.pdf")["unreadable"]


def test_a_statement_without_its_balance_sheet_gets_the_equity_from_the_press_release(tmp_path):
    answers = responses()
    answers[ARCHIVE + "Q3_results.pdf"] = text_pdf(["Dear Sirs", STATEMENT, "Notes", BALANCE.replace("1,18,986", "1,18,936")])  # misread
    filings = provider_filings(tmp_path, answers)
    assert view(filings)[-2:] == [STATEMENT_Q3, PRESS_Q3]  # the press release, before the XBRL, gives the equity: the XBRL adds nothing
    history = build_history([parse_announcement(f, "nse_indas", IN) for f in filings], fiscal_year_end=3, preliminary_kind="results statement")
    equity = history.quarters["equity"][pd.Period("2026Q3")]
    assert equity.value == 1189860.0 and equity.published == pd.Timestamp("2026-10-08 15:43:32")
    assert not history.ttm_detail[-1]["provisional"]


def test_a_statement_without_its_balance_sheet_or_press_release_is_provisional_until_the_xbrl_adds_the_equity(tmp_path):
    answers = responses()
    answers[ARCHIVE + "Q3_results.pdf"] = text_pdf(["Dear Sirs", STATEMENT, "Notes", BALANCE.replace("1,18,986", "1,18,936")])
    answers[ARCHIVE + "press.pdf"] = text_pdf(["a scan", ""])
    filings = provider_filings(tmp_path, answers)
    assert [(f.title.split(" for ")[0], f.provisional, f.correction) for f in filings][-2:] == [
        ("Results statement (PDF)", True, False),
        ("Ind AS XBRL of the consolidated results", False, True),
    ]
    parsed = [parse_announcement(f, "nse_indas", IN) for f in filings]
    assert all(a.shares_label == PERIOD_END_SHARES for a in parsed if not a.supplement)
    history = build_history(parsed, fiscal_year_end=3, preliminary_kind="results statement")
    q3 = history.quarters["eps"][pd.Period("2026Q3")]
    assert q3.value == 38.37 and q3.published == pd.Timestamp("2026-10-08 15:40:13")  # the same figure in both: the statement's time stays
    equity = history.quarters["equity"][pd.Period("2026Q3")]
    assert equity.value == 1189860.0 and equity.published == pd.Timestamp("2026-10-08 22:08:10")  # from the XBRL's own time
    assert history.ttm["book_value_per_share"].iloc[-1] == pytest.approx(1189860 / 3620, abs=1e-4)
    assert not history.ttm_detail[-1]["provisional"]


def test_history_takes_the_statement_from_its_own_time(tmp_path):
    history = build_history([parse_announcement(f, "nse_indas", IN) for f in provider_filings(tmp_path)], fiscal_year_end=3, preliminary_kind="results statement")
    q3 = history.quarters["eps"][pd.Period("2026Q3")]
    assert q3.value == 38.37 and q3.published == pd.Timestamp("2026-10-08 15:40:13")  # the same figure in both: the statement's time stays
    assert history.label(pd.Period("2026Q3")) == "FY2027Q2"


def test_a_statement_that_differs_from_its_xbrl_is_unreadable(tmp_path):
    answers = responses()
    answers[ARCHIVE + "xbrl/q3.xml"] = xbrl(eps="38.38")
    filings = provider_filings(tmp_path, answers)
    assert "Results statement (PDF) for the quarter ended September 30, 2026" not in [f.title for f in filings]
    index = json.loads((tmp_path / "TCS.NS" / "index.json").read_text())
    assert any("differs from the XBRL" in e.get("unreadable", "") for e in index)


def test_partial_failure_saves_what_was_fetched_and_retries_the_rest(tmp_path, capsys):
    answers = responses()
    answers[ARCHIVE + "xbrl/q3.xml"] = requests.ConnectionError("reset")
    answers[ARCHIVE + "Q3_results.pdf"] = requests.ConnectionError("reset")
    filings = provider_filings(tmp_path, answers)
    err = capsys.readouterr().err
    assert err.count("ERROR TCS.NS") == 3  # the September XBRL, and the statement's attachment twice (as statement and as press release)
    assert view(filings) == [XBRL_Q1, PRESS_Q2, XBRL_Q2]
    index_path = tmp_path / "TCS.NS" / "index.json"
    assert len(json.loads(index_path.read_text())) == 7  # two XBRL, the June press release and the four checks of the two June scans
    http = FakeHttp(responses())
    filings = provider_filings(tmp_path, http=http)
    assert view(filings) == [XBRL_Q1, PRESS_Q2, XBRL_Q2, STATEMENT_Q3, PRESS_Q3]
    assert ARCHIVE + "Q2_scan.pdf" not in http.calls and ARCHIVE + "xbrl/q2.xml" not in http.calls  # what was checked is not downloaded again


def test_an_unreadable_entry_deleted_from_the_index_is_read_again(tmp_path):
    provider_filings(tmp_path)
    index_path = tmp_path / "TCS.NS" / "index.json"
    index = [e for e in json.loads(index_path.read_text()) if (e["kind"], e["url"]) != ("statement", ARCHIVE + "Q2_scan.pdf")]
    index_path.write_text(json.dumps(index))
    http = FakeHttp(responses())
    provider_filings(tmp_path, http=http)
    assert http.calls.count(ARCHIVE + "Q2_scan.pdf") == 1


def test_without_the_network_the_saved_documents_are_used(tmp_path, capsys):
    expected = view(provider_filings(tmp_path))
    offline = FakeHttp({url: requests.ConnectionError("offline") for url in responses()})
    assert view(provider_filings(tmp_path, http=offline)) == expected and "cannot reach NSE" in capsys.readouterr().err


def test_same_figures():
    assert same_figures({"eps": 38.37, "revenue": 731880.0}, {"eps": 38.37, "revenue": 731880.0, "equity": 1.0})
    assert not same_figures({"eps": 38.37}, {"eps": 38.38})


# --- the saved data (data/filings/TCS.NS, saved by the scheduled workflow) ---

saved = pytest.mark.skipif(not (FOLDER / "index.json").exists(), reason="data/filings/TCS.NS is saved by the scheduled workflow")


@saved
def test_every_saved_document_parses_and_net_profit_over_eps_is_near_the_shares():
    index = json.loads((FOLDER / "index.json").read_text(encoding="utf-8"))
    for e in (e for e in index if e.get("file")):
        content = (FOLDER / e["file"]).read_bytes()
        period = nse.title_period(e["title"])
        parse = {"xbrl": nse.parse_xbrl, "statement": lambda c: nse.parse_statement(c, period), "press_release": lambda c: nse.parse_press_release(c, period)}
        v = parse[e["kind"]](content).values
        assert {k: round(x[0], 6) for k, x in sorted(v.items())} == e["figures"], e["file"]
        if e["kind"] != "press_release":
            assert abs(v["profit"][0] / v["eps"][0] / v["wa_shares"][0] - 1) < 0.03, e["file"]


@saved
def test_every_saved_statement_agrees_with_the_xbrl_of_its_quarter():
    index = json.loads((FOLDER / "index.json").read_text(encoding="utf-8"))
    xbrl_figures = {e["period"]: e["figures"] for e in index if e["kind"] == "xbrl"}
    for e in (e for e in index if e["kind"] == "statement" and e.get("file") and e["period"] in xbrl_figures):
        assert same_figures(e["figures"], xbrl_figures[e["period"]]), e["file"]


# --- Cloud Run: NSE refuses (HTTP 403), the repository mirror gives what the scheduled workflow saved ---

MIRROR = "https://raw.githubusercontent.com/owner/repo/main/data/filings"
NSE_HOSTS = {"www.nseindia.com", "www.nseindia.in", "nsearchives.nseindia.in", "nsearchives.nseindia.com"}


def http_response(url: str, status: int, content: bytes = b"") -> requests.Response:
    r = requests.Response()
    r.status_code, r._content, r.url = status, content, url
    r.reason = {200: "OK", 403: "Forbidden", 404: "Not Found"}.get(status, "")
    return r


class RefusingSession:
    """The requests session of HttpClient on Cloud Run: NSE answers 403; the mirror serves the files saved under `root`."""

    def __init__(self, root: Path):
        self.root, self.headers, self.calls = root, {}, []

    def get(self, url, params=None, timeout=None):
        from urllib.parse import urlsplit

        self.calls.append(url)
        if urlsplit(url).hostname in NSE_HOSTS:
            return http_response(url, 403)
        if url.startswith(MIRROR + "/"):
            path = self.root / url[len(MIRROR) + 1:]
            return http_response(url, 200, path.read_bytes()) if path.is_file() else http_response(url, 404)
        return http_response(url, 404)


def test_on_cloud_run_the_mirror_gives_the_same_files_index_and_filings(tmp_path, monkeypatch, capsys):
    from valuation_monitor.providers import http as http_module
    from valuation_monitor.providers.http import HttpClient
    from valuation_monitor.providers.mirror import FilingsMirror

    monkeypatch.setattr(http_module.time, "sleep", lambda s: None)
    github = tmp_path / "github"
    expected = NseProvider(FakeHttp(responses()), github).results_announcements("TCS.NS", datetime(2026, 1, 1))  # the scheduled workflow

    http = HttpClient(cache_dir=tmp_path / "cache")
    http.session = RefusingSession(github)
    cloud = tmp_path / "cloud"
    filings = NseProvider(http, cloud, mirror=FilingsMirror(http, MIRROR)).results_announcements("TCS.NS", datetime(2026, 1, 1))
    assert "NSE refused the request" in capsys.readouterr().err
    view = lambda fs: [(f.title, f.published, f.url, f.content, f.note, f.provisional, f.correction) for f in fs]  # noqa: E731
    assert view(filings) == view(expected)
    files = lambda folder: {p.name: p.read_bytes() for p in sorted(folder.iterdir())}  # noqa: E731
    assert files(cloud / "TCS.NS") == files(github / "TCS.NS")  # the same files and index.json, byte for byte


def test_without_the_mirror_a_refusal_with_nothing_saved_is_an_error(tmp_path, monkeypatch):
    from valuation_monitor.providers import http as http_module
    from valuation_monitor.providers.http import HttpClient

    monkeypatch.setattr(http_module.time, "sleep", lambda s: None)
    http = HttpClient(cache_dir=tmp_path / "cache")
    http.session = RefusingSession(tmp_path)
    with pytest.raises(requests.HTTPError, match="403"):
        NseProvider(http, tmp_path / "data").results_announcements("TCS.NS", datetime(2026, 1, 1))


def test_the_monitor_gives_the_mirror_to_nse_only_when_set(tmp_path, monkeypatch):
    from valuation_monitor.providers.mirror import MIRROR_ENV
    from valuation_monitor.service import Monitor

    config = parse_config({"stocks": [{"symbol": "TCS.NS", "name": "Tata Consultancy Services", "metrics": ["pe"], "fiscal_year_end": 3}]})
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv(MIRROR_ENV, raising=False)
    assert Monitor(config, data_dir=tmp_path, cache_dir=tmp_path / "cache").loader.nse.mirror is None
    monkeypatch.setenv(MIRROR_ENV, MIRROR)
    assert Monitor(config, data_dir=tmp_path, cache_dir=tmp_path / "cache").loader.nse.mirror.base_url == MIRROR


# --- the copies of the documents on tcs.com supplied by the maintainer (src/valuation_monitor/supplied/TCS.NS) ---
# The figures below were compared by eye with the pages of NSE's scans of the same documents (providers/nse.SUPPLIED gives the page),
# except the equity at December 2017, which NSE's attachment lacks (nse_indas.EQUITY_NOT_ON_NSE).

SUPPLIED_FIGURES = {  # (quarter end, what is read) -> the figures (INR millions; EPS in INR), as nse.figures gives them
    ("2016-06-30", "statement"): {"eps": 32.06, "profit": 63170.0, "revenue": 293050.0, "wa_shares": 1970.4},
    ("2016-09-30", "statement"): {"eps": 33.43, "equity": 763870.0, "profit": 65860.0, "revenue": 292840.0, "wa_shares": 1970.4},
    ("2016-12-31", "statement"): {"eps": 34.4, "profit": 67780.0, "revenue": 297350.0, "wa_shares": 1970.4},
    ("2017-03-31", "statement"): {"eps": 33.52, "equity": 862140.0, "profit": 66080.0, "revenue": 296420.0, "wa_shares": 1970.4},
    ("2017-06-30", "statement"): {"eps": 30.4, "profit": 59450.0, "revenue": 295840.0, "wa_shares": 1910.0},
    ("2017-09-30", "statement"): {"eps": 33.67, "equity": 750540.0, "profit": 64460.0, "revenue": 305410.0, "wa_shares": 1910.0},
    ("2017-12-31", "statement"): {"eps": 34.12, "profit": 65310.0, "revenue": 309040.0, "wa_shares": 1910.0},
    ("2018-06-30", "results"): {"eps": 19.17, "profit": 73400.0, "revenue": 342610.0},
    ("2018-09-30", "results"): {"eps": 20.66, "profit": 79010.0, "revenue": 368540.0},
    ("2018-12-31", "results"): {"eps": 21.6, "profit": 81050.0, "revenue": 373380.0},
    ("2019-03-31", "results"): {"eps": 21.65, "profit": 81260.0, "revenue": 380100.0},
    ("2019-06-30", "results"): {"eps": 21.67, "profit": 81310.0, "revenue": 381720.0},
    ("2019-09-30", "results"): {"eps": 21.43, "profit": 80420.0, "revenue": 389770.0},
    ("2019-12-31", "results"): {"eps": 21.63, "profit": 81180.0, "revenue": 398540.0},
    ("2020-03-31", "results"): {"eps": 21.45, "profit": 80490.0, "revenue": 399460.0},
    ("2020-06-30", "results"): {"eps": 18.68, "profit": 70080.0, "revenue": 383220.0},
}
SUPPLIED_EQUITY = {  # quarter end -> (equity at the quarter end, at the last March 31) from the press release's balance sheet (INR millions)
    "2016-12-31": (817420.0, 710720.0), "2017-06-30": (702240.0, 862140.0), "2017-12-31": (794780.0, 862140.0),
    "2018-06-30": (856940.0, 851280.0), "2018-09-30": (761480.0, 851280.0), "2018-12-31": (832110.0, 851280.0),
    "2019-03-31": (894460.0, 851280.0), "2019-06-30": (893250.0, 894460.0), "2019-09-30": (950320.0, 894460.0),
    "2019-12-31": (830790.0, 894460.0), "2020-03-31": (841260.0, 894460.0), "2020-06-30": (896560.0, 841260.0),
    "2020-09-30": (951370.0, 841260.0), "2020-12-31": (800180.0, 841260.0),
}
COPIES = provider_module.SUPPLIED["TCS.NS"]


def nse_index_of_the_copies(folder: Path | None = None) -> list[dict]:
    """NSE's index entries of the attachments the copies stand for (unreadable scans), with a made-up time of a day each, and NSE's
    readable press release of March 2018 (the March 2018 equity the copies' balance sheets are checked against; its file in `folder`)."""
    if folder is not None:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "march.pdf").write_bytes(b"%PDF")
    out = [{"kind": "press_release", "period": "2018-03-31", "title": "Press release (PDF) for the quarter ended March 31, 2018", "published": "2018-04-19T17:54:01",
            "url": ARCHIVE + "march.zip", "file": "march.pdf", "page": 20, "figures": {"equity": 851280.0}, "march_equity": {"2017-03-31": 862140.0}}]
    for n, url in enumerate(dict.fromkeys(c.nse_url for c in COPIES)):
        period = next(c.period for c in COPIES if c.nse_url == url)
        out.append({"kind": "statement", "period": period, "title": "t", "published": f"{pd.Timestamp(period) + pd.Timedelta(days=12):%Y-%m-%d}T16:{n:02d}:00",
                    "url": url, "category": "Financial Result Updates", "unreadable": "no consolidated statement of results with text"})
    return out


def test_every_supplied_copy_gives_the_figures_checked_against_nses_scans():
    assert {(c.period, c.reads) for c in COPIES if c.reads != "balance"} == set(SUPPLIED_FIGURES)
    assert {c.period for c in COPIES if c.reads == "balance"} == set(SUPPLIED_EQUITY)
    for c in COPIES:
        pdf = provider_module.supplied_content(c.file)
        period = pd.Period(c.period, freq="Q")
        if c.reads == "balance":
            march, equity, _ = nse.read_press_release_balance(nse.page_texts(pdf), period)
            assert (equity * nse.CRORE, march * nse.CRORE) == SUPPLIED_EQUITY[c.period], c.file
        else:
            parsed = nse.parse_statement(pdf, period) if c.reads == "statement" else nse.parse_press_release_results(pdf, period)
            assert provider_module.figures(parsed) == SUPPLIED_FIGURES[(c.period, c.reads)], c.file
        assert len(PdfReader(io.BytesIO(pdf)).pages) <= 2  # only the pages read
        assert c.nse_url.startswith(ARCHIVE) and (c.nse_pages or c.period == "2017-12-31")


def test_the_statements_of_the_first_ind_as_year_give_the_quarters_of_the_year_before():
    """The quarter to June 2016 gives March 2016 and June 2015 (restated under Ind AS); the second and third quarters give September and
    December 2015: so the quarter to December 2016 has the first complete TTM. Later statements give their own quarter only."""
    def values(period):
        file = next(c.file for c in COPIES if c.period == period and c.reads == "statement")
        return nse.parse_statement(provider_module.supplied_content(file), pd.Period(period, freq="Q")).values
    june = values("2016-06-30")  # this quarter, the same quarter last year, the previous quarter
    assert june["revenue"] == [293050.0, 256680.0, 284490.0] and june["profit"] == [63170.0, 57470.0, 63410.0] and june["eps"] == [32.06, 29.17, 32.18]
    assert values("2016-09-30")["revenue"][1] == 271650.0 and values("2016-12-31")["revenue"][1] == 273640.0
    assert values("2017-03-31")["profit"] == [66080.0, 63400.0, 67780.0]  # March 2016 restated by 1 crore: the first published figure stays
    assert values("2017-06-30")["revenue"] == [295840.0]


def test_a_copy_is_used_from_the_time_of_nses_attachment_only():
    assert provider_module.supplied_entries("TCS.NS", []) == []  # NSE's attachment not checked yet: no time, not used
    index = nse_index_of_the_copies()
    entries = provider_module.supplied_entries("TCS.NS", index)
    assert len(entries) == len(COPIES)
    published = {e["url"]: e["published"] for e in index}
    assert all(e.get("supplied") for e in entries)
    assert all(e["published"] == published[e["url"]] for e in entries)


def test_a_copy_that_differs_from_the_xbrl_is_not_used(capsys):
    index = nse_index_of_the_copies() + [{"kind": "xbrl", "period": "2018-09-30", "title": "x", "published": "2018-10-15T19:08:02", "url": "x.xml", "file": "x.xml",
                                          "figures": {"eps": 20.67, "profit": 79010.0, "revenue": 368540.0, "wa_shares": 3750.0}}]
    entries = provider_module.supplied_entries("TCS.NS", index)
    assert ("2018-09-30", "statement") not in {(e["period"], e["kind"]) for e in entries}
    assert "the supplied copy TCS.NS/2018-09-30_press_release.pdf is not used (differs from the XBRL of the quarter" in capsys.readouterr().err


def test_a_balance_sheet_whose_march_equity_differs_is_not_used(monkeypatch, capsys):
    index = nse_index_of_the_copies()
    index[0]["figures"]["equity"] = 851290.0  # not the 85,128 crore of the June 2018 press release's March column
    entries = provider_module.supplied_entries("TCS.NS", index)
    assert ("2018-06-30", "press_release") not in {(e["period"], e["kind"]) for e in entries}
    assert "its equity at 2018-03-31 (851,280) is not the known 851,290" in capsys.readouterr().err


def test_the_records_of_the_copies(tmp_path):
    """A supplied statement or press release where NSE's own cannot be read: its record links to NSE's attachment, from its time; a press
    release with a later XBRL is the provisional record; the balance sheet is a supplement linking to its page in NSE's attachment."""
    index = nse_index_of_the_copies(tmp_path / "TCS.NS")
    filings = NseProvider(None, tmp_path)._filings(tmp_path / "TCS.NS", index, pd.Timestamp("2000-01-01"))
    by = {(f.title, f.supplement): f for f in filings}
    june = by[("Press release (PDF) for the quarter ended June 30, 2018", False)]
    assert june.url == ARCHIVE + "SEFinancialresults_10072018170455.zip" and not june.provisional  # no XBRL for June 2018
    assert june.note == provider_module.SUPPLIED_NOTE.format(file="TCS.NS/2018-06-30_press_release.pdf")
    balance = by[("Press release (PDF) for the quarter ended June 30, 2018", True)]
    assert balance.url == ARCHIVE + "SEFinancialresults_10072018170455.zip#page=19" and balance.note.startswith("press release; read from the copy")
    december = by[("Press release (PDF) for the quarter ended December 31, 2017", True)]
    assert december.url == ARCHIVE + "TCS_11012018172740.zip#" + provider_module.SUPPLIED_ANCHOR
    assert december.published == by[("Results statement (PDF) for the quarter ended December 31, 2017", False)].published
    assert "which NSE's attachment lacks" in december.note
    assert len(filings) == len(COPIES) + 1  # and NSE's press release of March 2018

    parsed = parse_announcement(june, "nse_indas", IN)  # the press release's P&L: no share count
    assert parsed.values == {"revenue": [342610.0], "profit": [73400.0], "eps": [19.17]}
    equity = parse_announcement(december, "nse_indas", IN)
    assert equity.values == {"equity": [794780.0]} and "the maintainer's decision" in equity.series_notes["equity"]


def test_a_press_release_with_a_later_xbrl_is_provisional(tmp_path):
    xbrl_entry = {"kind": "xbrl", "period": "2018-09-30", "title": "Ind AS XBRL of the consolidated results for the quarter ended September 30, 2018",
                  "published": "2018-10-15T19:08:02", "url": "x.xml", "file": "x.xml", "figures": {"eps": 20.66, "profit": 79010.0, "revenue": 368540.0, "wa_shares": 3750.0}}
    index = nse_index_of_the_copies(tmp_path / "TCS.NS") + [xbrl_entry]
    (tmp_path / "TCS.NS" / "x.xml").write_bytes(b"<xbrl/>")
    filings = NseProvider(None, tmp_path)._filings(tmp_path / "TCS.NS", index, pd.Timestamp("2018-10-01"))
    september = [f for f in filings if "September 30, 2018" in f.title and not f.supplement]
    assert [(f.title.split(" (")[0], f.provisional, f.correction) for f in september] == [("Press release", True, False), ("Ind AS XBRL of the consolidated results for the quarter ended September 30, 2018", False, True)]
    assert "until then those of the press release filed with NSE published" in september[1].note


def test_press_release_profit_and_loss_of_the_later_layout():
    page = """Consolidated Statement of Profit and Loss
For the Quarter ended March 31, 2021, and March 31, 2022
(In INR crore, except per share data)
Quarter ended
March 31, 2021
Quarter ended
March 31, 2022
Revenue 43,705  50,591
Total Expenditure  31,971  37,963
Profit Before Taxes & Other Income 11,734  12,628
Other income (expense), net 793  736
Profit Before Taxes 12,527  13,364
Profit After Taxes & Before Non-controlling interests 9,282  9,959
         Non-controlling interests 36  33
Net Profit 9,246  9,926
 Earnings per share in INR 24.97  26.85"""
    assert nse.read_press_release_results([page], pd.Period("2022Q1")) == {"revenue": 50591.0, "profit": 9926.0, "eps": 26.85}
    with pytest.raises(nse.StatementUnreadable, match="income - expenditure"):
        nse.read_press_release_results([page.replace("37,963", "37,936")], pd.Period("2022Q1"))
    with pytest.raises(nse.StatementUnreadable, match="has 3 figures, not 2"):  # the "Ex Adj" and "Reported" columns of September 2020
        nse.read_press_release_results([page.replace("Revenue 43,705  50,591", "Revenue 43,705  50,591  50,591")], pd.Period("2022Q1"))
