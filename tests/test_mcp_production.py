"""The MCP server on the real saved data, under the conditions of the Cloud Run service: no secret, nothing writable.

The synthetic data of test_mcp_server.py only has one stock and a writable folder, which is how a write to a read-only bucket
(JD: index.json) went unnoticed. These tests use the committed data of every configured stock and refuse every write under it.
"""

import errno
import pathlib
from pathlib import Path

import pandas as pd
import pytest

from valuation_monitor.mcp_server import open_service

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def read_only_data(monkeypatch):
    """Every attempt to write, create or delete anything under data/ fails like a read-only mount (EROFS)."""
    data = (ROOT / "data").resolve()
    original_open, original_mkdir, original_unlink = pathlib.Path.open, pathlib.Path.mkdir, pathlib.Path.unlink

    def inside(path) -> bool:
        return data in Path(path).resolve().parents or Path(path).resolve() == data

    def refuse(path):
        raise OSError(errno.EROFS, "Read-only file system", str(path))

    def guarded_open(self, mode="r", *args, **kwargs):
        if any(c in mode for c in "wax+") and inside(self):
            refuse(self)
        return original_open(self, mode, *args, **kwargs)

    def guarded_mkdir(self, *args, **kwargs):
        if inside(self) and not self.exists():
            refuse(self)
        return original_mkdir(self, *args, **kwargs)

    def guarded_unlink(self, *args, **kwargs):
        if inside(self):
            refuse(self)
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "open", guarded_open)
    monkeypatch.setattr(pathlib.Path, "mkdir", guarded_mkdir)
    monkeypatch.setattr(pathlib.Path, "unlink", guarded_unlink)
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)  # the public service has no secret


@pytest.fixture
def real_service(read_only_data):
    return open_service(str(ROOT / "config.yaml"), str(ROOT / "data"))


def saved_symbols(service) -> set[str]:
    """The stocks whose prices the committed database holds. A stock added to config.yaml gets its data from the first scheduled update (the workflow commits the database), not from the pull request."""
    return set(service.monitor.db.symbols("prices_final"))


def test_every_stock_with_saved_data_loads_without_a_secret_or_write_access(real_service):
    result = real_service.list_stocks()
    assert [s["symbol"] for s in result["stocks"]] == [s.symbol for s in real_service.config.stocks]
    failed = {s["symbol"]: s["error"] for s in result["stocks"] if "error" in s and s["symbol"] in saved_symbols(real_service)}
    assert not failed, failed
    assert len(saved_symbols(real_service)) >= 5


def test_a_stock_without_saved_data_is_an_error_entry_not_a_crash(real_service):
    """Right after a stock is added, before the first update has saved its prices, the other stocks still work and this one says why it cannot be answered."""
    result = real_service.list_stocks()
    for s in result["stocks"]:
        if s["symbol"] not in saved_symbols(real_service):
            assert "error" in s and "Saved data could not be read" in s["error"]


def awaits_first_update(stock, key: str) -> bool:
    """A metric whose documents the first scheduled update saves, like a new stock: XP's PE Non-GAAP comes from its press releases (releases.json)."""
    return key == "pe_non_gaap" and stock.sec_release_non_gaap and not (ROOT / "data" / "filings" / stock.symbol / "releases.json").exists()


def test_every_metric_of_every_stock_can_be_asked_for(real_service):
    for stock in real_service.config.stocks:
        if stock.symbol not in saved_symbols(real_service):
            continue
        for key in stock.metrics:
            if awaits_first_update(stock, key):
                continue
            result = real_service.valuation(stock.symbol, key, 5)
            assert result["sources"]["earnings_record"]["filing_url"], (stock.symbol, key)


