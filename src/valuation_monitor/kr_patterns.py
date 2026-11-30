"""Korean-language patterns for reading the report names of Korean DART filings.

OpenDART (the open API of DART, the electronic disclosure system of the Korean Financial Supervisory Service) gives the names of the
filings in Korean only, so the patterns that recognise them have to be Korean too. This is the only module that contains Korean, and
none of it is ever displayed or saved: everything the user sees (notes, messages, index files) is English.
"""

from __future__ import annotations

import re

# The submission of the audit report to the Korea Exchange ("audit report submission"): the audited annual statements, filed some weeks
# before the annual business report. DART may show it with a prefix that does not make it a new filing: "attachment added" or
# "attachment corrected" (the same receipt number and day as the original).
AUDIT_SUBMISSION_RE = re.compile(r"^(?:\[(?:첨부추가|첨부정정)\])?\s*감사보고서제출\s*$")
# A prefix that only changes the attachments of a filing; the filing keeps its receipt number and day.
ATTACHMENT_PREFIX_RE = re.compile(r"^\[(?:첨부추가|첨부정정)\]")
# The periodic reports: annual business report, half-year report, quarterly report, with the end of the period, e.g. "(2024.03)".
PERIODIC_RE = re.compile(r"^(?:\[(?:첨부추가|첨부정정)\])?\s*(?:사업보고서|반기보고서|분기보고서)\s*\((?P<year>20\d\d)\.(?P<month>\d\d)\)\s*$")
