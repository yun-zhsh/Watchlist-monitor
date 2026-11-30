"""SK Hynix (000660.KS): the IR website provider (providers/skhynix.py) and the skhynix_statements layout (skhynix.py), on text fragments of the
review reports and earnings presentations, and on the excerpts saved in the repo (data/filings/000660.KS)."""

import io
import json
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DictionaryObject, NameObject, StreamObject

from valuation_monitor.config import parse_config
from valuation_monitor.filings import PARSER_VERSIONS, PRELIMINARY_KINDS, Announcement, parse_announcement
from valuation_monitor.market_calendar import KR, get_market
from valuation_monitor.providers.base import Filing
from valuation_monitor.providers.dart import DartError, DartFiling
from valuation_monitor.providers.skhynix import (
    API,
    NOTES,
    SkHynixIrProvider,
    parse_calls,
    parse_reports,
    publication,
    read_call_times,
    report_period,
)
from valuation_monitor.skhynix import deck_pages, parse_deck_texts, parse_report_texts, statement_pages

FOLDER = Path(__file__).parent.parent / "data" / "filings" / "000660.KS"
CDN = "https://cdn.example/web"


def text_pdf(pages: list[list[str]]) -> bytes:
    """A PDF whose pages show these lines of text in Helvetica (a standard font, so nothing is embedded); an empty page has no text, like a scan."""
    writer = PdfWriter()
    font = writer._add_object(DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                                NameObject("/BaseFont"): NameObject("/Helvetica")}))
    for lines in pages:
        page = writer.add_blank_page(600, 800)
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        content = StreamObject()
        ops = [f"BT /F1 8 Tf 20 {780 - 12 * i} Td ({line.replace('(', chr(92) + '(').replace(')', chr(92) + ')')}) Tj ET" for i, line in enumerate(lines)]
        content._data = "\n".join(ops).encode("latin-1")
        page[NameObject("/Contents")] = writer._add_object(content)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


# --- review and audit reports ---

HEAD = "SK hynix Inc. and Subsidiaries"
BS_2026Q2 = [
    f"{HEAD} Consolidated Interim Statements of Financial Position June 30, 2026 and December 31, 2025 (Unaudited) 3 (In millions of Korean won) "
    "Notes June 30, 2026 December 31, 2025 Assets Current assets Cash and cash equivalents 5,6 W 26,835,986 W 14,923,766",
    f"{HEAD} Consolidated Interim Statements of Financial Position, Continued June 30, 2026 and December 31, 2025 (Unaudited) 4 "
    "(In millions of Korean won) Total liabilities 86,168,986 55,440,908 Equity Equity attributable to owners of the Parent Company "
    "Capital stock 19 3,657,652 3,657,652 Total equity attributable to owners of the Parent Company 262,380,610 120,516,178 "
    "Non-controlling interests 312,618 150,573 Total equity 262,693,228 120,666,751 Total liabilities and equity W 348,862,214 W 176,107,659",
]
IS_2026Q2 = (
    f"{HEAD} Consolidated Interim Statements of Comprehensive Income Three-month and Six-month periods ended June 30, 2026 and 2025 (Unaudited) 5 "
    "(In millions of Korean won, except per share information) Period Ended June 30 2026 2025 Notes Three months Six months Three months Six months "
    "Revenue 4,21,28 W 79,318,746 W 131,895,033 W 22,231,952 W 39,871,093 Cost of sales 23,28 13,327,390 24,224,263 10,248,628 17,785,778 "
    "Profit for the period W 93,922,593 W 134,268,502 W 6,996,216 W 15,104,411 Profit attributable to: Owners of the Parent Company "
    "W 93,820,236 W 134,150,412 W 6,997,228 W 15,104,309 Non-controlling interests 102,357 118,090 (1,012) 102 Total comprehensive income "
    "attributable to: Owners of the Parent Company W 94,864,501 W 136,218,979 W 5,943,034 W 14,057,088 Earnings per share 27 Basic earnings "
    "per share (in Korean won) W 132,126 W 189,546 W 10,135 W 21,890 Diluted earnings per share (in Korean won) W 131,478 W 188,700 W 10,050 W 21,700"
)
NOTE_2026Q2 = (
    f"{HEAD} Notes to the Condensed Consolidated Interim Financial Statements June 30, 2026 and 2025 27. Earnings per Share (1) Basic earnings per "
    "share (In millions of Korean won, except for shares and per share amounts) Profit attributable to ordinary shareholders W 93,820,236 134,150,412 "
    "6,997,228 15,104,309 Weighted average number of outstanding ordinary shares1 710,083,326 707,746,374 690,395,022 690,019,799 Basic earnings per share"
)


def test_second_quarter_report_takes_the_three_month_columns():
    p = parse_report_texts("SK Hynix 2026 Q2", [*BS_2026Q2, IS_2026Q2, NOTE_2026Q2])
    assert p.period == pd.Period("2026Q2") and p.quarterly and p.currency == "KRW"
    assert p.values["revenue"] == [79_318_746, 22_231_952]  # three months this year, three months last year (not the six months)
    assert p.values["profit"] == [93_820_236, 6_997_228]  # attributable to owners, not the total comprehensive income
    assert p.values["eps"] == [132_126, 10_135]
    assert p.values["equity"] == [262_693_228 - 312_618, 120_666_751 - 150_573]  # total equity minus non-controlling interests
    assert p.values["wa_shares"] == [710.083326, 690.395022]


def test_2013_annual_report_with_net_sales_and_backslash_won_sign():
    bs = f"{HEAD} Consolidated Statements of Financial Position December 31, 2013 and 2012 (in millions of Korean won) Total equity 13,072,000 9,745,000 Non-controlling interest 4,757 4,844 Total liabilities and equity \\ 20,797,000"
    income = (
        f"{HEAD} Consolidated Statements of Comprehensive Income Years Ended December 31, 2013 and 2012 (in millions of Korean won, except per share amounts) "
        "Notes Net sales 6 \\ 14,165,102 \\ 10,162,210 Cost of sales 33 (8,864,587) (8,550,989) Profit (loss) attributable to: Equity holders of the Parent "
        "Company \\ 2,872,470 \\ (158,886) Non-controlling interest 387 91 Earnings (loss) per share Basic earnings (loss) per share \\ 4,045 \\ (233)"
    )
    p = parse_report_texts("SK Hynix 2013 Q4", [bs, income])
    assert not p.quarterly and p.values["revenue"] == [14_165_102, 10_162_210]
    assert p.values["profit"] == [2_872_470, -158_886] and p.values["eps"] == [4_045, -233]
    assert p.values["equity"] == [13_072_000 - 4_757, 9_745_000 - 4_844] and "wa_shares" not in p.values


