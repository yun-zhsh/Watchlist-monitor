"""Extract earnings data from the quarterly results of Indian listed companies filed with the National Stock Exchange of India (NSE):
the Ind AS XBRL of the consolidated results and the results statement itself (PDF); layout `nse_indas` (Tata Consultancy Services).

Two documents a quarter, both from NSE (see providers/nse.py):
  - the results statement (PDF) the company files right after its board meeting: the "Statement of Consolidated Financial Results"
    with the auditor's report, the standalone results and, at the half year and the year end, the balance sheets. It is the first
    publication of the figures (provisional record).
  - the XBRL of the same consolidated results (in-bse-fin taxonomy until 2024, in-capmkt from 2025), filed the same evening or up to
    two weeks later. It has the exact figures (no reading of a scan), and they replace those of the PDF from the XBRL's own
    publication time (see providers.base.early_and_exact).

What is read, in INR (converted to millions; the filings round to INR 1 crore = 10 million), from the consolidated results:
  revenue    revenue from operations of the quarter (three months)
  profit     profit for the period attributable to the shareholders (owners) of the Company, of the quarter
  eps        basic earnings per share of the quarter (INR, two decimals; TCS's basic and diluted EPS are equal)
  equity     equity attributable to the shareholders of the Company at the end of the quarter: only at the half year and the year end
             (September 30, March 31), the only quarter ends with a balance sheet; the XBRL has the balance sheet from the quarter to
             September 2022 on
  wa_shares  the paid-up equity share capital divided by the face value of a share (INR 1): the shares at the end of the quarter
             (filings.PERIOD_END_SHARES), in millions; the capital is rounded to INR 1 crore, so the count to 10 million shares
Every figure is that of the quarter itself (quarterly=True): the XBRL has the quarter and the year to date, the statement the quarter,
the previous quarter and the same quarter last year (only the quarter itself is returned from either).
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET

import pandas as pd

from valuation_monitor.parsed import Parsed

CURRENCY = "INR"
MILLION = 1e6
QUARTER_CONTEXT, INSTANT_CONTEXT = "OneD", "OneI"  # the contexts of the quarter (duration) and of its end (instant) in NSE's XBRL
REVENUE_TAG = "RevenueFromOperations"
PROFIT_TAG = "ProfitOrLossAttributableToOwnersOfParent"
EPS_TAGS = ("BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations", "BasicEarningsLossPerShareFromContinuingOperations")  # the total first
EQUITY_TAG = "EquityAttributableToOwnersOfParent"
CAPITAL_TAG, FACE_VALUE_TAG = "PaidUpValueOfEquityShareCapital", "FaceValueOfEquityShareCapital"
START_TAG, END_TAG = "DateOfStartOfReportingPeriod", "DateOfEndOfReportingPeriod"
NATURE_TAG = "NatureOfReportStandaloneConsolidated"
CONSOLIDATED = "Consolidated"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def xbrl_facts(content: bytes) -> dict[tuple[str, str], list[str]]:
    """The facts of an XBRL instance: (element name without namespace, context id) -> its texts (a fact can be given more than once)."""
    root = ET.fromstring(content)
    facts: dict[tuple[str, str], list[str]] = {}
    for element in root:
        context = element.get("contextRef")
        if context is not None and element.text is not None:
            facts.setdefault((_local(element.tag), context), []).append(element.text.strip())
    return facts


def _single(facts: dict[tuple[str, str], list[str]], tag: str, context: str) -> str | None:
    """The one value of a fact read by the parser; given twice, the values must agree."""
    texts = facts.get((tag, context))
    if not texts:
        return None
    if len({_number(t) for t in texts}) > 1:
        raise ValueError(f"the XBRL gives {tag} ({context}) more than once with different values: {texts}")
    return texts[0]


def _number(text: str) -> float | str:
    try:
        return float(text)
    except ValueError:
        return text


def quarter_of(end: pd.Timestamp) -> pd.Period:
    """The calendar quarter a period end belongs to (the program keeps periods as calendar quarters; see filings.period_label)."""
    return pd.Period(end, freq="Q")


def parse_xbrl(content: bytes) -> Parsed:
    """The consolidated figures of the quarter from NSE's Ind AS XBRL of the results."""
    facts = xbrl_facts(content)

    def text(tag: str, context: str = QUARTER_CONTEXT) -> str | None:
        return _single(facts, tag, context)

    def amount(tag: str, context: str = QUARTER_CONTEXT) -> float | None:
        value = text(tag, context)
        return float(value) if value not in (None, "") else None

    nature = text(NATURE_TAG)
    if nature is not None and nature != CONSOLIDATED:
        raise ValueError(f"the XBRL is of the {nature.lower()} results, not the consolidated results")
    start, end = text(START_TAG), text(END_TAG)
    if start is None or end is None:
        raise ValueError("the XBRL gives no reporting period")
    start, end = pd.Timestamp(start), pd.Timestamp(end)
    if not (80 <= (end - start).days <= 95 and start.day == 1 and (end + pd.Timedelta(days=1)).day == 1):
        raise ValueError(f"the XBRL's reporting period {start:%Y-%m-%d} to {end:%Y-%m-%d} is not a quarter")

    values: dict[str, list[float]] = {}
    revenue, profit = amount(REVENUE_TAG), amount(PROFIT_TAG)
    eps = [amount(tag) for tag in EPS_TAGS if amount(tag) is not None]
    if revenue is None or profit is None or not eps:
        missing = [name for name, v in (("revenue from operations", revenue), ("profit attributable to owners", profit), ("basic EPS", eps or None)) if v is None]
        raise ValueError(f"the XBRL lacks {', '.join(missing)}")
    if len(set(eps)) > 1:
        raise ValueError(f"the XBRL gives two different basic EPS for the quarter: {eps}")
    values["revenue"] = [revenue / MILLION]
    values["profit"] = [profit / MILLION]
    values["eps"] = [eps[0]]
    equity = amount(EQUITY_TAG, INSTANT_CONTEXT)
    if equity is not None:
        values["equity"] = [equity / MILLION]
    capital, face = amount(CAPITAL_TAG), amount(FACE_VALUE_TAG)
    if capital is not None and face:
        values["wa_shares"] = [capital / face / MILLION]
    return Parsed(CURRENCY, values, quarter_of(end))


