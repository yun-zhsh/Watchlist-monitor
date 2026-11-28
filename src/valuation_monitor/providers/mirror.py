"""The repository mirror: the filings the GitHub workflow saved, fetched from the repository when an official source refuses the request.

Some official sources refuse requests from cloud data centres (HTTP 403): the CVM open data and the SK Hynix file server answer the GitHub-hosted
runners of the scheduled workflow but not Google Cloud. The workflow commits what it downloads to data/filings/<symbol>/ on the main branch, so the
Cloud Run update job can take the same files from there: the same official originals (or the same excerpts and extracts of them), with the same
file names, bytes and index entries (publication times and notes), arriving through the repository at most a few hours after GitHub.

It is used only when the setting below names the mirror (scripts/deploy-cloud.sh sets it on the Cloud Run update job, and only there), and only
when the official host answers 403 Forbidden; any other error is handled as without the mirror. The scheduled workflow never uses it: it is the
source of the mirror, and the mirror is switched off on GitHub Actions even when the setting is present.

Settings (environment variables):
  VALUATION_FILINGS_MIRROR  the base URL of the saved filings in the repository, e.g.
                            https://raw.githubusercontent.com/yun-zhsh/Watchlist-monitor/main/data/filings (no token: the repository is public)
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import requests

from valuation_monitor.providers.http import HttpClient

MIRROR_ENV = "VALUATION_FILINGS_MIRROR"


def refused(error: BaseException) -> bool:
    """Whether the error is the official source refusing the request (HTTP 403 Forbidden): the only case the mirror is used for."""
    return isinstance(error, requests.HTTPError) and error.response is not None and error.response.status_code == 403


class FilingsMirror:
    def __init__(self, http: HttpClient, base_url: str):
        self.http = http
        self.base_url = base_url.rstrip("/")

    @classmethod
    def from_env(cls, http: HttpClient) -> "FilingsMirror | None":
        """The mirror named by VALUATION_FILINGS_MIRROR; None when it is not set, or on GitHub Actions (the workflow is the mirror's source)."""
        url = os.environ.get(MIRROR_ENV, "").strip()
        if not url:
            return None
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"{MIRROR_ENV} is ignored on GitHub Actions: the scheduled workflow downloads from the official sources only", file=sys.stderr)
            return None
        if not url.startswith("https://"):
            raise ValueError(f"{MIRROR_ENV} must be an https:// URL, not {url!r}")
        return cls(http, url)

    def url(self, symbol: str, name: str) -> str:
        if not name or Path(name).name != name or name.startswith("."):
            raise ValueError(f"not a file name of the saved filings: {name!r}")
        return f"{self.base_url}/{symbol.upper()}/{name}"

    def read_json(self, symbol: str, name: str = "index.json"):
        """A saved index (index.json, CVM's datasets.json) of the mirror; always downloaded again (it changes with every update)."""
        return json.loads(self.http.get_bytes(self.url(symbol, name), cache=False))

    def copy(self, symbol: str, folder: Path, name: str) -> Path:
        """Download one saved file of the mirror and write it, byte for byte, under the same name in `folder`."""
        url = self.url(symbol, name)
        content = self.http.get_bytes(url, cache=False)
        if not content:
            raise ValueError(f"{url} is empty")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_bytes(content)
        print(f"{symbol}: {name} taken from the repository mirror ({url})", file=sys.stderr)
        return path