def test_note_reference_before_the_eps_and_losses_label():
    income = (
        f"{HEAD} Consolidated Statements of Comprehensive Income For the years ended December 31, 2023 and 2022 (In millions of won, except per share "
        "information) Note 2023 2022 Revenue 4,26,33 W 32,765,719 44,621,568 Profit (loss) attributable to: Owners of the Parent Company W (9,112,428) "
        "2,229,560 Earnings (loss) per share 31 Basic earnings (losses) per share (in won) 31 W (13,244) W 3,242 Diluted earnings (loss) per share"
    )
    bs = f"{HEAD} Consolidated Statements of Financial Position December 31, 2023 and 2022 Non-controlling interests 10 20 Total equity 53,504,295 63,266,375"
    p = parse_report_texts("SK Hynix 2023 Q4", [bs, income])
    assert p.values["eps"] == [-13_244, 3_242] and p.values["profit"] == [-9_112_428, 2_229_560]


def test_report_of_another_period_or_unit_is_refused():
    with pytest.raises(ValueError, match="September 30"):
        parse_report_texts("SK Hynix 2026 Q3", [*BS_2026Q2, IS_2026Q2])
    with pytest.raises(ValueError, match="millions of KRW"):
        parse_report_texts("SK Hynix 2026 Q2", [*BS_2026Q2, IS_2026Q2.replace("In millions of Korean won", "In billions of Korean won")])


def test_statement_pages_skip_the_contents_and_the_notes():
    contents = "Contents Page Independent Auditors' Review Report 1 Condensed Consolidated Statements of Financial Position 3 Statements of Comprehensive Income 5"
    subsidiaries = f"{HEAD} Notes to the Consolidated Financial Statements 1. Major subsidiaries' summarized statements of financial position"
    equity = f"{HEAD} Consolidated Interim Statements of Changes in Equity Six-month periods ended June 30, 2026 and 2025"
    texts = ["cover", contents, *BS_2026Q2, IS_2026Q2, equity, subsidiaries, NOTE_2026Q2, "later note"]
    assert statement_pages(texts) == [2, 3, 4, 7]


# --- earnings presentations ---

DECK_2015Q1 = (
    "(Unit: KRW Billion) Q1'15 QoQ Q4'14 Q1'14 YoY Revenue 4,818 -6% 5,148 3,743 +29% Gross Profit (Loss) 2,288 -5% 2,419 1,632 +40% "
    "Net Profit (Loss) 1,295 -20% 1,624 802 +61% EPS (Won) Basic 1,780 2,235 1,130 Diluted 1,780 2,235 1,104 Shares Outstanding (Mil. shares) "
    "Basic 728 727 710 Diluted 728 727 727 Gross Margin 47% - 47% 44% +3%p Results of Operation"
)
CAPITAL_2015Q1 = (
    "Capital Structure (Unit: KRW Billion) Q1 '15 QoQ Q4 '14 Q1 '14 YoY Assets 27,393 +510 26,883 22,066 +5,327 Liabilities 8,267 -580 8,847 8,213 +54 "
    "Shareholders' Equity 19,126 +1,089 18,036 13,852 +5,273 Capital Stock 3,658 - 3,658 3,569 +89"
)
DECK_2025Q1 = (
    "'25 Q1 '24 Q4 '24 Q1 Q/Q Y/Y Revenue 17,639 19,767 12,430 -11% +42% Net Profit 8,108 8,006 1,917 +1% +323% EPS (KRW) Basic 11,756 11,611 2,788 "
    "Diluted 11,411 11,571 2,788 Shares Outstanding (Mil. Shares) Basic 690 689 688 Diluted 711 690 689 Income Statement 13 (Unit : KRW Billion)"
)


def test_presentation_of_2015_with_percentage_columns_between_the_quarters():
    p = parse_deck_texts("SK Hynix 2015 Q1", ["cover", DECK_2015Q1, CAPITAL_2015Q1])
    assert p.period == pd.Period("2015Q1") and p.quarterly
    assert p.values == {"revenue": [4_818_000], "profit": [1_295_000], "eps": [1_780], "wa_shares": [728], "equity": [19_126_000]}
    assert "non-controlling interests" in p.notes["profit"] and "non-controlling interests" in p.notes["equity"]
    assert deck_pages(["cover", DECK_2015Q1, "a chart", CAPITAL_2015Q1]) == [1, 3]


def test_presentation_since_2018_with_the_quarters_first_and_a_negative_number():
    p = parse_deck_texts("SK Hynix 2025 Q1", [DECK_2025Q1])
    assert p.values == {"revenue": [17_639_000], "profit": [8_108_000], "eps": [11_756], "wa_shares": [690]}  # no capital structure page: no equity
    loss = DECK_2025Q1.replace("Net Profit 8,108 8,006", "Net Profit -118 8,006").replace("Basic 11,756 11,611", "Basic -173 11,611")
    p = parse_deck_texts("SK Hynix 2025 Q1", [loss])
    assert p.values["profit"] == [-118_000] and p.values["eps"] == [-173]


def test_presentation_of_another_quarter_or_layout_is_refused():
    with pytest.raises(ValueError, match="not for 2025 Q2"):
        parse_deck_texts("SK Hynix 2025 Q2", [DECK_2025Q1])
    with pytest.raises(ValueError, match="column names"):
        parse_deck_texts("SK Hynix 2025 Q1", [DECK_2025Q1.replace("'25 Q1 '24 Q4 '24 Q1", "FY25 FY24")])


# --- the IR website boards and the publication time ---


def earnings_board(*entries):
    return {"filePath": CDN, "list": [
        {"title": f"SK hynix FY{y} Q{q} Earnings Results", "eventDate": when, "fileName1": f"{q}Q{y % 100}_Earnings Presentation_ENG.pdf",
         "fileUrl1": f"/attach/deck{y}{q}.pdf", "fileName2": "call.mp3", "fileUrl2": "/attach/call.mp3"} for y, q, when in entries]}


def reports_board(*files):
    by_year = {}
    for year, name, path in files:
        by_year.setdefault(year, []).append((name, path))
    return {"filePath": CDN, "list": [
        {"title": f"{year} Audit(Review) Report", **{k: v for i, (n, p) in enumerate(fs, 1) for k, v in ((f"fileName{i}", n), (f"fileUrl{i}", p))}}
        for year, fs in by_year.items()]}


def test_earnings_board_call_dates_and_times():
    calls = parse_calls(earnings_board((2026, 3, "Oct 28, 2026/ 9:00 AM KST"), (2024, 2, "Jul 25, 2024 / 9:00 AM KST"), (2022, 4, "Feb 1, 2023")))
    assert calls[(2026, 3)] == {"date": pd.Timestamp("2026-10-28"), "time": "09:00", "presentation": CDN + "/attach/deck20263.pdf"}
    assert calls[(2024, 2)]["time"] == "09:00" and calls[(2022, 4)] == {"date": pd.Timestamp("2023-02-01"), "time": None, "presentation": CDN + "/attach/deck20224.pdf"}


