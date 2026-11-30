"""The repository mirror (providers/mirror.py): when an official source refuses the request (HTTP 403, as the CVM open data and the SK Hynix
file server do on Google Cloud), the saved filings are taken from the repository. The refusal is simulated at the HTTP layer (the requests
session of the real HttpClient), and the mirror serves the filings saved in this repository (data/filings), so the files and indexes taken
from it must end up identical to them."""

import json
import shutil
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import pandas as pd
import pytest
import requests

from valuation_monitor.config import parse_config
from valuation_monitor.db import Database
from valuation_monitor.providers import cvm, http as http_module
from valuation_monitor.providers.cvm import CvmProvider
from valuation_monitor.providers.http import HttpClient
from valuation_monitor.providers.mirror import MIRROR_ENV, FilingsMirror, refused
from valuation_monitor.providers.skhynix import API, NOTES, SkHynixIrProvider
from valuation_monitor.service import Monitor
from valuation_monitor.store import EarningsStore

ROOT = Path(__file__).parent.parent
FILINGS = ROOT / "data" / "filings"
BASE = "https://raw.githubusercontent.com/owner/repo/main/data/filings"
CVM_HOSTS = {"dados.cvm.gov.br", "www.rad.cvm.gov.br", "rad.cvm.gov.br"}
CDN = "https://cdn.example/web"
SINCE = datetime(2010, 1, 1)


def response(url: str, status: int, content: bytes = b"") -> requests.Response:
    r = requests.Response()
    r.status_code, r._content, r.url = status, content, url
    r.reason = {200: "OK", 403: "Forbidden", 404: "Not Found"}.get(status, "")
    return r


class FakeSession:
    """The requests session of HttpClient: the listed official hosts refuse (403); the mirror serves the files under `mirror_root`;
    `answers` gives other URLs (a callable for the JSON API)."""

    def __init__(self, mirror_root: Path, refused_hosts: set[str], answers: dict | None = None):
        self.mirror_root, self.refused_hosts, self.answers = mirror_root, refused_hosts, answers or {}
        self.headers = {}
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append(url)
        if urlsplit(url).hostname in self.refused_hosts:
            return response(url, 403)
        if url.startswith(BASE + "/"):
            path = self.mirror_root / url[len(BASE) + 1:]
            return response(url, 200, path.read_bytes()) if path.is_file() else response(url, 404)
        answer = self.answers.get(url)
        if callable(answer):
            answer = answer(params)
        return response(url, 200, answer) if answer is not None else response(url, 404)


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(http_module.time, "sleep", lambda s: None)  # the retries of HttpClient


def client(tmp_path: Path, session: FakeSession) -> HttpClient:
    http = HttpClient(cache_dir=tmp_path / "cache")
    http.session = session
    return http


def files_of(folder: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(folder.iterdir()) if p.is_file()}


def filings_view(filings):
    return [(f.title, f.published, f.url, f.content, f.note, f.provisional, f.correction) for f in filings]


class Down:
    def get_bytes(self, url, **kwargs):
        raise requests.ConnectionError("offline")


# --- the mirror itself ---


def test_refused_is_only_a_403():
    assert refused(requests.HTTPError("403", response=response("https://x", 403)))
    assert not refused(requests.HTTPError("404", response=response("https://x", 404)))
    assert not refused(requests.HTTPError("no response"))
    assert not refused(requests.ConnectionError("down")) and not refused(ValueError("layout"))


