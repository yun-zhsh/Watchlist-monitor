# Adding a stock, a market or a data source

The standing rules for every change that adds a stock, a market, a filing layout or a data source. They apply to every session and
every contributor. The per-market steps (which config keys, which provider) are in README's
["Extending"](../README.md#extending); the project conventions (English only, the database, tests) are in [CLAUDE.md](../CLAUDE.md).

Decisions marked **(maintainer)** are not made in a pull request on its own: ask the maintainer first, and record the decision where
the rule says (usually README's ["What it tracks"](../README.md#what-it-tracks) and ["Known limitations"](../README.md#known-limitations)).

## 1. Metric rules

### EPS basis

- A PE uses **basic EPS** when the company discloses it, **diluted** only when it does not.
- Every PE on the page says which one it is ("Basic PE (TTM)", "Diluted PE Non-GAAP (TTM)"). The basis comes from `eps_basis` of the
  stock in `config.yaml` (see the comment there); every PE is basic unless listed. Current diluted cases: `pe_non_gaap: diluted` for
  BABA, APH, CTSH, NVDA, TSLA, BIDU and PDD; `pe: diluted` for TSM.

### Non-GAAP / non-IFRS PE

- If the company **discloses a Non-GAAP (non-IFRS) EPS today**, build the Non-GAAP PE over its full history from the **disclosed**
  per-share figures, never derived (not adjusted profit / shares).
- If it used to disclose one but no longer does (Meta, Alphabet), do not build it, and say so in README.
- Exceptions **(maintainer)** are listed in README's "Known limitations": Microsoft, SHIFT, TOTVS.
- **Definition changes.** By default a Non-GAAP TTM uses only quarters of one definition: list the day of the change in
  `non_gaap_changes` (Cognizant 2019-02-06, NVIDIA 2026-05-20), and the metric is empty until the new definition has four quarters.
  Not splitting is a **(maintainer)** decision, annotated on the older figures and in README (Tesla, Baidu, PDD). Every case is the
  maintainer's decision.

### Basis changes and annotations

- **Accounting standard changed**: one series across the change, the periods on the older standard annotated (TravelSky:
  IFRS until the 2020 interim results, CASBE from the 2020 annual results).
- **Every period on a special basis is annotated wherever its calculation is shown** (stock page, CSV downloads, MCP results): the
  parser returns a note per series (`Parsed.notes`, kept as `Announcement.series_notes` in `filings.py`), which is carried to each
  period value and shown with the TTM formulas.
- **PB on common equity.** When the filing states a preferred-share or perpetual-instrument line inside the owners' equity, subtract it in
  Python and annotate the period (the A-share banks, Alphabet). Using total equity including non-controlling interests is a
  **(maintainer)** decision, annotated (TSM).

### Fiscal years

- A fiscal year not ending in December: set `fiscal_year_end` (the month, 1-12). Periods are shown with fiscal labels such as
  `FY2025Q1`, the fiscal year named after the calendar year it ends in; inside the program the periods stay calendar quarters (the
  fiscal quarter shown is the one holding its last month), and year-to-date figures count from the start of the fiscal year.
- Add the stock to `tests/test_fiscal_labels.py`.

### Timing

- **No look-ahead** (README, ["Design decisions"](../README.md#design-decisions-and-trade-offs) and
  ["From which day an EPS is used"](../README.md#from-which-day-an-eps-is-used)): a figure is used only from its publication time.
  - A correction or a new version of a filing (a Kessan Tanshin correction, a later CVM delivery, the exact document after a
    preliminary one) replaces the original only from its own publication time, and the change is shown as "first published as X".
    A prior-year figure restated in a later regular filing does not replace the first published one: it is listed as a discrepancy
    (README, ["How accuracy is ensured"](../README.md#how-accuracy-is-ensured)).
  - A source that gives a date without a time must never make a figure early: a publication date is taken as after the close, so the
    figure counts from the next trading day (Advantech). A date that already moves after-close filings to the next day counts from
    that day's open (CNINFO's listing date before October 2020, see the `cn_report` layout).
- **Avoid delays** (README, ["Design decisions"](../README.md#design-decisions-and-trade-offs)): an earlier, less precise figure is used
  from its own publication time and annotated, and the exact document replaces it from its own time (SK Hynix, Infosys). A few days of
  lower precision are preferred to a delay.
- **Early and exact figures are strictly point-in-time**: the early figures count from their own publication time, the exact figures of
  the later document only from its own time, with "first published as" where a figure changes (`cn_report`: the express report and
  its report; `skhynix_statements` and `kifrs_statements`: the earnings presentation and the English statements, from the DART filing
  time of the Korean statements; all paired in `providers/base.py` `early_and_exact`). Every layout follows the rule; a setting to give
  exact figures the earlier time is planned but not built (README's
  ["Planned: optional early time for exact figures"](../README.md#planned-optional-early-time-for-exact-figures)). Quarters before a
  source's early documents are read keep the earlier rule, annotated (maintainer decisions: Samsung 2014-2017, whose presentations are not
  read; SK Hynix 4Q14 and 4Q15, whose presentations the parser does not read). **There are no exceptions to strict point in time**
  (maintainer): no figure is used before its own publication time.
- **Estimates instead of gaps** (maintainer): when an early document lacks a figure, it is estimated from what was public at that time,
  annotated as an estimate wherever the calculation is shown, and replaced by the exact document from its own time ("first published as
  X"). Each layout keeps its estimate rule in one place, with tests of the values, the notes and the replacement: Samsung's 2018
  presentations have no attributable net profit and no EPS (`kifrs.estimate_from_net_profit`: the deck's net profit x the previous
  quarter's owners' share, over the previous quarter's shares), and every Samsung presentation gives the total equity only (the owners'
  equity is the total x the previous quarter's owners' share, `kifrs.EQUITY_ESTIMATE_NOTE`); SK Hynix's 2022 Q4 presentation has no equity
  (`skhynix.estimate_equity`: the previous quarter's equity + net profit + dividends paid + share repurchases of its statement of
  cash flows). A new estimate rule is a maintainer decision; measure it against the exact figures first.

### Company history

- Major business changes (a reverse merger, a large acquisition or disposal) go into README's "Known limitations" (examples: Amphenol,
  SK Hynix).

## 2. Sources and parsers

- **Reuse an existing layout where possible.** New rules for a shared layout are appended after the existing ones and apply only when
  those find nothing; keep the existing order of operations, so the stocks already on that layout parse exactly as before.
- **(maintainer)** decisions: a new parser (layout), a new data source, a metric-basis choice, and a new-language exception for saved
  originals (the Chinese, Japanese and Korean precedents in CLAUDE.md).
- **Parser versions.** Bump the layout's number in `PARSER_VERSIONS` (`filings.py`) when its parsing rules or output text change; a new
  layout starts at 1 (supplementary documents have `SUPPLEMENT_PARSER_VERSION`). Bumping an existing layout makes the first scheduled
  run after the merge parse all its saved filings again. The check of `tests/test_store.py` that a run without new filings parses
  nothing covers only the layouts whose saved results are at the current version (PR #75), so a bump is not caught there.
- **Reachability.** A source must answer both the GitHub-hosted runners (the scheduled workflow) and Google Cloud Run (`asia-east2`, the
  update job). Some refuse one of them: CVM and the SK Hynix file server refuse Google Cloud; NSE's website and BSE's API refuse cloud
  IPs entirely, while NSE's API answers on `www.nseindia.in` (its redirect from `www.nseindia.com/api`; see the `nse_indas` layout in
  the README). When the official host refuses Cloud Run with HTTP 403, the update job takes the committed copy from the
  repository mirror (`VALUATION_FILINGS_MIRROR`, `providers/mirror.py`); wire the mirror into every new non-SEC provider. **Never
  work around a block** (spoofed headers, proxies, third-party archives).
- **Saved originals.** Keep only the pages a PDF needs (or excerpts and extracts, as for Advantech, Infosys and TOTVS). Budget about
  5 to 75 MB per company checked out; keep `data/valuation.db` under 50 MB (the scheduled workflow fails above it) and follow the
  thresholds in [docs/database-growth.md](database-growth.md).
- **Files supplied by hand.** When the program cannot download a document (a website that refuses it), keep the excerpt in the
  package as above, and keep the whole files the maintainer supplied unchanged on an archive branch that is never merged (for TCS,
  `claude/archive-tcs-ir-originals`), named in the README, so that more pages never need a second download.

## 3. Verification before a merge

- **Every filing parses.** Net profit / EPS is close to the disclosed shares in every period; explain each deviation.
- **Shared code changed.** List all callers. Compare every saved stock between main and the branch, both with a forced re-parse and
  with a normal run on the saved database: announcements, periods, TTM, discrepancies, metric series and MCP outputs, and for SEC
  sources the filings selected and their titles. They must be identical, apart from the intended change.
- **Splits, ADS ratios, stock dividends.** Check Yahoo's split records and adjusted prices, and that each period's EPS and its
  prior-year column are on the same share basis.
- **By hand, end to end**: one PE, one PS, one PB (and one Non-GAAP PE) from the filing and the price to the number on the page.
- **A new source.**
  - Fetch everything from scratch in an environment installed exactly like `pages.yml` (`pip install -e .`, no extras) and like the
    `Dockerfile`; a new dependency goes into the base `dependencies` of `pyproject.toml`.
  - Make it resumable, with a test: register each filing in the index as it is fetched, one failure is one ERROR line and the run
    continues, and the index is saved whenever it grew.
  - Simulate Cloud Run: HTTP 403 from the official host with the mirror on.
- **Fetching.** Fetch only with `valuation-monitor-update` into temporary config and data directories (`--config`, `--data-dir`), never
  into `data/`. SEC EDGAR answers random 404s: run again until nothing is skipped. `SEC_USER_AGENT` is a generic identification,
  set in the environment and never committed.
- **Tests.**
  - Tests on saved data skip until that data is on main (for example `skipif` on the stock's `index.json`).
  - No test may depend on the home page order or on hidden stocks: run them with a shuffled `config.yaml` and with one more stock
    `hidden: true`.
  - Tests that depend on the date freeze time.
  - Run the full suites in two environments: pandas 3, and Python 3.10 with pandas 2 (as in CI). `tests/test_english_only.py` stays green.

## 4. After the merge

- Check the data of the push run on main: the new index entries and files, and the log for `ERROR`, `cannot reach` and skipped
  filings.
- Check the home page on GitHub Pages, the saved-data tests and `tests/test_mcp_production.py` on the real data.
- If the data is incomplete, run the publishing workflow by hand (`workflow_dispatch` with `data_only`).
- Google Cloud is not deployed automatically: see "Updating later" in [docs/deploy-google-cloud.md](deploy-google-cloud.md).