@pytest.mark.parametrize(
    "name, quarter",
    [
        ("SK hynix Inc._2026_2Q_Consolidated_vf.pdf", 2),
        ("SK hynix Inc._2025_4Q_Consolidated_Final_Clean.pdf", 4),
        ("SK hynix Inc._2025_4Q_Separate_Final_Clean.pdf", None),
        ("SK hynix Inc._FY24 Audit Report_Consolidated .PDF", 4),
        ("SKhynix2020_Consolidate_Audit_Report_en.pdf", 4),
        ("SKhynix2019_Non-Consolidate_Audit_Report_en.pdf", None),
        ("SKhynix2021_1Q_Quarterly_Review_En.pdf", 1),
        ("SK hynix_2019 3Q_Consolidated.PDF", 3),
        ("SKhynix2019_1Q_Quarterly_Review_en.pdf.pdf", 1),
    ],
)
def test_report_file_names(name, quarter):
    assert report_period(name, 2020) == quarter


def test_reports_board_keeps_the_consolidated_reports():
    found = parse_reports(reports_board((2025, "SK hynix Inc._2025_4Q_Consolidated.pdf", "/attach/a.pdf"), (2025, "SK hynix Inc._2025_4Q_Separate.pdf", "/attach/b.pdf"),
                                        (2025, "SK hynix_2025_1Q_Consolidated.pdf", "/attach/c.pdf")))
    assert found == {(2025, 4): CDN + "/attach/a.pdf", (2025, 1): CDN + "/attach/c.pdf"}


def test_publication_time_from_the_website_the_list_or_the_close():
    call = {"date": pd.Timestamp("2026-10-28"), "time": "09:00", "presentation": None}
    assert publication(call, None) == (pd.Timestamp("2026-10-28 09:00"), NOTES["website"])
    dated = {"date": pd.Timestamp("2020-01-31"), "time": None, "presentation": None}
    when, note = publication(dated, None)
    assert when == pd.Timestamp("2020-01-31 15:30") and "next trading day" in note
    assert KR.available_date(when) == pd.Timestamp("2020-02-01")  # at the close: the next day (the next trading day once prices are known)
    when, note = publication(dated, (pd.Timestamp("2020-01-31 08:00"), "FactSet"))
    assert when == pd.Timestamp("2020-01-31 08:00") and note.startswith("the time of the earnings conference call from a FactSet event calendar")
    assert publication(dated, (pd.Timestamp("2020-01-30 16:00"), "FactSet"))[0] == pd.Timestamp("2020-01-31 15:30")  # another day: ignored


def test_call_times_list(tmp_path):
    path = tmp_path / "times.csv"
    path.write_text("fiscal_year,quarter,date,time,time_zone,source\n", encoding="utf-8")
    assert read_call_times(path) == {}
    path.write_text("fiscal_year,quarter,date,time,time_zone,source\n2019,4,2020-01-31,16:00,Asia/Seoul,FactSet\n2019,3,2019-10-23,20:00,America/New_York,FactSet\n", encoding="utf-8")
    assert read_call_times(path) == {(2019, 4): (pd.Timestamp("2020-01-31 16:00"), "FactSet"), (2019, 3): (pd.Timestamp("2019-10-24 09:00"), "FactSet")}
    assert read_call_times(tmp_path / "missing.csv") == {}
    path.write_text("year,quarter,date,time,time_zone,source\n2019,4,2020-01-31,16:00,Asia/Seoul,FactSet\n", encoding="utf-8")
    with pytest.raises(ValueError, match="columns"):
        read_call_times(path)


def test_the_shipped_call_times_list_covers_the_quarters_without_a_time_on_the_website():
    times = read_call_times()
    assert set(times) >= {(y, q) for y in range(2014, 2023) for q in range(1, 5)} | {(2013, 4)}
    assert times[(2014, 4)] == (pd.Timestamp("2015-01-28 15:30"), "FactSet") and times[(2017, 3)] == (pd.Timestamp("2017-10-26 13:00"), "FactSet")
    assert KR.available_date(times[(2014, 4)][0]) == pd.Timestamp("2015-01-29")  # at or after the close: the next day
    assert all(t.hour == 9 for p, (t, _) in times.items() if p not in ((2014, 4), (2017, 3)))


# --- the provider, with a fake website ---

def report_pdf(year: int, quarter: int, eps: str = "W 2,000 W 1,000") -> bytes:
    end = {1: "March 31", 2: "June 30", 3: "September 30", 4: "December 31"}[quarter]
    columns = "W 9,000,000 W 8,000,000" if quarter in (1, 4) else "W 9,000,000 W 17,000,000 W 8,000,000 W 15,000,000"
    eps_columns = eps if quarter in (1, 4) else "W 2,000 W 4,000 W 1,000 W 2,000"
    profit = "W 1,400,000 W 700,000" if quarter in (1, 4) else "W 1,400,000 W 2,800,000 W 700,000 W 1,400,000"
    shares = "700,000,000 700,000,000" if quarter in (1, 4) else "700,000,000 700,000,000 700,000,000 700,000,000"
    return text_pdf([
        [f"{HEAD}", "Condensed Consolidated Interim Financial Statements"],
        [f"{HEAD} Consolidated Interim Statements of Financial Position", f"{end}, {year} and December 31, {year - 1}", "Non-controlling interests 100 90",
         "Total equity 50,000,100 40,000,090"],
        [f"{HEAD} Consolidated Interim Statements of Comprehensive Income", f"Periods ended {end}, {year} and {year - 1}",
         "(In millions of Korean won, except per share information)", f"Revenue 4,21 {columns}", f"Profit attributable to: Owners of the Parent Company {profit}",
         f"Basic earnings per share (in Korean won) {eps_columns}"],
        [f"{HEAD} Consolidated Interim Statements of Changes in Equity"],
        [f"{HEAD} Notes to the Condensed Consolidated Interim Financial Statements", "27. Earnings per Share",
         f"Weighted average number of outstanding ordinary shares1 {shares}"],
        ["Another note"] * 3,
    ])


def deck_pdf(year: int, quarter: int) -> bytes:
    this, prev, last = (pd.Period(year=year, quarter=quarter, freq="Q") - k for k in (0, 1, 4))
    label = lambda p: f"'{p.year % 100:02d} Q{p.quarter}"  # noqa: E731
    return text_pdf([
        ["Earnings Results"],
        [f"(Unit : KRW Billion) {label(this)} {label(prev)} {label(last)} Q/Q Y/Y", "Revenue 9,500 9,000 8,000 +6% +19%", "Net Profit 1,450 1,400 700 +4% +107%",
         "EPS (KRW) Basic 2,070 2,000 1,000 Diluted 2,060 1,990 990", "Shares Outstanding (Mil. Shares) Basic 700 700 700 Diluted 701 701 701"],
        ["Capital Structure (Unit : KRW Billion)", "Shareholders' Equity 51,000 50,000 40,000"],
    ])


class FakeHttp:
    def __init__(self, calls, reports, files, broken=()):
        self.boards = {105: earnings_board(*calls), 101: reports_board(*reports)}
        self.files = files
        self.broken = set(broken)
        self.requests = []

    def get_bytes(self, url, params=None, **kwargs):
        if url == API:
            return json.dumps(self.boards[params["bcode"]]).encode()
        self.requests.append(url)
        if url in self.broken:
            raise ConnectionError(f"cannot download {url}")
        return self.files[url]