def period_end_text(end: pd.Timestamp) -> str:
    return f"{end:%B} {end.day}, {end.year}"


XBRL_TITLE = "Ind AS XBRL of the consolidated results for the quarter ended {end}"
STATEMENT_TITLE = "Results statement (PDF) for the quarter ended {end}"
TITLE_END_RE = re.compile(r"quarter ended (?P<end>[A-Z][a-z]+ \d{1,2}, \d{4})$")


def title_period(title: str) -> pd.Period:
    m = TITLE_END_RE.search(title)
    if m is None:
        raise ValueError(f"cannot tell the quarter from the title: {title}")
    return quarter_of(pd.Timestamp(m.group("end")))


# ---- The results statement (PDF) ----------------------------------------------------------------------------------------------------
# Many statements are scans with a text layer from character recognition (2018-2022, some later), with misread digits and letters
# ("Sha rehol de rs", "36,864" for 36,854), and some have the statement pages as images only. A statement is only read when its figures
# pass these checks, all within the same document; otherwise it is unreadable (StatementUnreadable) and the quarter's figures come from
# the XBRL alone, from the XBRL's own publication time:
#   - every figure is a well-formed number (Indian or Western digit grouping, two decimals for the EPS);
#   - revenue from operations + other income = total income;
#   - profit attributable to the shareholders + to non-controlling interests = profit for the period;
#   - share capital + other equity = equity attributable to the shareholders (balance sheet, when there is one);
#   - net profit / basic EPS is within SHARES_TOLERANCE of the paid-up capital / face value (the period-end shares).
# The provider also compares a statement read this way with the XBRL of the same quarter (providers/nse.py): any difference makes it
# unreadable as well.
SHARES_TOLERANCE = 0.03  # net profit / EPS (weighted average shares) vs the period-end shares: a buyback in the quarter moves them apart (2.0% in the quarter to September 2018)
FACE_VALUE = 1.0  # INR per share, stated in the statement ("Face value: INR 1 per share"); checked against the paid-up capital row's label
CRORE = 10.0  # INR millions in a crore: the statements are in INR crore
NUMBER_RE = re.compile(r"^\(?(?:\d{1,3}(?:,\d{2})*,\d{3}|\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\)?$|^-$")
EPS_NUMBER_RE = re.compile(r"^\d+\.\d{2}$")
NOTE_RE = re.compile(r"\((?![\d,.\s]+\))[^()]*\)")  # a parenthesis that is not a negative figure