def test_the_mirror_is_off_unless_set_and_never_on_github_actions(monkeypatch, capsys):
    monkeypatch.delenv(MIRROR_ENV, raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert FilingsMirror.from_env(HttpClient()) is None
    monkeypatch.setenv(MIRROR_ENV, BASE + "/")
    assert FilingsMirror.from_env(HttpClient()).base_url == BASE
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert FilingsMirror.from_env(HttpClient()) is None and "ignored on GitHub Actions" in capsys.readouterr().err
    monkeypatch.delenv("GITHUB_ACTIONS")
    monkeypatch.setenv(MIRROR_ENV, "http://example.com/filings")
    with pytest.raises(ValueError, match="https"):
        FilingsMirror.from_env(HttpClient())


def test_the_mirror_reads_only_file_names_of_a_symbol_folder():
    mirror = FilingsMirror(HttpClient(), BASE)
    assert mirror.url("tots3.sa", "index.json") == BASE + "/TOTS3.SA/index.json"
    for name in ("../config.yaml", "a/b.json", "", ".hidden"):
        with pytest.raises(ValueError):
            mirror.url("TOTS3.SA", name)


def test_the_monitor_gives_the_mirror_to_cvm_and_skhynix_only_when_set(tmp_path, monkeypatch):
    config = parse_config({"stocks": [{"symbol": "TOTS3.SA", "name": "TOTVS", "metrics": ["pe"]}]})
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv(MIRROR_ENV, raising=False)
    monitor = Monitor(config, data_dir=tmp_path, cache_dir=tmp_path / "cache")
    assert monitor.loader.cvm.mirror is None and monitor.loader.skhynix.mirror is None
    monkeypatch.setenv(MIRROR_ENV, BASE)
    monitor = Monitor(config, data_dir=tmp_path, cache_dir=tmp_path / "cache")
    assert monitor.loader.cvm.mirror.base_url == BASE and monitor.loader.skhynix.mirror is monitor.loader.cvm.mirror


def test_only_the_cloud_run_update_job_sets_the_mirror():
    script = (ROOT / "scripts" / "deploy-cloud.sh").read_text(encoding="utf-8")
    job = script[script.index("gcloud run jobs deploy valuation-update"):script.index('if [ "$WHAT" = all ] || [ "$WHAT" = web ]')]
    assert "VALUATION_FILINGS_MIRROR=${FILINGS_MIRROR}" in job and script.count("VALUATION_FILINGS_MIRROR=") == 1  # not the web page, not the MCP service
    assert "https://raw.githubusercontent.com/yun-zhsh/Watchlist-monitor/main/data/filings" in script
    for workflow in (ROOT / ".github" / "workflows").glob("*.yml"):
        assert MIRROR_ENV not in workflow.read_text(encoding="utf-8")


def test_no_filing_at_all_is_said_plainly(tmp_path):
    store = EarningsStore(tmp_path, Database(tmp_path / "valuation.db"))
    with pytest.raises(ValueError, match="No filing is available for 000660.KS"):
        store.load("000660.KS", [], pd.Series(dtype=float), fmt="skhynix_statements")


# --- CVM (TOTVS) ---

cvm_saved = pytest.mark.skipif(not (FILINGS / "TOTS3.SA" / "index.json").exists(), reason="no saved TOTVS documents")


@cvm_saved
def test_cvm_refused_takes_the_saved_documents_from_the_mirror(tmp_path, capsys):
    session = FakeSession(FILINGS, CVM_HOSTS)
    http = client(tmp_path, session)
    provider = CvmProvider(http, tmp_path / "filings", mirror=FilingsMirror(http, BASE))
    filings = provider.results_announcements("TOTS3.SA", SINCE, now=datetime(2026, 11, 28))
    err = capsys.readouterr().err
    assert "CVM refused the request" in err and "taken from the repository mirror" in err and "ERROR" not in err
    assert session.calls[0] == cvm.DATASETS["DFP"]  # the official source is asked first
    assert files_of(tmp_path / "filings" / "TOTS3.SA") == files_of(FILINGS / "TOTS3.SA")  # every extract, index.json and datasets.json, byte for byte

    copy = tmp_path / "saved"
    shutil.copytree(FILINGS / "TOTS3.SA", copy / "TOTS3.SA")
    expected = CvmProvider(Down(), copy).results_announcements("TOTS3.SA", SINCE, now=datetime(2026, 11, 28))
    assert filings_view(filings) == filings_view(expected)

    # the next update: nothing new in the mirror, so only its two indexes are read
    session.calls.clear()
    provider.results_announcements("TOTS3.SA", SINCE, now=datetime(2026, 11, 28))
    assert [c for c in session.calls if c.startswith(BASE)] == [BASE + "/TOTS3.SA/index.json", BASE + "/TOTS3.SA/datasets.json"]


@cvm_saved
def test_cvm_mirror_failures_are_per_document_and_retried(tmp_path, capsys):
    mirror_root = tmp_path / "mirror"
    shutil.copytree(FILINGS / "TOTS3.SA", mirror_root / "TOTS3.SA")
    index = json.loads((mirror_root / "TOTS3.SA" / "index.json").read_text(encoding="utf-8"))
    missing = index[3]["file"]
    (mirror_root / "TOTS3.SA" / missing).rename(tmp_path / missing)
    http = client(tmp_path, FakeSession(mirror_root, CVM_HOSTS))
    provider = CvmProvider(http, tmp_path / "filings", mirror=FilingsMirror(http, BASE))
    filings = provider.results_announcements("TOTS3.SA", SINCE, now=datetime(2026, 11, 28))
    err = capsys.readouterr().err
    assert err.count("ERROR") == 1 and f"ERROR TOTS3.SA: {index[3]['title']} ({missing}) cannot be read from the repository mirror" in err
    folder = tmp_path / "filings" / "TOTS3.SA"
    assert len(filings) == len(index) - 1 and not (folder / "datasets.json").exists()  # not complete: datasets.json is not taken over yet
    assert [e["document_id"] for e in json.loads((folder / "index.json").read_text())] == [e["document_id"] for e in index if e["file"] != missing]

    (tmp_path / missing).rename(mirror_root / "TOTS3.SA" / missing)
    provider.results_announcements("TOTS3.SA", SINCE, now=datetime(2026, 11, 28))
    assert files_of(folder) == files_of(FILINGS / "TOTS3.SA")


def test_cvm_other_errors_and_no_mirror_behave_as_before(tmp_path):
    session = FakeSession(FILINGS, CVM_HOSTS)
    http = client(tmp_path, session)
    with pytest.raises(requests.HTTPError, match="403"):  # without the mirror, a refusal is an error as before
        CvmProvider(http, tmp_path / "filings").results_announcements("TOTS3.SA", SINCE, now=datetime(2026, 11, 28))
    session.refused_hosts = set()  # the open data answers 404: not a refusal, so the mirror is not asked
    session.calls.clear()
    with pytest.raises(requests.HTTPError, match="404"):
        CvmProvider(http, tmp_path / "filings", mirror=FilingsMirror(http, BASE)).results_announcements("TOTS3.SA", SINCE, now=datetime(2026, 11, 28))
    assert not [c for c in session.calls if c.startswith(BASE)]


def test_cvm_refused_with_an_unreadable_mirror_says_both(tmp_path):
    http = client(tmp_path, FakeSession(tmp_path / "empty-mirror", CVM_HOSTS))
    with pytest.raises(RuntimeError, match="CVM refused the request .* and the repository mirror cannot be read"):
        CvmProvider(http, tmp_path / "filings", mirror=FilingsMirror(http, BASE)).results_announcements("TOTS3.SA", SINCE, now=datetime(2026, 11, 28))


# --- SK Hynix ---

hynix_saved = pytest.mark.skipif(not (FILINGS / "000660.KS" / "index.json").exists(), reason="no saved SK Hynix quarters")


@hynix_saved
def test_skhynix_website_refused_takes_every_saved_quarter_from_the_mirror(tmp_path, capsys):
    session = FakeSession(FILINGS, {"homeapi.skhynix.com"})
    http = client(tmp_path, session)
    provider = SkHynixIrProvider(http, tmp_path / "filings", mirror=FilingsMirror(http, BASE))
    filings = provider.results_announcements("000660.KS", datetime(2014, 1, 1))
    err = capsys.readouterr().err
    assert "refused the request" in err and "ERROR" not in err
    assert files_of(tmp_path / "filings" / "000660.KS") == files_of(FILINGS / "000660.KS")

    copy = tmp_path / "saved"
    shutil.copytree(FILINGS / "000660.KS", copy / "000660.KS")
    expected = SkHynixIrProvider(Down(), copy).results_announcements("000660.KS", datetime(2014, 1, 1))
    assert filings_view(filings) == filings_view(expected)


def board(entries):
    return {"filePath": CDN, "list": entries}


def hynix_session(mirror_root: Path, with_q3_report: bool = False) -> FakeSession:
    """The JSON API answers; the file server refuses everything."""
    calls = [
        {"title": f"SK hynix FY2026 Q{q} Earnings Results", "eventDate": when, "fileName1": f"{q}Q26_Earnings Presentation_ENG.pdf", "fileUrl1": f"/attach/deck2026{q}.pdf"}
        for q, when in ((2, "Jul 29, 2026/ 9:00 AM KST"), (3, "Oct 28, 2026/ 9:00 AM KST"))
    ]
    files = {"fileName1": "SK hynix_2026_2Q_Consolidated.pdf", "fileUrl1": "/attach/r2.pdf"}
    if with_q3_report:
        files |= {"fileName2": "SK hynix_2026_3Q_Consolidated.pdf", "fileUrl2": "/attach/r3.pdf"}
    reports = [{"title": "2026 Audit(Review) Report", **files}]
    answers = {API: lambda params: json.dumps(board(calls if params["bcode"] == 105 else reports)).encode()}
    return FakeSession(mirror_root, {"cdn.example"}, answers)


DART_RECORDS = {
    q: {"rcept_no": f"202608140{q}0001", "filed": f"2026-{8 if q == 2 else 11}-14T16:30:00", "timed": True, "kind": "quarterly report",
        "note": f"the exact figures count from the filing of the Korean quarterly report on DART (2026-{8 if q == 2 else 11}-14 16:30 Korea time, receipt number 202608140{q}0001)"}
    for q in (2, 3)
}


def mirror_entry(quarter: int, kind: str, provisional: bool = False) -> dict:
    when = {2: "2026-07-29T09:00:00", 3: "2026-10-28T09:00:00"}[quarter]
    url = CDN + (f"/attach/r{quarter}.pdf" if kind == "report" else f"/attach/deck2026{quarter}.pdf")
    entry = {"year": 2026, "quarter": quarter, "published": when, "time_note": NOTES["website"], "presentation": CDN + f"/attach/deck2026{quarter}.pdf",
             "kind": kind, "url": url, "file": f"2026Q{quarter}_{kind}.pdf"}
    return entry | ({"provisional": provisional} if kind == "presentation" else {"dart": DART_RECORDS[quarter]})


def write_mirror(root: Path, entries: list[dict]) -> Path:
    folder = root / "000660.KS"
    folder.mkdir(parents=True, exist_ok=True)
    for e in entries:
        (folder / e["file"]).write_bytes(f"%PDF excerpt {e['file']}".encode())
    (folder / "index.json").write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")
    return folder


def test_skhynix_refused_file_is_taken_from_the_mirror_quarter_by_quarter(tmp_path, capsys):
    """The Cloud Run job: the file server refuses, and the job has no DART key: documents and DART filing times come from the mirror."""
    mirror_root = tmp_path / "mirror"
    q2 = [mirror_entry(2, "presentation"), mirror_entry(2, "report")]
    mirrored = write_mirror(mirror_root, q2)  # the workflow has not saved the third quarter yet
    http = client(tmp_path, hynix_session(mirror_root))
    provider = SkHynixIrProvider(http, tmp_path / "filings", tmp_path / "no-list.csv", mirror=FilingsMirror(http, BASE))
    filings = provider.results_announcements("000660.KS", datetime(2014, 1, 1))
    err = capsys.readouterr().err
    assert "2026Q2 report refused by the IR website" in err and "2026Q2_report.pdf taken from the repository mirror" in err
    assert "2026Q2 DART filing time taken from the repository mirror" in err and "WARNING" not in err
    assert "ERROR 000660.KS: 2026Q3 presentation cannot be read" in err and "nor taken from the repository mirror" in err and err.count("ERROR") == 1
    folder = tmp_path / "filings" / "000660.KS"
    assert [(f.title, f.published, f.provisional, f.correction) for f in filings] == [
        ("SK Hynix 2026 Q2 earnings presentation", pd.Timestamp("2026-07-29 09:00"), True, False),
        ("SK Hynix 2026 Q2 consolidated financial statements", pd.Timestamp("2026-08-14 16:30"), False, True),
    ]
    assert files_of(folder) == files_of(mirrored)

    # the workflow saves the third quarter's presentation (provisional): taken on the next update
    write_mirror(mirror_root, [*q2, mirror_entry(3, "presentation", provisional=True)])
    filings = provider.results_announcements("000660.KS", datetime(2014, 1, 1))
    assert [f.provisional for f in filings] == [True, False, True] and files_of(folder) == files_of(mirrored)

    # unchanged in the mirror: the saved presentation is kept as it is
    capsys.readouterr()
    provider.results_announcements("000660.KS", datetime(2014, 1, 1))
    assert (folder / "2026Q3_presentation.pdf").exists() and "taken from the repository mirror" not in capsys.readouterr().err

    # the report comes out and the workflow saves it next to the presentation: so does the job, with the same index
    write_mirror(mirror_root, [*q2, mirror_entry(3, "presentation"), mirror_entry(3, "report")])
    http = client(tmp_path / "later", hynix_session(mirror_root, with_q3_report=True))  # (a new request cache: the board has changed)
    provider = SkHynixIrProvider(http, tmp_path / "filings", tmp_path / "no-list.csv", mirror=FilingsMirror(http, BASE))
    filings = provider.results_announcements("000660.KS", datetime(2014, 1, 1))
    assert [(f.provisional, f.correction) for f in filings] == [(True, False), (False, True), (True, False), (False, True)]
    assert files_of(folder) == files_of(mirrored)
    assert json.loads((folder / "index.json").read_text(encoding="utf-8")) == json.loads((mirrored / "index.json").read_text(encoding="utf-8"))


def test_skhynix_no_filing_available_is_said_plainly(tmp_path, capsys):
    http = client(tmp_path, hynix_session(tmp_path / "empty-mirror"))
    with pytest.raises(RuntimeError, match="no SK Hynix filing is available: none is saved, and 2 quarters could not be downloaded or read"):
        SkHynixIrProvider(http, tmp_path / "filings", tmp_path / "no-list.csv").results_announcements("000660.KS", datetime(2014, 1, 1))
    assert capsys.readouterr().err.count("ERROR 000660.KS") == 2
    with pytest.raises(RuntimeError, match="no SK Hynix filing is available"):  # likewise when the mirror has nothing either
        SkHynixIrProvider(http, tmp_path / "filings", tmp_path / "no-list.csv", mirror=FilingsMirror(http, BASE)).results_announcements("000660.KS", datetime(2014, 1, 1))