CALLS = [(2026, 1, "Apr 23, 2026/ 9:00 AM KST"), (2026, 2, "Jul 29, 2026/ 9:00 AM KST"), (2026, 3, "Oct 28, 2026/ 9:00 AM KST")]
SINCE = datetime(2014, 1, 1)


class FakeDart:
    """DART with the key: the filing of the Korean statements of each quarter that is filed already."""

    def __init__(self, filed=None, error=None):
        self.filed = dict(filed or {})
        self.error = error
        self.asked = []

    def exact_filing(self, corp_code, year, quarter, today=None):
        self.asked.append((year, quarter))
        if self.error is not None:
            raise self.error
        when = self.filed.get((year, quarter))
        return None if when is None else DartFiling(f"{year}0{quarter}15001234", "quarterly report", pd.Timestamp(when), True)


DART_TIMES = {(2026, 1): "2026-05-15 16:14", (2026, 2): "2026-08-14 16:54", (2026, 3): "2026-11-16 16:20"}
REPORTS_2026 = [(2026, "SK hynix_2026_1Q_Consolidated_Final.pdf", "/attach/r1.pdf"), (2026, "SK hynix Inc._2026_2Q_Consolidated_vf.pdf", "/attach/r2.pdf")]


def files_2026():
    return {CDN + "/attach/r1.pdf": report_pdf(2026, 1), CDN + "/attach/r2.pdf": report_pdf(2026, 2), **{CDN + f"/attach/deck2026{q}.pdf": deck_pdf(2026, q) for q in (1, 2, 3)}}


def test_provider_saves_each_presentation_and_the_reports_count_from_their_dart_filing(tmp_path):
    files = files_2026()
    http, dart = FakeHttp(CALLS, REPORTS_2026, files), FakeDart({k: v for k, v in DART_TIMES.items() if k != (2026, 3)})
    provider = SkHynixIrProvider(http, tmp_path, tmp_path / "no-list.csv", dart=dart)
    provider.now = lambda: pd.Timestamp("2026-11-10")
    found = provider.results_announcements("000660.KS", SINCE)
    assert [(f.title, f.published, f.provisional, f.correction) for f in found] == [
        ("SK Hynix 2026 Q1 earnings presentation", pd.Timestamp("2026-04-23 09:00"), True, False),
        ("SK Hynix 2026 Q1 consolidated financial statements", pd.Timestamp("2026-05-15 16:14"), False, True),
        ("SK Hynix 2026 Q2 earnings presentation", pd.Timestamp("2026-07-29 09:00"), True, False),
        ("SK Hynix 2026 Q2 consolidated financial statements", pd.Timestamp("2026-08-14 16:54"), False, True),
        ("SK Hynix 2026 Q3 earnings presentation", pd.Timestamp("2026-10-28 09:00"), True, False),
    ]
    assert found[0].note == NOTES["website"] + "; its figures are replaced by those of the report, from the filing of its Korean statements on DART 2026-05-15 16:14 (Korea time)"
    assert found[4].note == NOTES["website"]  # no report yet
    assert found[1].note.startswith("the exact figures count from the filing of the Korean quarterly report on DART (2026-05-15 16:14 Korea time")
    assert "review or audit report" in found[1].note and "until then those of the earnings presentation published 2026-04-23 09:00" in found[1].note
    folder = tmp_path / "000660.KS"
    assert sorted(p.name for p in folder.iterdir()) == [
        "2026Q1_presentation.pdf", "2026Q1_report.pdf", "2026Q2_presentation.pdf", "2026Q2_report.pdf", "2026Q3_presentation.pdf", "index.json"]
    assert len(PdfReader(folder / "2026Q2_report.pdf").pages) == 3  # the statements and the EPS note page only
    index = json.loads((folder / "index.json").read_text(encoding="utf-8"))
    assert [(e["year"], e["quarter"], e["kind"], e.get("provisional")) for e in index] == [
        (2026, 1, "presentation", False), (2026, 1, "report", None), (2026, 2, "presentation", False), (2026, 2, "report", None), (2026, 3, "presentation", True)]
    assert index[1]["dart"] == {"rcept_no": "20260115001234", "filed": "2026-05-15T16:14:00", "timed": True, "kind": "quarterly report", "note": found[1].note.split("; ")[0]}
    q2 = parse_announcement(found[3], "skhynix_statements", get_market("KR"))
    assert q2.values["revenue"] == [9_000_000, 8_000_000] and q2.values["wa_shares"] == [700.0, 700.0] and q2.correction
    q3 = parse_announcement(found[4], "skhynix_statements", get_market("KR"))
    assert q3.provisional and q3.values["equity"] == [51_000_000] and "non-controlling" in q3.series_notes["profit"]
    assert provider.release_info("000660.KS") == {}  # every report counts from its own time
    # the Q3 report is on the website before its Korean statements are on DART: the presentation stays in use, the report is not saved yet
    http.boards[101] = reports_board(*REPORTS_2026, (2026, "SK hynix Inc._2026_3Q_Consolidated.pdf", "/attach/r3.pdf"))
    files[CDN + "/attach/r3.pdf"] = report_pdf(2026, 3)
    http.requests.clear()
    assert provider.results_announcements("000660.KS", SINCE)[-1].title == "SK Hynix 2026 Q3 earnings presentation"
    assert http.requests == [] and dart.asked[-1] == (2026, 3)
    # filed on DART: the report is saved and counts from then; the presentation is kept; the saved documents are not downloaded again
    dart.filed[(2026, 3)] = DART_TIMES[(2026, 3)]
    found = provider.results_announcements("000660.KS", SINCE)
    assert [(f.title, f.published, f.provisional) for f in found][-2:] == [
        ("SK Hynix 2026 Q3 earnings presentation", pd.Timestamp("2026-10-28 09:00"), True),
        ("SK Hynix 2026 Q3 consolidated financial statements", pd.Timestamp("2026-11-16 16:20"), False),
    ]
    assert http.requests == [CDN + "/attach/r3.pdf"] and (folder / "2026Q3_presentation.pdf").exists()


def test_without_the_dart_key_the_report_keeps_the_call_time_until_a_run_with_the_key(tmp_path, capsys):
    http = FakeHttp(CALLS[:2], REPORTS_2026, files_2026())
    provider = SkHynixIrProvider(http, tmp_path, tmp_path / "no-list.csv")
    found = provider.results_announcements("000660.KS", SINCE)
    assert [(f.title, f.published, f.provisional, f.correction) for f in found] == [
        ("SK Hynix 2026 Q1 consolidated financial statements", pd.Timestamp("2026-04-23 09:00"), False, False),
        ("SK Hynix 2026 Q2 consolidated financial statements", pd.Timestamp("2026-07-29 09:00"), False, False),
    ]
    assert "keep the time of the call for now" in found[0].note
    err = capsys.readouterr().err
    assert "WARNING 000660.KS: no DART API key (DART_API_KEY is not set)" in err and "2026Q1, 2026Q2" in err and "ERROR" not in err
    release = provider.release_info("000660.KS")[CDN + "/attach/r2.pdf"]
    assert release.first_published == pd.Timestamp("2026-07-29 09:00") and release.first_url == CDN + "/attach/deck20262.pdf"
    # an update with the key looks the filing times up: the reports then count from them, and nothing is downloaded again
    http.requests.clear()
    keyed = SkHynixIrProvider(http, tmp_path, tmp_path / "no-list.csv", dart=FakeDart(DART_TIMES))
    found = keyed.results_announcements("000660.KS", SINCE)
    assert [(f.published, f.provisional, f.correction) for f in found] == [
        (pd.Timestamp("2026-04-23 09:00"), True, False), (pd.Timestamp("2026-05-15 16:14"), False, True),
        (pd.Timestamp("2026-07-29 09:00"), True, False), (pd.Timestamp("2026-08-14 16:54"), False, True),
    ]
    assert http.requests == [] and "WARNING" not in capsys.readouterr().err