class StatementUnreadable(ValueError):
    """The statement cannot be read reliably (no text, misread characters, or figures that fail the checks)."""


def _letters(text: str) -> str:
    return re.sub(r"[^a-z]", "", text.lower())


def _to_number(token: str) -> float:
    if token == "-":
        return 0.0
    negative = token.startswith("(")
    value = float(token.strip("()").replace(",", ""))
    return -value if negative else value


def _row(line: str) -> tuple[str, list[str]]:
    """A statement line -> (its label as lowercase letters only, the number-like tokens after it). The label ends at the first token that
    starts with a digit, an opening parenthesis followed by a digit, or a dash standing alone."""
    line = NOTE_RE.sub(" ", line)  # "(Face value: INR 1 per share)", "(Refer note 3)", "(1+2)": not figures
    tokens = line.split()
    for i, t in enumerate(tokens):
        if re.match(r"^\(?\d", t) or t == "-":
            if i == 0 and re.fullmatch(r"\d{1,2}", t):  # a row number ("1 Revenue", "14 Basic and diluted ...")
                continue
            label = " ".join(tokens[:i])
            if re.fullmatch(r"\d{1,2}\s.*", label):
                label = label.split(None, 1)[1]
            return _letters(label), tokens[i:]
    return _letters(line), []


LABELS = {  # what a row's label (letters only) starts with
    "revenue": ("revenuefromoperations", "incomefromoperations", "revenue"),
    "other_income": ("otherincome",),
    "total_income": ("totalincome",),
    "total_expenses": ("totalexpenses",),
    "operating_profit": ("profitfromoperationsbeforeotherincome",),
    "profit_total": ("profitfortheperiod", "profitfortheyear", "netprofitfortheperiod", "netprofitfortheyear"),
    "owners": ("shareholdersofthecompany",),
    "minority": ("noncontrollinginterest",),
    "capital_row": ("paidupequitysharecapital",),
    "eps": ("earningsperequityshare", "basicanddilutedearningspershare", "earningspershare"),
    "share_capital": ("sharecapital", "equitysharecapital"),
    "other_equity": ("otherequity",),
    "equity": ("equityattributabletoshareholdersofthecompany", "equityattributabletotheshareholdersofthecompany"),
}


def _first_number(tokens: list[str], what: str, eps: bool = False) -> float:
    if not tokens:
        raise StatementUnreadable(f"no figure for the {what}")
    token = tokens[0]
    if not (EPS_NUMBER_RE if eps else NUMBER_RE).match(token):
        raise StatementUnreadable(f"the {what} is not a well-formed number: {token!r}")
    return _to_number(token)


def statement_pages(texts: list[str]) -> tuple[int | None, int | None]:
    """The page of the consolidated statement of results and of the consolidated balance sheet (None when not found)."""
    statement = balance = None
    for i, t in enumerate(texts):
        letters = _letters(t)
        consolidated = "consolidated" in letters and "standalone" not in letters and "unconsolidated" not in letters
        if statement is None and consolidated and "shareholdersofthecompany" in letters and "noncontrollinginterest" in letters and (
            "totalincome" in letters or "profitfromoperationsbeforeotherincome" in letters
        ):
            statement = i
        elif balance is None and consolidated and ("balancesheet" in letters or "statementofassetsandliabilities" in letters) and "equityattributabletoshareholdersofthecompany" in letters.replace("theshareholders", "shareholders"):
            balance = i
    return statement, balance


COLUMNS = ("this", "previous", "prior_year")  # the statement's quarter columns: this quarter, the previous quarter, the same quarter last year


