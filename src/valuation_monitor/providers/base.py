"""Filing data structure shared by all disclosure channels."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from pathlib import Path

import pandas as pd


@dataclass
class Filing:
    title: str
    published: pd.Timestamp  # local time of the exchange (no timezone)
    url: str
    content: bytes  # the filing itself: PDF for HKEX, HTML for the SEC
    attachments: dict[str, bytes] = field(default_factory=dict)  # other files of the same filing (e.g. Samsung's balance sheet)
    provisional: bool = False  # preliminary data (e.g. Samsung earnings call presentation), replaced when the official report is out
    note: str = ""  # explanation of the publication time etc. (e.g. what an annual report replaces, see early_and_exact)
    supplement: bool = False  # a supplementary document of results parsed from other filings (XP's press release): only its Non-GAAP EPS is read
    correction: bool = False  # a later filing of the same period whose figures replace the earlier one's from its own publication on: a corrected reissue (a Japanese Kessan Tanshin), or the exact figures after a provisional filing (see early_and_exact)


def early_and_exact(early: Filing, exact: Filing, early_kind: str) -> list[Filing]:
    """The records of an early, provisional filing (an express report) and the later document with the exact figures of the same period.

    Strict point in time, the only rule built: the early filing is a provisional record from its own publication time, and the exact
    document a correction from its own time on (see filings.build_history: each figure it changes notes "first published as X (<early_kind>)").
    An early filing published no earlier than the exact document adds nothing: only the exact document is kept.

    This is the one place that pairs the two. A planned setting could instead give the exact figures the early time (one record, as
    before); it would be decided here, and the saved parse results would then have to be keyed by it as well.
    """
    if early.published >= exact.published:
        return [exact]
    note = f"exact figures from the {exact.title} published {exact.published:%Y-%m-%d %H:%M}; until then those of the {early_kind} published {early.published:%Y-%m-%d %H:%M}"
    return [replace(early, provisional=True), replace(exact, correction=True, note="; ".join(x for x in (exact.note, note) if x))]


@dataclass(frozen=True)
class Release:
    """A record whose figures came from a document published later than the record's publication time.

    The publication time of a record is when its figures first became public (an express report, an earnings call presentation); when the
    official document came out later, its more exact figures replaced the first ones but the time stayed. For asking "what was public on day X"
    that matters: between `first_published` and `public_by` the document the record links to may not have existed yet.
    """

    first_published: pd.Timestamp  # when the figures first became public
    first_kind: str  # what was public then, e.g. "express report"
    first_url: str | None  # that document, if it is on record
    document_published: pd.Timestamp | None  # when the document the figures come from was published; None if not recorded
    public_by: pd.Timestamp  # the document is public from this time on: document_published, or an upper bound when that is not recorded


def save_index(path: Path, index: list[dict]) -> bool:
    """Write a provider's index.json only if its content changed. Returns whether it was written.

    Reading the saved filings must work where nothing can be written (the read-only bucket mount of the MCP service), and an unchanged
    index is not a change to commit either.
    """
    text = json.dumps(index, ensure_ascii=False, indent=2) + "\n"
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return True