def test_a_dart_failure_is_one_error_and_the_rest_is_fetched(tmp_path, capsys):
    dart = FakeDart(error=DartError("the OpenDART filing list failed (HTTPError, HTTP 500)", 500))
    provider = SkHynixIrProvider(FakeHttp(CALLS, REPORTS_2026, files_2026()), tmp_path, tmp_path / "no-list.csv", dart=dart)
    provider.now = lambda: pd.Timestamp("2026-11-10")
    found = provider.results_announcements("000660.KS", SINCE)
    assert [(f.title, f.provisional) for f in found] == [(f"SK Hynix 2026 Q{q} earnings presentation", True) for q in (1, 2, 3)]
    err = capsys.readouterr().err
    assert err.count("ERROR") == 1 and "ERROR 000660.KS: 2026Q1 DART filing time cannot be looked up" in err and dart.asked == [(2026, 1)]
    # the next update asks again and saves the reports
    dart.error, dart.filed = None, DART_TIMES
    assert [f.correction for f in provider.results_announcements("000660.KS", SINCE)] == [False, True, False, True, False]


def test_a_report_not_filed_on_dart_long_after_the_quarter_keeps_the_call_time(tmp_path, capsys):
    provider = SkHynixIrProvider(FakeHttp(CALLS[:1], REPORTS_2026[:1], files_2026()), tmp_path, tmp_path / "no-list.csv", dart=FakeDart())
    provider.now = lambda: pd.Timestamp("2026-05-01")
    assert [f.title for f in provider.results_announcements("000660.KS", SINCE)] == ["SK Hynix 2026 Q1 earnings presentation"]
    assert "not on DART yet" in capsys.readouterr().err
    provider.now = lambda: pd.Timestamp("2026-12-01")
    found = provider.results_announcements("000660.KS", SINCE)
    assert [(f.title, f.published) for f in found] == [("SK Hynix 2026 Q1 consolidated financial statements", pd.Timestamp("2026-04-23 09:00"))]
    assert "WARNING 000660.KS: no DART filing of the 2026Q1 statements was found" in capsys.readouterr().err


def test_a_presentation_the_parser_cannot_read_leaves_the_report_at_the_call_time(tmp_path, capsys):
    calls = [(2015, 4, "Jan 26, 2016")]
    files = {CDN + "/attach/r4.pdf": report_pdf(2015, 4), CDN + "/attach/deck20154.pdf": text_pdf([["KRW Billion EPS (KRW) 1,000 Revenue 1"]])}
    reports = [(2015, "SKhynix2015_Consolidate_Audit_Report_en.pdf", "/attach/r4.pdf")]
    folder = tmp_path / "000660.KS"
    folder.mkdir()
    entry = {"year": 2015, "quarter": 4, "published": "2016-01-26T15:30:00", "time_note": NOTES["date"], "presentation": CDN + "/attach/deck20154.pdf",
             "kind": "report", "url": CDN + "/attach/r4.pdf", "file": "2015Q4_report.pdf"}
    (folder / "index.json").write_text(json.dumps([entry]), encoding="utf-8")
    (folder / "2015Q4_report.pdf").write_bytes(files[CDN + "/attach/r4.pdf"])
    dart = FakeDart({(2015, 4): "2016-02-23 15:30"})
    http = FakeHttp(calls, reports, files)
    provider = SkHynixIrProvider(http, tmp_path, tmp_path / "no-list.csv", dart=dart)
    found = provider.results_announcements("000660.KS", SINCE)
    assert [(f.title, f.published, f.correction) for f in found] == [("SK Hynix 2015 Q4 consolidated financial statements", pd.Timestamp("2016-01-26 15:30"), False)]
    assert "in a layout the program does not read" in found[0].note and "cannot be read" in capsys.readouterr().err
    index = json.loads((folder / "index.json").read_text(encoding="utf-8"))
    assert index == [{**entry, "presentation_unreadable": True}] and dart.asked == []
    http.requests.clear()
    provider.results_announcements("000660.KS", SINCE)
    assert http.requests == []  # not tried again
    # the same quarter fetched from scratch: the report is saved all the same, and that is not an error
    fresh = SkHynixIrProvider(FakeHttp(calls, reports, files), tmp_path / "fresh", tmp_path / "no-list.csv", dart=dart)
    assert [(f.title, f.published) for f in fresh.results_announcements("000660.KS", SINCE)] == [("SK Hynix 2015 Q4 consolidated financial statements", pd.Timestamp("2016-01-26 15:30"))]
    assert "ERROR" not in capsys.readouterr().err
    assert json.loads((tmp_path / "fresh" / "000660.KS" / "index.json").read_text(encoding="utf-8"))[0]["presentation_unreadable"]


def test_a_failing_document_is_an_error_for_its_quarter_only(tmp_path, capsys):
    files = files_2026()
    provider = SkHynixIrProvider(FakeHttp(CALLS, REPORTS_2026, files, broken=[CDN + "/attach/r1.pdf"]), tmp_path, tmp_path / "no-list.csv", dart=FakeDart(DART_TIMES))
    found = provider.results_announcements("000660.KS", SINCE)
    assert [(f.title.split(" ")[2:4], f.correction) for f in found] == [
        (["2026", "Q1"], False), (["2026", "Q2"], False), (["2026", "Q2"], True), (["2026", "Q3"], False)]
    err = capsys.readouterr().err
    assert "ERROR 000660.KS: 2026Q1 report cannot be read" in err and err.count("ERROR") == 1
    index = json.loads((tmp_path / "000660.KS" / "index.json").read_text(encoding="utf-8"))
    assert [(e["year"], e["quarter"], e["kind"]) for e in index] == [(2026, 1, "presentation"), (2026, 2, "presentation"), (2026, 2, "report"), (2026, 3, "presentation")]
    # a report whose text cannot be parsed is not saved either (nothing would read it later), and is tried again on the next update
    files[CDN + "/attach/r1.pdf"] = report_pdf(2026, 1, eps="W 2,000")
    provider = SkHynixIrProvider(FakeHttp(CALLS, REPORTS_2026, files), tmp_path, tmp_path / "no-list.csv", dart=FakeDart(DART_TIMES))
    assert len(provider.results_announcements("000660.KS", SINCE)) == 4 and "ERROR 000660.KS: 2026Q1 report" in capsys.readouterr().err
    files[CDN + "/attach/r1.pdf"] = report_pdf(2026, 1)
    assert len(provider.results_announcements("000660.KS", SINCE)) == 5
    # a presentation that cannot be downloaded: the report of its quarter waits for it
    other = tmp_path / "other"
    provider = SkHynixIrProvider(FakeHttp(CALLS[:1], REPORTS_2026[:1], files, broken=[CDN + "/attach/deck20261.pdf"]), other, tmp_path / "no-list.csv", dart=FakeDart(DART_TIMES))
    with pytest.raises(RuntimeError, match="no SK Hynix filing is available"):
        provider.results_announcements("000660.KS", SINCE)
    assert "ERROR 000660.KS: 2026Q1 presentation cannot be read" in capsys.readouterr().err