def read_statement(texts: list[str]) -> dict[str, float]:
    """The figures of the quarter (first column) from the text of the statement's pages; raises StatementUnreadable.

    The comparison columns (the previous quarter, the same quarter last year) are added under "comparatives" only when every one of
    their figures passes the same checks; otherwise only the quarter's own figures are returned."""
    statement, balance = statement_pages(texts)
    if statement is None:
        raise StatementUnreadable("no consolidated statement of results with text")
    rows: dict[str, list[list[str]]] = {}
    lines = [_row(line) for line in texts[statement].splitlines()]
    for n, (label, tokens) in enumerate(lines):
        for key, starts in LABELS.items():
            if key in ("share_capital", "other_equity", "equity", "minority"):
                continue
            if any(label.startswith(s) for s in starts):
                if key == "owners":  # the split of the profit: a "Shareholders of the Company" row right before a "Non-controlling interests" row
                    nxt = lines[n + 1] if n + 1 < len(lines) else ("", [])
                    if not nxt[0].startswith(LABELS["minority"]):
                        break
                    rows.setdefault("minority", []).append(nxt[1])
                rows.setdefault(key, []).append(tokens)
                break
    found = _statement_column(rows, 0)
    try:
        found["comparatives"] = {name: _statement_column(rows, column) for column, name in enumerate(COLUMNS) if column}
    except StatementUnreadable:
        pass  # (a misread comparison column only costs the cross-check)

    if balance is not None:
        bs: dict[str, list[str]] = {}
        for line in texts[balance].splitlines():
            label, tokens = _row(line)
            label = label.replace("theshareholders", "shareholders")
            for key in ("share_capital", "other_equity", "equity"):
                if label in LABELS[key] and key not in bs:
                    bs[key] = tokens
        try:
            found["equity"] = _read_equity(bs)
        except StatementUnreadable as e:
            found["equity_unreadable"] = str(e)  # the balance sheet alone cannot be read: the equity comes from the XBRL or the press release
        try:
            found["march_equity"] = _read_equity(bs, 1)  # the second column: the end of the last fiscal year
        except StatementUnreadable:
            pass
    return found


def _statement_column(rows: dict[str, list[list[str]]], column: int) -> dict[str, float]:
    """The figures of one quarter column of the statement, checked; raises StatementUnreadable."""
    def number(key: str, what: str, eps: bool = False, n: int = 0) -> float:
        if key not in rows:
            raise StatementUnreadable(f"no row for the {what}")
        return _first_number(rows[key][n][column:], what, eps)

    found = {"revenue": number("revenue", "revenue from operations"), "profit_total": number("profit_total", "profit for the period")}
    if "total_income" in rows:
        found["other_income"] = number("other_income", "other income")
        found["total_income"] = number("total_income", "total income")
        if abs(found["revenue"] + found["other_income"] - found["total_income"]) > 0.5:
            raise StatementUnreadable(f"revenue {found['revenue']:,.0f} + other income {found['other_income']:,.0f} is not the total income {found['total_income']:,.0f}")
    else:  # the layout of the fiscal year 2017 (to March 2017): no total income row; revenue - expenses = profit from operations
        found["total_expenses"] = number("total_expenses", "total expenses")
        found["operating_profit"] = number("operating_profit", "profit from operations before other income")
        if abs(found["revenue"] - found["total_expenses"] - found["operating_profit"]) > 0.5:
            raise StatementUnreadable(f"revenue {found['revenue']:,.0f} - total expenses {found['total_expenses']:,.0f} is not the profit from operations {found['operating_profit']:,.0f}")
    # the first "Shareholders of the Company" / "Non-controlling interests" rows are the split of the profit (then OCI, comprehensive income)
    if "owners" not in rows or "minority" not in rows:
        raise StatementUnreadable("no split of the profit between the shareholders and non-controlling interests")
    found["profit"] = number("owners", "profit attributable to the shareholders")
    found["minority"] = number("minority", "profit attributable to non-controlling interests")
    found["capital"] = number("capital_row", "paid-up equity share capital")
    found["eps"] = number("eps", "basic EPS", eps=True)
    if abs(found["profit"] + found["minority"] - found["profit_total"]) > 0.5:
        raise StatementUnreadable(f"profit to the shareholders {found['profit']:,.0f} + to non-controlling interests {found['minority']:,.0f} is not the profit for the period {found['profit_total']:,.0f}")
    implied = found["profit"] / found["eps"] if found["eps"] else 0.0
    shares = found["capital"] / FACE_VALUE
    if not shares or abs(implied / shares - 1) > SHARES_TOLERANCE:
        raise StatementUnreadable(f"net profit / EPS ({implied:,.1f} crore shares) is not the paid-up capital / face value ({shares:,.1f} crore shares)")
    return found