def test_hikvision_before_its_annual_report_uses_the_express_report_and_after_it_the_annual_report(real_service):
    """Strict point in time: the 2025 express report (2026-01-20) is a record of its own until the annual report (2026-04-17) replaces its
    figures from the annual report's own time, completing the record of the Q1 report published the same evening."""
    result = real_service.valuation("002415.SZ", "pe", 5, "2026-03-02")
    record = result["sources"]["earnings_record"]
    assert record["period"] == "2025Q4" and record["preliminary"] is True and record["published"] == "2026-01-20 16:23"
    assert record["filing_url"] == "https://static.cninfo.com.cn/finalpage/2026-01-21/1224941153.PDF" and "figures_document" not in record  # the express report itself
    assert any("preliminary" in w for w in result["warnings"]) and not [w for w in result["warnings"] if "final form" in w]
    q4 = next(c for c in result["sources"]["components"] if c["period"] == "2025Q4")
    assert q4["value"] == 0.531 and q4["first_published"] == "2026-01-20 16:23" and q4["filing_url"].endswith("1224941153.PDF")  # as cited on that day
    after = real_service.valuation("002415.SZ", "pe", 5, "2026-04-20")
    assert after["sources"]["earnings_record"]["period"] == "2026Q1" and after["sources"]["earnings_record"]["preliminary"] is False
    q4 = next(c for c in after["sources"]["components"] if c["period"] == "2025Q4")
    assert q4["value"] == 0.532 and q4["first_published"] == "2026-04-17 21:20" and q4["note"] == "from the report published 2026-04-17 21:20; first published as 0.531 (express report)"
    assert not [w for w in after["warnings"] if "final form" in w or "preliminary" in w]


@pytest.mark.parametrize("market", ["CN", "KR"])
def test_answers_between_a_preliminary_filing_and_its_exact_figures_cite_nothing_published_later(real_service, market):
    """On every day between an A-share express report and its report, or a Korean earnings presentation and the DART filing of its
    statements, every source the answer cites was published by that day."""
    checked = pairs = 0
    for stock in real_service.config.stocks:
        if stock.market != market or stock.symbol not in saved_symbols(real_service):
            continue
        loaded = real_service._load(stock)
        earnings = loaded.data.earnings
        first_price = min(d.index[0] for d in loaded.details.values())
        corrected = {a.period: a for a in earnings.announcements if a.correction}
        for express in (a for a in earnings.announcements if a.provisional and a.period in corrected):
            pairs += 1
            day = express.available + (corrected[express.period].available - express.available) / 2
            if day < first_price:
                continue  # before the first saved price there is no value to ask about
            checked += 1
            result = real_service.valuation(stock.symbol, "pe", 5, f"{day:%Y-%m-%d}")
            cutoff = pd.Timestamp(result["value_day"]) + pd.Timedelta(days=1)
            record = result["sources"]["earnings_record"]
            assert pd.Timestamp(record["published"]) < cutoff, (stock.symbol, express.period)
            for c in result["sources"]["components"]:
                assert pd.Timestamp(c["first_published"]) < cutoff, (stock.symbol, express.period, c)
    if not pairs:
        pytest.skip(f"no saved {market} preliminary filing has its exact figures yet (the Korean ones: before the first update with the DART key)")
    assert checked


def samsung_statements_have_dart_times() -> bool:
    """Whether the saved Samsung statements carry their DART filing times (saved by the first scheduled update with the key)."""
    import json

    index = json.loads((ROOT / "data" / "filings" / "005930.KS" / "index.json").read_text(encoding="utf-8"))
    return any(e.get("dart") for e in index)


def test_samsung_between_the_call_and_the_dart_filing(real_service):
    """2026Q2: call 2026-07-30, English statements uploaded later (the day is not recorded), Korean statements filed on DART 2026-08-14 16:54.

    With the DART filing times saved: the deck is a record of its own until the statements replace its figures from their filing time. Without
    them (data saved before the key was used): the statements keep the time of the call, and within 60 days they are marked possibly preliminary."""
    during = real_service.valuation("005930.KS", "pe", 5, "2026-08-05")
    record = during["sources"]["earnings_record"]
    later = real_service.valuation("005930.KS", "pe", 5, "2026-10-20")
    if samsung_statements_have_dart_times():
        assert record["period"] == "2026Q2" and record["preliminary"] is True and record["published"] == "2026-07-30 10:00"
        assert record["filing_url"].endswith("2026_2Q_conference_eng.pdf") and "figures_document" not in record  # the deck itself
        q2 = next(c for c in later["sources"]["components"] if c["period"] == "2026Q2")
        assert q2["value"] == 10849 and q2["first_published"] == "2026-07-30 10:00"  # the deck's EPS is the exact one: the statements change nothing
        sales = real_service.valuation("005930.KS", "ps", 5, "2026-10-20")
        revenue = next(c for c in sales["sources"]["components"] if c["period"] == "2026Q2" and c["item"] == "Revenue")
        assert revenue["first_published"] == "2026-08-14 16:54" and revenue["note"].endswith("first published as 171,500,000 (earnings call presentation)")
    else:
        assert record["period"] == "2026Q2" and record["preliminary"] is True and record["filing_url"] is None
        assert any("no recorded publication day" in w for w in during["warnings"])
    assert later["sources"]["earnings_record"]["preliminary"] is False and later["sources"]["earnings_record"]["filing_url"]