def test_saved_quarters_are_used_when_the_website_cannot_be_reached(tmp_path):
    files = {CDN + "/attach/deck20263.pdf": deck_pdf(2026, 3)}
    SkHynixIrProvider(FakeHttp(CALLS[2:], [], files), tmp_path, tmp_path / "no-list.csv").results_announcements("000660.KS", SINCE)

    class Down:
        def get_bytes(self, url, **kwargs):
            raise ConnectionError("offline")

    assert len(SkHynixIrProvider(Down(), tmp_path).results_announcements("000660.KS", SINCE)) == 1
    with pytest.raises(ConnectionError):
        SkHynixIrProvider(Down(), tmp_path / "empty").results_announcements("000660.KS", SINCE)


def test_scanned_report_keeps_the_presentation_for_good(tmp_path):
    calls = [(2019, 1, "Apr 25, 2019")]
    scanned = text_pdf([[], []])
    files = {CDN + "/attach/r.pdf": scanned, CDN + "/attach/deck20191.pdf": deck_pdf(2019, 1)}
    # first only the presentation (provisional), then the report comes out as a scan: the presentation stays, no longer provisional
    http = FakeHttp(calls, [], files)
    provider = SkHynixIrProvider(http, tmp_path, tmp_path / "no-list.csv")
    assert [f.provisional for f in provider.results_announcements("000660.KS", SINCE)] == [True]
    http.boards[101] = reports_board((2019, "SKhynix2019_1Q_Quarterly_Review_en.pdf", "/attach/r.pdf"))
    found = provider.results_announcements("000660.KS", SINCE)
    assert [(f.title, f.provisional, f.published) for f in found] == [("SK Hynix 2019 Q1 earnings presentation", False, pd.Timestamp("2019-04-25 15:30"))]
    assert "scanned image" in found[0].note and "next trading day" in found[0].note
    # straight from a scan in a fresh folder
    fresh = SkHynixIrProvider(FakeHttp(calls, [(2019, "SKhynix2019_1Q_Quarterly_Review_en.pdf", "/attach/r.pdf")], files), tmp_path / "fresh", tmp_path / "no-list.csv")
    assert [(f.title, f.provisional) for f in fresh.results_announcements("000660.KS", SINCE)] == [("SK Hynix 2019 Q1 earnings presentation", False)]


def test_a_call_time_listed_later_changes_the_saved_publication_time(tmp_path):
    calls = [(2019, 1, "Apr 25, 2019")]
    files = {CDN + "/attach/deck20191.pdf": deck_pdf(2019, 1)}
    times = tmp_path / "times.csv"
    provider = SkHynixIrProvider(FakeHttp(calls, [], files), tmp_path, times)
    assert provider.results_announcements("000660.KS", SINCE)[0].published == pd.Timestamp("2019-04-25 15:30")
    times.write_text("fiscal_year,quarter,date,time,time_zone,source\n2019,1,2019-04-25,08:00,Asia/Seoul,FactSet\n", encoding="utf-8")
    found = provider.results_announcements("000660.KS", SINCE)
    assert found[0].published == pd.Timestamp("2019-04-25 08:00") and found[0].note.startswith("the time of the earnings conference call from a FactSet")


def test_store_parses_again_a_filing_whose_publication_time_changed(tmp_path):
    from valuation_monitor.store import EarningsStore

    store = EarningsStore(tmp_path)
    deck = Filing("SK Hynix 2019 Q1 earnings presentation", pd.Timestamp("2019-04-25 15:30"), CDN + "/attach/deck20191.pdf", deck_pdf(2019, 1), provisional=True)
    splits = pd.Series(dtype=float)
    first = store.load("000660.KS", [deck], splits, fmt="skhynix_statements", market=KR)
    assert first.announcements[0].published == pd.Timestamp("2019-04-25 15:30") and first.announcements[0].provisional
    deck.published, deck.provisional = pd.Timestamp("2019-04-25 08:00"), False
    again = store.load("000660.KS", [deck], splits, fmt="skhynix_statements", market=KR)
    assert again.announcements[0].published == pd.Timestamp("2019-04-25 08:00") and not again.announcements[0].provisional
    assert not any("provisional" in d or "presentation (before" in d for d in again.discrepancies())


def test_provisional_note_names_the_presentation(tmp_path):
    from valuation_monitor.store import EarningsStore

    deck = Filing("SK Hynix 2019 Q1 earnings presentation", pd.Timestamp("2019-04-25 15:30"), CDN + "/attach/deck20191.pdf", deck_pdf(2019, 1), provisional=True)
    history = EarningsStore(tmp_path).load("000660.KS", [deck], pd.Series(dtype=float), fmt="skhynix_statements", market=KR)
    assert any(d.startswith("The 2019Q1 data comes from the earnings presentation") for d in history.discrepancies())


def test_config_and_source():
    stock = parse_config({"stocks": [{"symbol": "000660.KS", "name": "SK Hynix", "filing_format": "skhynix_statements", "metrics": ["pe", "ps", "pb"]}]}).stocks[0]
    assert (stock.market, stock.filing_format) == ("KR", "skhynix_statements")
    assert stock.filing_source.startswith("SK Hynix IR website") and PARSER_VERSIONS["skhynix_statements"] == 3
    assert parse_config({"stocks": [{"symbol": "005930.KS", "name": "Samsung Electronics"}]}).stocks[0].filing_source.startswith("Samsung")
    with pytest.raises(ValueError, match="does not match market"):
        parse_config({"stocks": [{"symbol": "2395.TW", "filing_format": "skhynix_statements"}]})


# --- the saved excerpts (data/filings/000660.KS) ---

saved = pytest.mark.skipif(not (FOLDER / "index.json").exists(), reason="no saved SK Hynix filings")


