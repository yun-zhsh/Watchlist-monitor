"""Extract earnings data from Samsung Electronics' English consolidated financial statements (K-IFRS).

Two files are read for each quarter: the consolidated statement of income (soi) and of financial position (bs).
  - Income statement columns: KRW amounts of this period and the same period last year, then the same two columns converted to USD, then the year-to-date columns.
    For Q1-Q3 the first two columns of "three months" are used (this quarter, same quarter last year); for Q4 the reporting period is the full year and the first two
    columns (this year, last year) are used as cumulative figures; the single quarter is obtained by the program as full year minus the first three quarters.
  - Revenue is Revenue, net profit is Profit attributable to owners of the parent, EPS is basic EPS (ordinary shares, KRW);
    amounts are in millions of KRW.
  - Equity attributable to owners of the parent = Total equity - Non-controlling interests, for the end of this period and the end of last year.
Samsung has ordinary and preferred shares and net profit includes the part attributable to preferred shares, so "net profit / basic EPS" implies the combined weighted average shares of ordinary plus preferred shares.
"""

from __future__ import annotations

import io
import re
import sys

import pandas as pd
from pypdf import PdfReader

from valuation_monitor.parsed import Parsed

AMT = r"\(?\d{1,3}(?:,\d{3})+\)?"  # amounts with thousands separators; note numbers (e.g. 27, 18, 19) do not count
EPS_AMT = r"\(?\d[\d,]*\)?"
TITLE_RE = re.compile(r"(?P<q>[1-4])Q (?P<year>20\d\d)")
PERIOD_END = {1: "March 31", 2: "June 30", 3: "September 30", 4: "December 31"}
REVENUE_RE = re.compile(rf"\bRevenue(?: [\d, ]{{1,8}}?)? (?P<a>{AMT}) (?P<b>{AMT})")
PROFIT_RE = re.compile(rf"Profit attributable to:? (?:owners of the (?:parent(?: company)?|Company)\s+)?(?P<a>{AMT}) (?P<b>{AMT})", re.I)
# when the non-controlling interests have a loss the row is "Profit (loss) attributable to:" (3Q 2026); read only when the label above is not found,
# so the quarters that have both labels (1Q 2019) parse as before
PROFIT_LOSS_RE = re.compile(rf"Profit \(loss\) attributable to:? (?:owners of the (?:parent(?: company)?|Company)\s+)?(?P<a>{AMT}) (?P<b>{AMT})", re.I)
EPS_RE = re.compile(rf"Earnings per share.{{0,200}}?- Basic (?P<a>{EPS_AMT}) (?P<b>{EPS_AMT})", re.I)
TOTAL_EQUITY_RE = re.compile(rf"Total equity (?P<a>{AMT}) (?P<b>{AMT})")
NCI_RE = re.compile(rf"Non-controlling interests(?: \d{{1,2}})? (?P<a>{AMT}) (?P<b>{AMT})", re.I)


def read_text_of_page(page) -> str:
    return clean_text(page.extract_text() or "")


def read_text(pdf: bytes) -> str:
    return clean_text(" ".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(pdf)).pages))