def _read_equity(bs: dict[str, list[str]], column: int = 0) -> float:
    if set(bs) != {"share_capital", "other_equity", "equity"}:
        raise StatementUnreadable("the balance sheet lacks the share capital, other equity or equity attributable to the shareholders")
    capital = _first_number(bs["share_capital"][column:], "share capital")
    other = _first_number(bs["other_equity"][column:], "other equity")
    equity = _first_number(bs["equity"][column:], "equity attributable to the shareholders")
    if abs(capital + other - equity) > 0.5:
        raise StatementUnreadable(f"share capital {capital:,.0f} + other equity {other:,.0f} is not the equity attributable to the shareholders {equity:,.0f}")
    return equity


def page_texts(pdf: bytes) -> list[str]:
    from pypdf import PdfReader  # (imported here: the XBRL parser needs no PDF library)
    import io

    reader = PdfReader(io.BytesIO(pdf))
    return [page.extract_text() or "" for page in reader.pages]


# The statements of the first Ind AS year (the quarters to June 2016 - March 2017) give the quarters of the year before, restated under
# Ind AS, in their comparison columns; those quarters have no Ind AS statement of their own (the statements of the fiscal year 2016 are
# under Indian GAAP, not read), so the comparison columns of these statements are read too: the same quarter last year, the previous
# quarter. They count from the statement's own publication time (filings.build_history). Later statements' comparison columns repeat
# quarters that have records of their own and are not read.
FIRST_IND_AS_YEAR = (pd.Period("2016Q2"), pd.Period("2017Q1"))


def parse_statement(pdf: bytes, period: pd.Period) -> Parsed:
    """The consolidated figures of the quarter from the results statement (PDF); raises StatementUnreadable when they cannot be read reliably.

    A statement of the first Ind AS year also gives its comparison columns (when they pass the checks): this quarter, the same quarter
    last year, the previous quarter (the order of Parsed)."""
    found = read_statement(page_texts(pdf))
    columns = [found]
    if FIRST_IND_AS_YEAR[0] <= period <= FIRST_IND_AS_YEAR[1] and "comparatives" in found:
        columns += [found["comparatives"]["prior_year"], found["comparatives"]["previous"]]
    values = {
        "revenue": [c["revenue"] * CRORE for c in columns],
        "profit": [c["profit"] * CRORE for c in columns],
        "eps": [c["eps"] for c in columns],
        "wa_shares": [c["capital"] / FACE_VALUE * CRORE for c in columns],
    }
    if "equity" in found:
        values["equity"] = [found["equity"] * CRORE]
    return Parsed(CURRENCY, values, period)


# ---- The press release: the equity at the end of every quarter ---------------------------------------------------------------------
# The quarterly results statement has a balance sheet only at the half year and the year end. TCS's press release of the results, filed
# with NSE the same day (inside the results statement's PDF until 2023, a separate announcement since), has an Ind AS "Consolidated
# Balance Sheet" (INR crore) at the end of the last fiscal year and at the end of the quarter, every quarter. Its "Shareholders' Funds"
# is the equity attributable to the shareholders (it equals the statement's at every half year and year end). Read only when:
#   - the heading gives both dates ("As at March 31, 2026 and June 30, 2026"): the last March 31 before the quarter end, and the quarter end;
#   - "Shareholders' Funds", "Total Assets" and "Total Liabilities" have two well-formed figures each, and assets = liabilities in both columns;
# the provider also compares the March column with the March equity it knows, and a half year's or year end's figure with the statement's
# or XBRL's (providers/nse.py).
PRESS_RELEASE_TITLE = "Press release (PDF) for the quarter ended {end}"
PRESS_RELEASE_EQUITY_NOTE = "equity from the Ind AS consolidated balance sheet of the press release"
MONTHS = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?"
BALANCE_HEADING_RE = re.compile(
    rf"As\s+(?:at|of)\s+(?P<d1>{MONTHS}\s*\d{{1,2}}\s*,\s*\d{{4}}),?\s+and\s+(?P<d2>{MONTHS}\s*\d{{1,2}}\s*,\s*\d{{4}})"
)