@saved
def test_every_saved_filing_parses_and_its_shares_match_profit_over_eps():
    from valuation_monitor.providers.skhynix import lacks_equity_page

    index = json.loads((FOLDER / "index.json").read_text(encoding="utf-8"))
    assert index and all((FOLDER / e["file"]).exists() for e in index)
    reports = {(e["year"], e["quarter"]): e for e in index if e["kind"] == "report"}
    without_equity = []
    for e in index:
        filing = Filing(f"SK Hynix {e['year']} Q{e['quarter']} " + ("earnings presentation" if e["kind"] == "presentation" else "consolidated financial statements"),
                        pd.Timestamp(e["published"]), e["url"], (FOLDER / e["file"]).read_bytes(), provisional=bool(e.get("provisional")))
        previous = reports.get((e["year"] - 1, 4) if e["quarter"] == 1 else (e["year"], e["quarter"] - 1))
        if e["kind"] == "presentation" and previous:  # as the provider attaches it (the equity estimate of a presentation without equity)
            filing.attachments = {"previous_report": (FOLDER / previous["file"]).read_bytes()}
        a: Announcement = parse_announcement(filing, "skhynix_statements", KR)
        assert a.period == pd.Period(year=e["year"], quarter=e["quarter"], freq="Q")
        implied = a.values["profit"][0] / a.values["eps"][0]
        # reports within 1%; presentations within 2%: rounded to billions, and their net profit includes non-controlling interests while EPS does
        # not (2023 Q4: a loss of 1,379 billion, EPS -1,972, so 699 million shares against 688)
        assert abs(a.values["wa_shares"][0] / implied - 1) < (0.02 if e["kind"] == "presentation" else 0.01), (e["year"], e["quarter"], implied)
        if "equity" not in a.values:
            # only a presentation excerpt saved before the statement of cash flows was kept (2022 Q4), until the next update downloads it again
            assert e["kind"] == "presentation" and lacks_equity_page(FOLDER / e["file"]) and not e.get("no_equity_page"), (e["year"], e["quarter"])
            without_equity.append((e["year"], e["quarter"]))
            continue
        assert a.values["equity"][0] > 0
    assert without_equity in ([], [(2022, 4)])


@saved
def test_saved_scanned_quarters_come_from_the_presentations():
    index = json.loads((FOLDER / "index.json").read_text(encoding="utf-8"))
    permanent = {(e["year"], e["quarter"]) for e in index if e["kind"] == "presentation" and not e.get("provisional")}
    assert {(2015, 1), (2016, 3), (2016, 4), (2017, 1), (2017, 2), (2018, 1), (2019, 1)} <= permanent


# --- the presentation and the report in the history (filings.build_history) ---


def hynix(period, published, quarterly, values, provisional=False, correction=False, basis=""):
    return Announcement(pd.Period(period, freq="Q"), pd.Timestamp(published), f"https://cdn.example/{period}-{published[:10]}", "KRW", quarterly, values, "KR",
                        provisional, basis, correction=correction)


def test_a_fourth_quarter_report_after_its_presentation_counts_from_its_own_time():
    from valuation_monitor.filings import build_history

    quarter = lambda p, d, eps, eq: hynix(p, d, True, {"revenue": [100.0, 90.0], "profit": [7.0, 6.0], "eps": [10.0, 9.0], "wa_shares": [0.7, 0.7], "equity": [eq, 800.0]})  # noqa: E731
    parsed = [
        quarter("2022Q1", "2022-04-27 09:00", 10.0, 900.0), quarter("2022Q2", "2022-07-27 09:00", 10.0, 950.0), quarter("2022Q3", "2022-10-26 09:00", 10.0, 1000.0),
        # the presentation: the quarter's own figures, no equity
        hynix("2022Q4", "2023-02-01 09:00", True, {"revenue": [101.0], "profit": [7.1], "eps": [10.2], "wa_shares": [0.7]}, provisional=True),
        # the audit report from the DART filing time: the full year, with the full-year shares
        hynix("2022Q4", "2023-03-10 17:34", False, {"revenue": [400.0, 360.0], "profit": [28.4, 24.0], "eps": [40.6, 36.0], "wa_shares": [0.7, 0.7], "equity": [1100.0, 800.0]},
              correction=True, basis="full year"),
    ]
    history = build_history(parsed, preliminary_kind=PRELIMINARY_KINDS["skhynix_statements"])
    rows = history.ttm.set_index("published")
    early, exact = rows.loc["2023-02-01 09:00"], rows.loc["2023-03-10 17:34"]
    assert early["eps_ttm"] == 40.2 and pd.isna(early["equity"])  # no equity until the report (but see test_the_one_exception_...)
    assert exact["eps_ttm"] == 40.6 and exact["equity"] == 1100.0 and exact["available_date"] == pd.Timestamp("2023-03-11")
    early_detail = next(d for d in history.ttm_detail if d["published"] == "2023-02-01 09:00")
    assert early_detail["provisional"]
    exact_detail = next(d for d in history.ttm_detail if d["published"] == "2023-03-10 17:34")
    assert not exact_detail["provisional"] and exact_detail["shares_basis"] == "full year" and exact_detail["shares_source"] == "derived"
    q4 = history.quarters["eps"][pd.Period("2022Q4", freq="Q")]
    assert q4.value == pytest.approx(10.6) and q4.note == "from the report published 2023-03-10 17:34; first published as 10.2 (earnings presentation)"
    assert q4.in_use(pd.Timestamp("2023-03-10")).value == 10.2


def test_a_report_published_after_a_later_quarter_of_its_year_is_refused():
    """Never the case with the DART filing times (every Korean report is filed before the next call); kept as an error rather than guessed."""
    from valuation_monitor.filings import build_history

    values = {"revenue": [100.0, 90.0], "profit": [7.0, 6.0], "eps": [10.0, 9.0], "equity": [900.0, 800.0]}
    parsed = [
        hynix("2024Q1", "2024-04-25 09:00", True, values, provisional=True),
        hynix("2024Q2", "2024-07-25 09:00", True, values),
        hynix("2024Q1", "2024-08-08 16:00", True, {**values, "eps": [10.5, 9.0]}, correction=True),
    ]
    with pytest.raises(ValueError, match="a correction published after a later quarter of the same fiscal year is not supported"):
        build_history(parsed, preliminary_kind=PRELIMINARY_KINDS["skhynix_statements"])


def test_the_report_after_its_presentation_still_cross_checks_the_prior_year():
    """The report counts from its own time as a correction of the presentation, and its prior-year column is still compared with the figure published a
    year earlier (SK Hynix's restatements: 2020Q1 profit 648,154 first published, 632,890 restated), as for a filing of its own."""
    from valuation_monitor.filings import build_history

    def pair(period, call, filed, profit, prior):
        own = {"revenue": [100.0], "profit": [profit], "eps": [profit / 0.7]}
        exact = {"revenue": [100.0, 90.0], "profit": [profit, prior], "eps": [profit / 0.7, prior / 0.7], "equity": [900.0, 800.0]}
        return [hynix(period, call, True, own, provisional=True), hynix(period, filed, True, exact, correction=True)]

    parsed = [*pair("2020Q1", "2020-04-23 09:00", "2020-05-15 17:05", 648.154, 1.0), *pair("2021Q1", "2021-04-28 09:00", "2021-05-17 14:48", 700.0, 632.890)]
    history = build_history(parsed, preliminary_kind=PRELIMINARY_KINDS["skhynix_statements"])
    q = history.quarters["profit"][pd.Period("2020Q1", freq="Q")]
    assert [o.value for o in q.observations] == [648.154, 632.890]  # the presentation (the report repeats it: no new value), the next year's report
    assert any(d.startswith("Net profit attributable to owners 2020Q1 differs between filings") for d in history.discrepancies())
    assert pd.Period("2019Q1", freq="Q") in history.quarters["revenue"]  # a period known only from a report's prior-year column