def test_providers_report_what_was_public_first(tmp_path):
    import json

    from valuation_monitor.providers.cninfo import CninfoProvider
    from valuation_monitor.providers.samsung import STATEMENTS_LAG_DAYS, SamsungIrProvider

    cn = tmp_path / "filings" / "000001.SZ"
    cn.mkdir(parents=True)
    (cn / "index.json").write_text(json.dumps([
        {"id": "1", "kind": "express", "year": 2025, "quarter": 4, "title": "2025 annual express report", "published": "2026-01-20T16:23:03", "url": "https://x/express.pdf", "file": "a.pdf"},
        {"id": "2", "kind": "report", "year": 2025, "quarter": 4, "title": "2025 annual report", "published": "2026-04-17T21:20:29", "url": "https://x/annual.pdf", "file": "b.pdf"},
    ]))
    assert CninfoProvider(None, tmp_path / "filings").release_info("000001.SZ") == {}  # the express report is a record of its own: nothing is early

    kr = tmp_path / "filings" / "005930.KS"
    kr.mkdir(parents=True)
    (kr / "index.json").write_text(json.dumps([
        {"year": 2026, "quarter": 2, "published": "2026-07-30T10:00:00", "url": "https://x/q2.pdf", "files": {}},
        {"year": 2026, "quarter": 3, "published": "2026-10-29T10:00:00", "url": "https://x/deck.pdf", "files": {}, "provisional": True},
    ]))
    info = SamsungIrProvider(None, tmp_path / "filings").release_info("005930.KS")
    assert list(info) == ["https://x/q2.pdf"] and info["https://x/q2.pdf"].document_published is None
    assert (info["https://x/q2.pdf"].public_by - info["https://x/q2.pdf"].first_published).days == STATEMENTS_LAG_DAYS


def test_a_stale_saved_cache_is_recomputed_in_memory_and_never_written(tmp_path, read_only_data):
    """The saved per-share tables are a cache of what the loader computes; if they differ (older job, other library version) the read-only server must not try to fix them."""
    import hashlib
    import sqlite3

    copy = tmp_path / "valuation.db"
    copy.write_bytes((ROOT / "data" / "valuation.db").read_bytes())
    with sqlite3.connect(copy) as conn:
        conn.execute("DELETE FROM ttm")
        conn.execute("DELETE FROM periods")
    before = hashlib.sha256(copy.read_bytes()).hexdigest()
    service = open_service(str(ROOT / "config.yaml"), str(ROOT / "data"), db_path=str(copy))
    failed = {s["symbol"]: s["error"] for s in service.list_stocks()["stocks"] if "error" in s and s["symbol"] in saved_symbols(service)}
    assert not failed, failed
    assert hashlib.sha256(copy.read_bytes()).hexdigest() == before