def _date(text: str) -> pd.Timestamp:
    m = re.fullmatch(rf"({MONTHS})\s*(\d{{1,2}})\s*,\s*(\d{{4}})", text.strip())
    if m is None:
        raise StatementUnreadable(f"not a date: {text!r}")
    month = m.group(1)[:3]
    return pd.Timestamp(f"{month} {m.group(2)} {m.group(3)}")


def previous_march(period: pd.Period) -> pd.Timestamp:
    """The last March 31 before the end of the quarter (the end of the last fiscal year)."""
    end = period.end_time.normalize()
    year = end.year if end.month > 3 else end.year - 1
    return pd.Timestamp(year=year, month=3, day=31)


def read_press_release_balance(texts: list[str], period: pd.Period) -> tuple[float, float, int]:
    """(equity at the previous March 31, equity at the quarter end, page index) from the press release's Ind AS consolidated balance
    sheet; raises StatementUnreadable."""
    error = StatementUnreadable("no Ind AS consolidated balance sheet of a press release with text")
    for i, text in enumerate(texts):
        at = text.find("Consolidated Balance Sheet")
        while at >= 0:
            part = text[at:]
            heading = BALANCE_HEADING_RE.search(" ".join(part[:400].split()))
            if heading is not None and "crore" in part[:400].lower():  # (the results statement's own balance sheet has no such heading)
                try:
                    return (*_press_release_funds(part, heading, period), i)
                except StatementUnreadable as e:
                    error = e
            at = text.find("Consolidated Balance Sheet", at + 1)
    raise error


def _press_release_funds(part: str, heading: re.Match, period: pd.Period) -> tuple[float, float]:
    first, second = _date(heading.group("d1")), _date(heading.group("d2"))
    if (first, second) != (previous_march(period), period.end_time.normalize()):
        raise StatementUnreadable(f"the press release's balance sheet is at {first:%Y-%m-%d} and {second:%Y-%m-%d}, not at the last March 31 and the quarter end")
    rows: dict[str, list[str]] = {}
    for line in part.splitlines():
        label, tokens = _row(line)
        for key, start in (("funds", "shareholdersfunds"), ("assets", "totalassets"), ("liabilities", "totalliabilities")):
            if label.startswith(start) and key not in rows:
                rows[key] = tokens
    if set(rows) != {"funds", "assets", "liabilities"}:
        raise StatementUnreadable("the press release's balance sheet lacks the shareholders' funds or the total assets or liabilities")
    values = {}
    for key, tokens in rows.items():
        if len(tokens) < 2:
            raise StatementUnreadable(f"the press release's balance sheet has fewer than two figures for the {key}")
        values[key] = (_first_number(tokens, key), _first_number(tokens[1:], key))
    if values["assets"] != values["liabilities"]:
        raise StatementUnreadable(f"the press release's total assets {values['assets']} are not its total liabilities {values['liabilities']}")
    return values["funds"]


# The quarter to December 2017: NSE's attachment of the results has TCS's USD IFRS press release only, without the INR Ind AS balance
# sheet. By the maintainer's decision its equity is read from the INR press release on tcs.com (supplied, see providers/nse.SUPPLIED),
# with the time of the results NSE published the same day; it is noted with every figure that uses it.
EQUITY_NOT_ON_NSE = {
    pd.Period("2017Q4"): (
        "from TCS's INR press release on tcs.com supplied by the maintainer: NSE has only the USD IFRS press release for this quarter, so this "
        "figure could not be checked against an exchange document, and it counts from the results NSE published the same day (the maintainer's decision)"
    ),
}


def parse_press_release(pdf: bytes, period: pd.Period) -> Parsed:
    """The equity at the end of the quarter from the press release's balance sheet (INR millions)."""
    _, equity, _ = read_press_release_balance(page_texts(pdf), period)
    note = ", ".join(n for n in (PRESS_RELEASE_EQUITY_NOTE, EQUITY_NOT_ON_NSE.get(period)) if n)
    return Parsed(CURRENCY, {"equity": [equity * CRORE]}, period, notes={"equity": note})