def test_a_presentation_without_equity_estimates_it_from_its_cash_flows_until_the_report(tmp_path):
    """No exception to strict point in time: the 2022 Q4 presentation gives no equity, so it is estimated from what was public at the call (the 2022 Q3
    report's equity + net profit + dividends paid + share repurchases of the presentation's statement of cash flows), noted wherever the PB
    calculation is shown, and replaced by the 2022 Q4 report from its DART filing time ("first published as")."""
    from valuation_monitor.audit import explain
    from valuation_monitor.skhynix import EQUITY_ESTIMATE_NOTE
    from valuation_monitor.store import EarningsStore

    no_equity = text_pdf([["Earnings Results"], ["(Unit : KRW Billion) '22 Q4 '22 Q3 '21 Q4 Q/Q Y/Y", "Revenue 9,500 9,000 8,000 +6% +19%",
                                                 "Net Profit 1,450 1,400 700 +4% +107%", "EPS (KRW) Basic 2,070 2,000 1,000 Diluted 2,060 1,990 990",
                                                 "Shares Outstanding (Mil. Shares) Basic 700 700 700 Diluted 701 701 701"],
                          ["Statement of Cash Flows (Unit : KRW Billion) '22 Q4 '22 Q3 '21 Q4 Beginning Cash Balance** 7,212 7,496 10,013",
                           "CF from Operating Activities 1,204 3,738 5,907 Net Profit (Loss) 1,450 1,400 700 D&A* 3,691 3,566 2,796",
                           "CF from Financing Activities 2,719 847 3,412 Dividend Payout (206) (206) (5) Share Repurchase (4) 3 5 Ending Cash Balance 6,409"]])
    calls = [(2022, 3, "Oct 26, 2022/ 9:00 AM KST"), (2022, 4, "Feb 1, 2023/ 9:00 AM KST"), (2023, 1, "Apr 26, 2023/ 9:00 AM KST")]
    reports = [(2022, "SK hynix_2022_3Q_Consolidated.pdf", "/attach/r3.pdf"), (2022, "SK hynix_FY22 Audit Report_Consolidated.pdf", "/attach/r4.pdf"),
               (2023, "SK hynix_2023_1Q_Consolidated.pdf", "/attach/r5.pdf")]
    files = {CDN + "/attach/r3.pdf": report_pdf(2022, 3), CDN + "/attach/r4.pdf": report_pdf(2022, 4), CDN + "/attach/r5.pdf": report_pdf(2023, 1),
             CDN + "/attach/deck20223.pdf": deck_pdf(2022, 3), CDN + "/attach/deck20224.pdf": no_equity, CDN + "/attach/deck20231.pdf": deck_pdf(2023, 1)}
    dart = FakeDart({(2022, 3): "2022-11-14 16:12", (2022, 4): "2023-03-10 17:34", (2023, 1): "2023-05-15 16:06"})
    filings = SkHynixIrProvider(FakeHttp(calls, reports, files), tmp_path, tmp_path / "no-list.csv", dart=dart).results_announcements("000660.KS", SINCE)
    assert len(PdfReader(tmp_path / "000660.KS" / "2022Q4_presentation.pdf").pages) == 2  # the statement of cash flows is kept
    estimate = 50_000_000 + (1_450 - 206 - 4) * 1_000  # the 2022 Q3 report's equity + net profit + dividends + repurchases (payments negative)
    history = EarningsStore(tmp_path).load("000660.KS", filings, pd.Series(dtype=float), fmt="skhynix_statements", market=KR)
    for again in (False, True):  # parsed, then read from the saved results
        if again:
            history = EarningsStore(tmp_path).load("000660.KS", filings, pd.Series(dtype=float), fmt="skhynix_statements", market=KR)
        rows = history.ttm.set_index("published")
        assert rows.loc["2023-02-01 09:00", "equity"] == estimate and rows.loc["2023-03-10 17:34", "equity"] == 50_000_000
        detail = next(d for d in history.ttm_detail if d["published"] == "2023-02-01 09:00")
        assert EQUITY_ESTIMATE_NOTE in detail["equity_note"] and EQUITY_ESTIMATE_NOTE in " ".join(explain("book_value_per_share", detail))
        equity = history.quarters["equity"][pd.Period("2022Q4", freq="Q")]
        assert equity.in_use(pd.Timestamp("2023-03-09")).value == estimate
        assert equity.note == f"from the report published 2023-03-10 17:34; first published as {estimate:,.0f} (earnings presentation)"
    # a presentation that gives its equity is not estimated
    q3 = next(f for f in filings if f.title == "SK Hynix 2022 Q3 earnings presentation")
    assert parse_announcement(q3, "skhynix_statements", KR).series_notes["equity"] != EQUITY_ESTIMATE_NOTE


def test_an_excerpt_saved_without_the_cash_flow_page_is_downloaded_again(tmp_path):
    no_equity = [["Earnings Results"], ["(Unit : KRW Billion) '22 Q4 '22 Q3 '21 Q4 Q/Q Y/Y", "Revenue 9,500 9,000 8,000 +6% +19%",
                                        "Net Profit 1,450 1,400 700 +4% +107%", "EPS (KRW) Basic 2,070 2,000 1,000 Diluted 2,060 1,990 990",
                                        "Shares Outstanding (Mil. Shares) Basic 700 700 700 Diluted 701 701 701"]]
    cash_flow = ["Statement of Cash Flows (Unit : KRW Billion) '22 Q4 '22 Q3 '21 Q4 Beginning Cash Balance** 7,212 7,496 10,013",
                 "Net Profit (Loss) 1,450 1,400 700 Dividend Payout (206) (206) (5) Share Repurchase (4) 3 5 Ending Cash Balance 6,409"]
    calls = [(2022, 4, "Feb 1, 2023/ 9:00 AM KST")]
    http = FakeHttp(calls, [], {CDN + "/attach/deck20224.pdf": text_pdf(no_equity + [cash_flow])})
    provider = SkHynixIrProvider(http, tmp_path, tmp_path / "no-list.csv")
    provider.results_announcements("000660.KS", SINCE)
    folder = tmp_path / "000660.KS"
    (folder / "2022Q4_presentation.pdf").write_bytes(text_pdf(no_equity))  # as an earlier version saved it: the income statement page only
    http.requests.clear()
    provider.results_announcements("000660.KS", SINCE)
    assert http.requests == [CDN + "/attach/deck20224.pdf"] and len(PdfReader(folder / "2022Q4_presentation.pdf").pages) == 2
    index = json.loads((folder / "index.json").read_text(encoding="utf-8"))
    assert not any(e.get("no_equity_page") for e in index)
    http.requests.clear()
    provider.results_announcements("000660.KS", SINCE)
    assert not any("deck" in u for u in http.requests)  # not downloaded again