def test_advantech_publication_note_reaches_the_page_the_downloads_and_the_mcp_server(tmp_path, read_only_data):
    """Advantech's statements give only the board approval day; the note saying it is taken as after the close is shown wherever the
    publication time is: in the MCP server at once (the read-only service re-parses a layout whose saved parse results are older), and on the
    page and in the downloads once an update has saved the parse results (a normal run on a copy of the committed database)."""
    import dataclasses
    import io
    import zipfile

    from valuation_monitor.config import load_config
    from valuation_monitor.mcp_server import ValuationService
    from valuation_monitor.providers.advantech import PUBLISHED_NOTE
    from valuation_monitor.service import Monitor
    from valuation_monitor.web import create_app

    symbol = "2395.TW"
    config = load_config(str(ROOT / "config.yaml"))
    config = dataclasses.replace(config, stocks=[s for s in config.stocks if s.symbol == symbol])
    if symbol not in set(open_service(str(ROOT / "config.yaml"), str(ROOT / "data")).monitor.db.symbols("prices_final")):
        pytest.skip("no saved Advantech data")

    def mcp_shows_the_note(service: ValuationService) -> None:
        for metric, as_of in (("pe", None), ("ps", None), ("pb", None), ("pe", "2021-03-31")):
            lines = service.valuation(symbol, metric, as_of=as_of)["calculation"]["per_share_value"]
            assert any(line.startswith(PUBLISHED_NOTE) for line in lines), (metric, as_of, lines)

    mcp_shows_the_note(open_service(str(ROOT / "config.yaml"), str(ROOT / "data")))  # the committed database, as Cloud Run serves it

    copy = tmp_path / "valuation.db"
    copy.write_bytes((ROOT / "data" / "valuation.db").read_bytes())
    monitor = Monitor(config, ROOT / "data", tmp_path / "cache", offline=True, db_path=copy)
    [report] = monitor.analyze_all()  # the update saves the parse results, the per-period and the per-share tables
    assert report.error is None, report.error
    rows = monitor.earnings.ttm(symbol)
    assert len(rows) >= 40 and rows["published_note"].str.startswith(PUBLISHED_NOTE).all()

    app = create_app(monitor, cached_load_offline=True)
    app.testing = True
    client = app.test_client()
    assert PUBLISHED_NOTE in client.get(f"/stock/{symbol}/").get_data(as_text=True)
    ttm = client.get(f"/stock/{symbol}/download/ttm.csv").get_data(as_text=True)
    assert "Publication time note" in ttm.splitlines()[0] and ttm.count(PUBLISHED_NOTE) == len(rows)
    with zipfile.ZipFile(io.BytesIO(client.get(f"/stock/{symbol}/download/raw.zip").data)) as z:
        assert any(PUBLISHED_NOTE in z.read(n).decode("utf-8-sig") for n in z.namelist())

    reopened = open_service(str(ROOT / "config.yaml"), str(ROOT / "data"), db_path=str(copy))  # the MCP server on the database the update wrote
    mcp_shows_the_note(reopened)


@pytest.mark.skipif(not (ROOT / "data" / "filings" / "005930.KS" / "2026Q3_2026_3Q_conference_eng.pdf").exists(), reason="no saved Samsung 3Q 2026 deck")
def test_samsungs_equity_from_its_earnings_presentation_is_noted_as_an_estimate_until_the_statements(real_service):
    """The presentations give the total equity only: the owners' equity is estimated (kifrs.EQUITY_ESTIMATE_NOTE), noted in the PB calculation
    of the MCP answer, the per-share formulas (stock page, ttm.csv) and the sources, and replaced by the statements from their DART filing time."""
    from valuation_monitor.audit import explain
    from valuation_monitor.kifrs import EQUITY_ESTIMATE_NOTE

    before = real_service.valuation("005930.KS", "pb", 5, "2026-11-16")
    assert any(EQUITY_ESTIMATE_NOTE in line and "599,010,902" in line for line in before["calculation"]["per_share_value"])
    equity = [c for c in before["sources"]["components"] if c["item"].startswith("Equity attributable to owners")]
    assert [(c["value"], c.get("note")) for c in equity] == [(599010902.0, EQUITY_ESTIMATE_NOTE)]
    earnings = real_service._load(next(s for s in real_service.config.stocks if s.symbol == "005930.KS")).data.earnings
    detail = next(d for d in earnings.ttm_detail if str(d["published"]) == "2026-10-29 10:00")
    assert detail["equity_note"] == EQUITY_ESTIMATE_NOTE and any(EQUITY_ESTIMATE_NOTE in x for x in explain("book_value_per_share", detail))
    after = real_service.valuation("005930.KS", "pb", 5, "2026-11-17")
    assert EQUITY_ESTIMATE_NOTE not in str(after) and "605,443,984" in " ".join(after["calculation"]["per_share_value"])
    equity = [c for c in after["sources"]["components"] if c["item"].startswith("Equity attributable to owners")]
    assert [(c["value"], c["note"]) for c in equity] == [(605443984.0, "from the report published 2026-11-16 16:20; first published as 599,010,902 (earnings call presentation)")]