# ---- The press release's Ind AS statement of profit and loss (a copy supplied by the maintainer, see providers/nse.py) -----------------
# For a quarter whose results statement on NSE is a scan that cannot be read, the maintainer supplied TCS's press release of the results
# from tcs.com (the same document as the press release in NSE's scan). Its "Consolidated Statement of Profit and Loss" has the quarter in
# the last column of the table headed "For the Quarter ended <dates>" (two or three quarters; the year-end release also has a year table,
# not read). Read only when the last date of the heading is the quarter end, every row has one figure per date and: INCOME (Revenue
# from 2019) - Total Expenditure = Profit Before Taxes & Other Income; Profit After Taxes & Before Minority Interest (Non-controlling
# interests from 2022) - Minority Interest = Net Profit. It has no share count.
QUARTER_TABLE_RE = re.compile(rf"For\s+the\s+Quarters?\s+ended\s+(?P<dates>(?:{MONTHS}\s*\d{{1,2}}\s*,\s*\d{{4}}[\s,]*(?:and\s+)?)+)")
DATE_RE = re.compile(rf"{MONTHS}\s*\d{{1,2}}\s*,\s*\d{{4}}")
PRESS_RELEASE_ROWS = {  # key -> the row's label (letters only); the EPS label goes on with the currency ("Earnings per share in INR")
    "income": ("income", "revenue"), "expenditure": ("totalexpenditure",), "before_other_income": ("profitbeforetaxesotherincome",),
    "after_tax": ("profitaftertaxesbeforeminorityinterest", "profitaftertaxesbeforenoncontrollinginterests"),
    "minority": ("minorityinterest", "noncontrollinginterests"), "net_profit": ("netprofit",), "eps": ("earningspershare",),
}


def read_press_release_results(texts: list[str], period: pd.Period) -> dict[str, float]:
    """Revenue, net profit and basic EPS of the quarter from the press release's Ind AS statement of profit and loss (INR crore, INR)."""
    end = period.end_time.normalize()
    for text in texts:
        at = text.find("Consolidated Statement of Profit and Loss")
        while at >= 0:
            part = text[at:]
            heading = QUARTER_TABLE_RE.search(" ".join(part[:300].split()))
            if heading is not None:
                dates = [_date(d) for d in DATE_RE.findall(heading.group("dates"))]
                if dates and dates[-1] == end:
                    return _press_release_column(part, len(dates))
            at = text.find("Consolidated Statement of Profit and Loss", at + 1)
    raise StatementUnreadable("no Ind AS statement of profit and loss of the quarter in the press release")


def _press_release_column(part: str, columns: int) -> dict[str, float]:
    rows: dict[str, list[str]] = {}
    for line in part.splitlines():
        label, tokens = _row(line)
        for key, labels in PRESS_RELEASE_ROWS.items():
            if key not in rows and (label.startswith(labels[0]) if key == "eps" else label in labels):
                rows[key] = tokens
        if "eps" in rows:
            break
    if set(rows) != set(PRESS_RELEASE_ROWS):
        raise StatementUnreadable(f"the press release's statement of profit and loss lacks {sorted(set(PRESS_RELEASE_ROWS) - set(rows))}")
    found = {}
    for key, tokens in rows.items():
        if len(tokens) != columns:
            raise StatementUnreadable(f"the press release's row for {key} has {len(tokens)} figures, not {columns}")
        found[key] = _first_number(tokens[columns - 1:], key, eps=key == "eps")
    if abs(found["income"] - found["expenditure"] - found["before_other_income"]) > 0.5:
        raise StatementUnreadable("the press release's income - expenditure is not its profit before taxes and other income")
    if abs(found["after_tax"] - found["minority"] - found["net_profit"]) > 0.5:
        raise StatementUnreadable("the press release's profit after taxes - minority interest is not its net profit")
    return {"revenue": found["income"], "profit": found["net_profit"], "eps": found["eps"]}


def is_press_release(title: str) -> bool:
    """Whether a record with this title is a press release (its statement of profit and loss), not a results statement or XBRL."""
    return title.startswith(PRESS_RELEASE_TITLE.split(" for ")[0])


def parse_press_release_results(pdf: bytes, period: pd.Period) -> Parsed:
    """The quarter's revenue, net profit and EPS from a supplied copy of the press release (INR millions); no share count."""
    found = read_press_release_results(page_texts(pdf), period)
    return Parsed(CURRENCY, {"revenue": [found["revenue"] * CRORE], "profit": [found["profit"] * CRORE], "eps": [found["eps"]]}, period)