def clean_text(text: str) -> str:
    text = " ".join(re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", text).split())  # a few files contain control characters
    text = re.sub(r"(\d), (\d{3})\b", r"\1,\2", text)  # PDF text extraction inserts a space after thousands separators, e.g. "44, 260,956"
    # it also splits the last digit group, e.g. "5,969,78 3": merge only when the first part has fewer than three digits and together they make exactly three
    return re.sub(r"(?<![\d,])(\d{1,3}(?:,\d{3})*,)(\d{1,2}) (\d{1,2})(?![\d,])", lambda m: m.group(1) + m.group(2) + m.group(3) if len(m.group(2) + m.group(3)) == 3 else m.group(0), text)


def to_number(token: str) -> float:
    value = float(token.strip("()").replace(",", ""))
    return -value if token.startswith("(") else value


def pair(regex: re.Pattern, text: str, name: str) -> list[float]:
    m = regex.search(text)
    if not m:
        raise ValueError(f"Not found in the statements: {name}")
    return [to_number(m.group("a")), to_number(m.group("b"))]


# EPS note (Earnings per Share in the Notes): weighted average shares, in thousands of shares.
# In the Q1, Q2, Q3 notes each year has two columns (three months, cumulative), four numbers in all: this year three months, this year cumulative, last year three months, last year cumulative;
# Q1 and the full year have only two numbers, this year and last year.
SHARE_ROW = r"Weighted-average number of {kind} shares outstanding(?: \(in thousands\))? (?P<n>(?:[\d,]+ ){{1,4}})"
COMMON_SHARES_RE = re.compile(SHARE_ROW.format(kind="(?:ordinary|common)"))
PREFERRED_SHARES_RE = re.compile(SHARE_ROW.format(kind="(?:preferred|preference)"))


def owners_profit(income: str) -> list[float]:
    """Profit attributable to owners of the parent: this period, same period last year."""
    regex = PROFIT_RE if PROFIT_RE.search(income) else PROFIT_LOSS_RE
    return pair(regex, income, "Profit attributable to owners of the parent")


def eps_note_pages(note: bytes) -> bytes | None:
    """From the full note PDF keep only the pages with the Earnings per Share note (pages unchanged; the preferred-share part is often on the next page),
    used when saving the download, so that each quarter does not store hundreds of KB."""
    from pypdf import PdfWriter

    reader = PdfReader(io.BytesIO(note))
    texts = [read_text_of_page(page) for page in reader.pages]
    # what is needed is the table in the notes ("Weighted-average number of ordinary shares outstanding 5,767,030 ..."), not the text in the accounting policies
    first = next((i for i, t in enumerate(texts) if COMMON_SHARES_RE.search(t + " ")), None)
    if first is None:
        return None
    writer = PdfWriter()
    for i in range(first, min(first + 2, len(texts))):
        writer.add_page(reader.pages[i])
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def current_and_prior(numbers: str) -> tuple[float, float] | None:
    values = [to_number(t) for t in numbers.split()]
    if len(values) == 4:
        return values[0], values[2]
    if len(values) == 2:
        return values[0], values[1]
    return None


def parse_weighted_shares(note: bytes) -> list[float] | None:
    """Basic EPS weighted average shares of ordinary plus preferred shares disclosed in the note (numbers as in the note, unit varies): this period, same period last year.

    The unit differs between years (thousands of shares, shares); the caller decides it by comparing with the magnitude of net profit / EPS.
    """
    text = read_text(note) + " "
    common = COMMON_SHARES_RE.search(text)
    if not common or not (c := current_and_prior(common.group("n"))):
        return None
    preferred = PREFERRED_SHARES_RE.search(text)
    p = current_and_prior(preferred.group("n")) if preferred else (0.0, 0.0)
    if p is None:
        return None
    return [c[0] + p[0], c[1] + p[1]]


def scale_to_millions(raw: list[float], implied_millions: float) -> list[float] | None:
    """Are the shares in the note in thousands or in single shares? Use the unit whose conversion is within 5% of "net profit attributable to owners / basic EPS"."""
    for factor in (1e-6, 1e-3, 1.0):
        if abs(raw[0] * factor / implied_millions - 1) < 0.05:
            return [v * factor for v in raw]
    return None


def parse_kifrs(title: str, soi: bytes, bs: bytes, note: bytes | None = None) -> Parsed:
    m = TITLE_RE.search(title)
    if not m:
        raise ValueError(f"Cannot tell the reporting period from the title: {title}")
    quarter, year = int(m.group("q")), int(m.group("year"))
    income, balance = read_text(soi), read_text(bs)
    if f"{PERIOD_END[quarter]}, " not in income and f"{PERIOD_END[quarter]}," not in income.replace(" ,", ","):
        raise ValueError(f"The income statement does not mention {PERIOD_END[quarter]}, so it does not match the reporting period {quarter}Q {year} in the title")

    total, nci = pair(TOTAL_EQUITY_RE, balance, "Total equity"), pair(NCI_RE, balance, "Non-controlling interests")
    values = {
        "revenue": pair(REVENUE_RE, income, "Revenue"),
        "profit": owners_profit(income),
        "eps": pair(EPS_RE, income, "Basic EPS"),
        "equity": [t - n for t, n in zip(total, nci)],
    }
    if note is not None and (raw := parse_weighted_shares(note)):
        scaled = scale_to_millions(raw, values["profit"][0] / values["eps"][0])
        if scaled is None:
            print(f"{title}: the share count in the notes ({raw[0]:,.0f}) is not of the order of profit / EPS, so its unit cannot be determined; shares are implied instead", file=sys.stderr)
        else:
            values["wa_shares"] = scaled
    return Parsed("KRW", values, pd.Period(year=year, quarter=quarter, freq="Q"), quarterly=quarter != 4)


# The earnings call presentation ("Earnings Release" deck), read from 2018 on (the decks of earlier years are not read: those quarters keep the
# rule of the time of the call for the English statements, the maintainer's decision). Its layouts differ:
#   - 2018 to 2022: the income statement table is extracted as all its numbers first, row by row, and the row labels after them, so the rows are read
#     by their position (sales, cost of sales, gross profit, SG&A, R&D, operating profit, three non-operating rows, profit before tax, income tax,
#     net profit, then from 2019 on profit attributable to owners of the parent and basic EPS); 2018 has neither of the last two rows, so its
#     attributable net profit and EPS are estimated (see estimate_from_net_profit);
#   - from 2023 on: each label is followed by its numbers.
# The columns are named in the table header (e.g. "1Q '18", "Q4 '22", "4Q23", "FY '18", "2024") and their order changes between years, so each column
# is read by its name. Amounts are in KRW trillions (two decimals up to 2024, one from 2025 on in the fourth quarter and from 2025 on), EPS in KRW.
DECK_FROM_YEAR = 2018
COLUMN_RE = re.compile(r"(?<![\w.,])(?:(?P<q>[1-4])Q ?['’]?(?P<y>20\d\d|\d\d)(?!\d)|Q(?P<q2>[1-4]) ?['’](?P<y2>\d\d)(?!\d)|FY ?['’]?(?P<fy>\d\d)(?!\d)|(?P<year>20\d\d)(?!\d))")
TOKEN = r"(?:[(△]?-?\d[\d,]*(?:\.\d+)?\)?%?|-)"
ROW_VALUES = rf"((?:{TOKEN} )+)"
UNIT_RE = re.compile(r"\(Unit: ?KRW [Tt]rillion\)|KRW trillion")
FIRST_SALES_RE = re.compile(r"\bSales (?=[(△]?-?\d[\d,]*\.\d+ )")  # a "Sales" label followed by its amount (not the chart labels "Sales 8% 15%")
TABLE_END_RE = re.compile(r"Key Profitability Indicators", re.I)
DECK_ROWS = {  # the rows of the labelled layout (from 2023 on)
    "revenue": re.compile(rf"\bSales {ROW_VALUES}"),
    "profit": re.compile(rf"Profit ?attributable to owners of the parent {ROW_VALUES}"),
    "eps": re.compile(rf"(?:Basic )?(?:Earnings per share|EPS) ?\(KRW(?: Won)?\)(?: ?※ ?Common stock)? {ROW_VALUES}", re.I),
}
POSITIONS = {"revenue": 0, "cost": 1, "gross": 2, "before_tax": 9, "tax": 10, "net": 11, "profit": 12, "eps": 13}  # the rows of the 2018-2022 layout
EQUITY_ROW_RE = re.compile(rf"Shareholders?['’]? ?[Ee]quity {ROW_VALUES}")
DATE_RE = re.compile(r"(?:(?P<m1>[A-Z][a-z]{2,8}) (?P<d1>\d{1,2}), (?P<y1>20\d\d)|(?P<d2>\d{1,2})\.(?P<m2>[A-Z][a-z]{2})\.(?P<y2>\d\d))")
MONTHS = {m: i for i, m in enumerate(["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}
ROUNDING = 0.015  # KRW trillions: the rows of a deck add up within this
SHARES_RANGE = (5.5e9, 8.0e9)  # ordinary plus preferred shares implied by profit / EPS (about 6.8 billion since the 2018 split; 5.9 billion in 2025)
TRILLION = 1_000_000  # millions of KRW
BILLION = 1_000


def deck_number(token: str) -> float:
    negative = token.startswith(("(", "△", "-"))
    value = float(token.strip("()△-%").replace(",", ""))
    return -value if negative else value


def values_of(tokens: str) -> list[str]:
    """The numbers of a row: without the "% of sales" columns and their "-" placeholders."""
    return [t for t in tokens.split() if t != "-" and not t.endswith("%")]


def column_names(header: str) -> list[tuple]:
    """The columns of a table header: ("Q", year, quarter) or ("FY", year), in order."""
    out = []
    for m in COLUMN_RE.finditer(header):
        if m["q"] or m["q2"]:
            y = int(m["y"] or m["y2"])
            out.append(("Q", y if y > 2000 else 2000 + y, int(m["q"] or m["q2"])))
        else:
            y = int(m["fy"] or m["year"])
            out.append(("FY", y if y > 2000 else 2000 + y))
    return out


def deck_pages(deck: bytes) -> list[str]:
    return [read_text_of_page(page) for page in PdfReader(io.BytesIO(deck)).pages]


def income_page(pages: list[str]) -> str | None:
    return next((t for t in pages if re.search(r"Cost of sales", t, re.I) and re.search(r"Net profit", t, re.I) and re.search(r"Income tax", t, re.I)), None)


def balance_page(pages: list[str]) -> str | None:
    return next((t for t in pages if EQUITY_ROW_RE.search(t + " ") and re.search(r"Capital stock", t, re.I) and DATE_RE.search(t)), None)


def deck_excerpt(deck: bytes) -> bytes | None:
    """The pages of the presentation that are read (the income statement and the financial position), saved instead of the whole deck; None if
    either is not found."""
    from pypdf import PdfWriter

    reader = PdfReader(io.BytesIO(deck))
    pages = [read_text_of_page(page) for page in reader.pages]
    wanted = [pages.index(t) for t in (income_page(pages), balance_page(pages)) if t is not None]
    if len(wanted) != 2:
        return None
    writer = PdfWriter()
    for i in sorted(set(wanted)):
        writer.add_page(reader.pages[i])
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def income_rows(page: str) -> tuple[list[tuple], dict[str, list[float]]]:
    """The columns of the income statement table and its rows that are read: {"revenue": [..], "profit": [..], "eps": [..]}, one value per column."""
    text = page + " "
    sales = FIRST_SALES_RE.search(text)
    if sales:  # labelled layout (from 2023 on)
        units = [m.end() for m in UNIT_RE.finditer(text, 0, sales.start())]
        if not units:
            raise ValueError("the unit of the income statement table was not found in the earnings call presentation (the layout may have changed)")
        columns = column_names(text[units[-1]:sales.start()])
        rows = {}
        for key, regex in DECK_ROWS.items():
            if m := regex.search(text, sales.start()):
                rows[key] = [deck_number(t) for t in values_of(m.group(1))]
                if len(rows[key]) != len(columns):
                    raise ValueError(f"the {key} row of the earnings call presentation has {len(rows[key])} numbers for {len(columns)} columns")
        return columns, rows
    first = re.search(r"\d+\.\d\d\b", text)  # positional layout (2018 to 2022): the header, then all numbers row by row
    end = TABLE_END_RE.search(text)
    if not first or not end:
        raise ValueError("the income statement table was not found in the earnings call presentation (the layout may have changed)")
    columns = column_names(text[: first.start()])
    numbers = [deck_number(t) for t in values_of(text[first.start(): end.start()] + " ") if re.fullmatch(TOKEN, t)]
    if not columns or len(numbers) % len(columns) or len(numbers) // len(columns) not in (12, 14):
        raise ValueError(f"the income statement table of the earnings call presentation has {len(numbers)} numbers for {len(columns)} columns (the layout may have changed)")
    table = [numbers[i: i + len(columns)] for i in range(0, len(numbers), len(columns))]
    row = {k: table[i] for k, i in POSITIONS.items() if i < len(table)}
    for c in range(len(columns)):  # the rows are read by their position: check that they are the rows meant
        if abs(row["revenue"][c] - row["cost"][c] - row["gross"][c]) > ROUNDING or abs(row["before_tax"][c] - row["tax"][c] - row["net"][c]) > ROUNDING:
            raise ValueError("the rows of the income statement table of the earnings call presentation do not add up (the layout may have changed)")
    return columns, {k: row[k] for k in ("revenue", "net", "profit", "eps") if k in row}


def deck_equity(page: str, year: int, quarter: int, previous_total: float) -> float:
    """Total equity (including non-controlling interests) at the end of the quarter, in millions of KRW, from the financial position table (KRW billions)."""
    text = page + " "
    m = EQUITY_ROW_RE.search(text)
    dates = [pd.Timestamp(year=int(d["y1"] or 2000 + int(d["y2"])), month=MONTHS[(d["m1"] or d["m2"])[:3]], day=int(d["d1"] or d["d2"])) for d in DATE_RE.finditer(text, 0, m.start())][:3]
    tokens = values_of(m.group(1))[: len(dates)]
    end = pd.Timestamp(year=year, month=quarter * 3, day=1) + pd.offsets.MonthEnd(0)
    if end not in dates or len(tokens) != len(dates):
        raise ValueError(f"the financial position table of the earnings call presentation has no column for {end:%Y-%m-%d} (the layout may have changed)")
    token = tokens[dates.index(end)]
    value = deck_number(token) * BILLION
    # one deck (1Q 2023) prints the KRW billions without their decimal point ("3,597,994" for 359,799.4): the one reading close to the previous quarter is taken
    for candidate in ([value] if "." in token else [value, value / 10]):
        if abs(candidate / previous_total - 1) < 0.25:
            return candidate
    raise ValueError(f"the equity in the earnings call presentation ({token}) is not close to that of the previous quarter's statements")


# The decks of 2018 give net profit only including non-controlling interests, and no EPS. Their attributable net profit and EPS are estimated
# here, the one place of this rule, from figures public at the call (the statements of the earlier quarters, filed on DART before it):
#   attributable net profit = the deck's net profit x the owners' share of the net profit of the previous quarter (its statements);
#   EPS = that / the weighted average shares of the previous quarter, which are also the shares of the estimate.
# For the fourth quarter (full-year figures) the full-year net profit is estimated the same way, and the full-year EPS and shares are made up as
# for exact data: the first three quarters' exact EPS plus the fourth quarter's estimate (its net profit: the full year minus the exact first
# three quarters, over the third quarter's shares); the shares day-weighted, the fourth quarter's being the third quarter's. Across a split (the
# 50-for-1 split of May 2018) the earlier quarters' EPS and shares are first put on the share basis of the latest of them (on_basis_of).
# The statements replace the estimate from their own DART filing time ("first published as X"), like every figure of a deck.
SPLIT_RATIO_MIN = 1.5  # a ratio of share counts of two quarters beyond this is a split
class MissingStatements(ValueError):
    """A deck's estimate needs statements of earlier quarters that are not saved (yet): the deck is not unreadable."""


MISSING_STATEMENTS = "the earnings call presentation has no attributable net profit, and the statements of"  # the start of its message
ESTIMATE_NOTE = "estimate from the earnings presentation (total net profit x the previous quarter's owners' share; previous quarter's shares)"
# The presentations give the total equity only (including non-controlling interests): the owners' equity of every presentation is estimated
# with the owners' share of the previous quarter's statements (see parse_kifrs_deck)
EQUITY_ESTIMATE_NOTE = "estimate from the earnings presentation (total equity x the previous quarter's owners' share)"
TOTAL_PROFIT_RE = re.compile(rf"Profit for the (?:period|year) (?P<a>{AMT}) (?P<b>{AMT})")


def statement_figures(title: str, soi: bytes, note: bytes | None) -> dict[str, float]:
    """This period's attributable net profit, total net profit (millions of KRW), basic EPS and weighted average shares (millions; implied by
    profit / EPS when the note is missing) of a set of statements; the full year for a fourth quarter."""
    income = read_text(soi)
    profit, eps = owners_profit(income)[0], pair(EPS_RE, income, "Basic EPS")[0]
    shares = None
    if note is not None and (raw := parse_weighted_shares(note)):
        shares = (scale_to_millions(raw, profit / eps) or [None])[0]
    return {"profit": profit, "total": pair(TOTAL_PROFIT_RE, income, f"Profit for the period ({title})")[0], "eps": eps, "shares": shares or profit / eps}


def quarter_days(year: int, quarter: int) -> int:
    period = pd.Period(year=year, quarter=quarter, freq="Q")
    return (period.end_time.normalize() - period.start_time).days + 1


def on_basis_of(figures: dict[str, float], shares: float) -> dict[str, float]:
    """A quarter's figures on the share basis of a later quarter with `shares`: a split in between shows as a whole-number ratio of the share
    counts (buybacks change them by a few percent at most)."""
    ratio = shares / figures["shares"]
    if 1 / SPLIT_RATIO_MIN < ratio < SPLIT_RATIO_MIN:
        return figures
    factor = round(ratio) if ratio > 1 else 1 / round(1 / ratio)
    return {**figures, "eps": figures["eps"] / factor, "shares": figures["shares"] * factor}


def single_quarter(figures: dict[tuple[int, int], dict], year: int, quarter: int) -> dict[str, float]:
    """A quarter's own figures: the fourth quarter's are the full year minus the first three quarters (the shares day-weighted)."""
    if quarter != 4:
        return figures[(year, quarter)]
    year_figures = figures[(year, 4)]
    first = [on_basis_of(figures[(year, q)], year_figures["shares"]) for q in (1, 2, 3)]
    days = [quarter_days(year, q) for q in (1, 2, 3, 4)]
    out = {k: year_figures[k] - sum(f[k] for f in first) for k in ("profit", "total", "eps")}
    out["shares"] = (year_figures["shares"] * sum(days) - sum(f["shares"] * d for f, d in zip(first, days))) / days[3]
    return out


def estimate_from_net_profit(year: int, quarter: int, net: float, figures: dict[tuple[int, int], dict]) -> dict[str, list[float]]:
    """The estimated attributable net profit, EPS and shares of a deck with net profit `net` (millions of KRW; the full year for a fourth quarter),
    from the statements of the earlier quarters (`figures`, see statement_figures). See the rule above."""
    previous = (year - 1, 4) if quarter == 1 else (year, quarter - 1)
    try:
        prev = single_quarter(figures, *previous)
        first = [on_basis_of(figures[(year, q)], prev["shares"]) for q in (1, 2, 3)] if quarter == 4 else []
    except KeyError as e:
        raise MissingStatements(f"{MISSING_STATEMENTS} {e.args[0][0]}Q{e.args[0][1]} needed to estimate it are not saved") from None
    profit = net * prev["profit"] / prev["total"]
    if quarter != 4:
        return {"profit": [profit], "eps": [profit / prev["shares"]], "wa_shares": [prev["shares"]]}
    fourth = profit - sum(f["profit"] for f in first)
    days = [quarter_days(year, q) for q in (1, 2, 3, 4)]
    shares = (sum(f["shares"] * d for f, d in zip(first, days)) + prev["shares"] * days[3]) / sum(days)
    return {"profit": [profit], "eps": [sum(f["eps"] for f in first) + fourth / prev["shares"]], "wa_shares": [shares]}


def pick(columns: list[tuple], values: list[float], *names: tuple, what: str) -> list[float]:
    try:
        return [values[columns.index(n)] for n in names]
    except ValueError:
        raise ValueError(f"the earnings call presentation has no column for {what} (the layout may have changed)") from None


def parse_kifrs_deck(title: str, deck: bytes, previous_bs: bytes, statements: dict[tuple[int, int], tuple[bytes, bytes | None]] | None = None) -> Parsed:
    """The quarter's results in the earnings call presentation (before the auditors' review; from the call until the exact figures are filed).

    Revenue and net profit are only precise to 0.01 or 0.1 trillion KRW; EPS is the exact KRW figure. The decks of 2018 have no net profit attributable to
    the owners of the parent and no EPS: they are estimated from the statements of the earlier quarters (`statements`: {(year, quarter): (soi, note)},
    see estimate_from_net_profit), noted with each figure. The equity in the presentation includes non-controlling
    interests; equity attributable to the parent is estimated with the "attributable / total" ratio of the previous quarter's statements
    (EQUITY_ESTIMATE_NOTE; non-controlling interests are 1-3%, so it usually changes little: within 0.3% from 2018 to 2026Q2, but 1.1% in 3Q 2026,
    when the non-controlling interests fell from 2.5% to 1.4% of the total equity during the quarter).
    Q4 is handled like the annual report as full-year cumulative figures (this year, last year), and the single quarter is obtained by the program as full year minus the first three quarters,
    so the Q4 TTM EPS equals the full-year EPS of the annual report and the numbers do not jump once the statements are out.
    """
    m = TITLE_RE.search(title)
    if not m:
        raise ValueError(f"Cannot tell the reporting period from the title: {title}")
    quarter, year = int(m.group("q")), int(m.group("year"))
    pages = deck_pages(deck)
    income, balance = income_page(pages), balance_page(pages)
    if income is None or balance is None:
        raise ValueError(f"The presentation for {quarter}Q {year} has no income statement or financial position table, or its layout has changed")
    columns, rows = income_rows(income)
    if ("Q", year, quarter) not in columns:
        raise ValueError(f"The presentation is not for {quarter}Q {year}, or its layout has changed")

    previous = read_text(previous_bs)
    total_prev, nci_prev = pair(TOTAL_EQUITY_RE, previous, "Total equity")[0], pair(NCI_RE, previous, "Non-controlling interests")[0]
    equity = [deck_equity(balance, year, quarter, total_prev) * (total_prev - nci_prev) / total_prev]
    if quarter == 4:
        names, what = (("FY", year), ("FY", year - 1)), "the full year"
    else:
        names, what = (("Q", year, quarter), ("Q", year - 1, quarter), ("Q",) + ((year - 1, 4) if quarter == 1 else (year, quarter - 1))), "the quarters compared"
    values = {k: [v * (1 if k == "eps" else TRILLION) for v in pick(columns, rows[k], *names, what=what)] for k in ("revenue", "profit", "eps") if k in rows}
    notes = {}
    if "profit" not in values:
        figures = {(y, q): statement_figures(f"{q}Q {y}", soi, note) for (y, q), (soi, note) in (statements or {}).items()}
        values.update(estimate_from_net_profit(year, quarter, pick(columns, rows["net"], names[0], what=what)[0] * TRILLION, figures))
        notes = {"profit": ESTIMATE_NOTE, "eps": ESTIMATE_NOTE}
    if "profit" in values and "eps" in values and "profit" not in notes:  # (the deck's own figures; an estimate's shares are those of the previous statements)
        for p, e in zip(values["profit"], values["eps"]):
            if not SHARES_RANGE[0] <= p * 1e6 / e <= SHARES_RANGE[1]:
                raise ValueError(f"net profit / EPS in the earnings call presentation ({p * 1e6 / e:,.0f} shares) is not Samsung's share count (the layout may have changed)")
    values["equity"] = equity
    notes["equity"] = EQUITY_ESTIMATE_NOTE
    return Parsed("KRW", values, pd.Period(year=year, quarter=quarter, freq="Q"), quarterly=quarter != 4, notes=notes)
