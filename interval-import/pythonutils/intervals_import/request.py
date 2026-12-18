"""request.json: the immutable description of one import request.

The box writes it with each snapshot (design-scheduled-import-fly.md,
"Snapshots and requests"). The runner binds these fields to the request's
progress row on the first attempt and refuses any later attempt or abandon
that names the same ID with different values.

    {
      "id": "2026-10-scheduled-20261104T063000Z",
      "month": "2026-10",
      "sites": ["hmce", "wlce"],
      "trigger": "scheduled",
      "created_at": "2026-11-04T06:30:00Z",
      "snapshot_digest": "<sha256 of manifest.json>",
      "accept_partial_sites": []
    }

accept_partial_sites lists omitted sites (not in "sites") whose PARTIAL month
the approved run plan accepted, for a site-only request. Unknown keys are
refused, so a typo can't be silently ignored. Stdlib only.
"""

from __future__ import annotations

import csv
import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")  # flows-db 0007's check
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
SITE_RE = re.compile(r"^[a-z0-9_]{1,32}$")
TRIGGERS = ("scheduled", "rerun")
KEYS = {"id", "month", "sites", "trigger", "created_at", "snapshot_digest",
        "accept_partial_sites"}

SITES_TSV = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "sites.tsv")


class RequestError(ValueError):
    """request.json is malformed or inconsistent."""


@dataclass(frozen=True)
class Request:
    id: str
    month: str
    sites: tuple[str, ...]
    trigger: str
    created_at: datetime
    snapshot_digest: str
    accept_partial_sites: tuple[str, ...] = ()

    @property
    def requested_at(self) -> str:
        """created_at as the canonical UTC string bound to the progress row."""
        return self.created_at.astimezone(UTC).isoformat()

    def binding(self) -> dict[str, Any]:
        """The fields bound in the request row's detail (month and snapshot
        digest have columns of their own)."""
        return {
            "trigger": self.trigger,
            "sites": list(self.sites),
            "accept_partial_sites": list(self.accept_partial_sites),
            "requested_at": self.requested_at,
        }


def _str_list(doc: dict[str, Any], key: str) -> list[str]:
    value = doc.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise RequestError(f"{key} must be a list of strings")
    return value


def parse(doc: Any, known_sites: set[str] | None = None) -> Request:
    """Validate a decoded request.json. With known_sites, every site named
    must be one of them."""
    if not isinstance(doc, dict):
        raise RequestError("request must be a JSON object")
    unknown = sorted(set(doc) - KEYS)
    if unknown:
        raise RequestError(f"unknown key(s): {', '.join(unknown)}")
    missing = sorted(KEYS - {"accept_partial_sites"} - set(doc))
    if missing:
        raise RequestError(f"missing key(s): {', '.join(missing)}")

    for key in ("id", "month", "trigger", "created_at", "snapshot_digest"):
        if not isinstance(doc[key], str) or not doc[key]:
            raise RequestError(f"{key} must be a non-empty string")
    if not ID_RE.match(doc["id"]):
        raise RequestError(f"invalid id {doc['id']!r}")
    if not MONTH_RE.match(doc["month"]):
        raise RequestError(f"invalid month {doc['month']!r} (expected YYYY-MM)")
    if doc["trigger"] not in TRIGGERS:
        raise RequestError(f"trigger must be one of {', '.join(TRIGGERS)}")
    try:
        created = datetime.fromisoformat(doc["created_at"].replace("Z", "+00:00"))
    except ValueError:
        raise RequestError(f"invalid created_at {doc['created_at']!r}") from None
    if created.tzinfo is None:
        raise RequestError("created_at must include a UTC offset")

    sites = _str_list(doc, "sites")
    partial = _str_list(doc, "accept_partial_sites")
    if not sites:
        raise RequestError("sites must name at least one site")
    for name, values in (("sites", sites), ("accept_partial_sites", partial)):
        if len(set(values)) != len(values):
            raise RequestError(f"{name} names a site twice")
        bad = [s for s in values if not SITE_RE.match(s)]
        if bad:
            raise RequestError(f"invalid site(s) in {name}: {', '.join(bad)}")
        if known_sites is not None:
            unknown_sites = sorted(set(values) - known_sites)
            if unknown_sites:
                raise RequestError(f"{name}: not in sites.tsv: {', '.join(unknown_sites)}")
    overlap = sorted(set(sites) & set(partial))
    if overlap:
        raise RequestError("accept_partial_sites may only name omitted sites; "
                           f"also requested: {', '.join(overlap)}")

    return Request(id=doc["id"], month=doc["month"], sites=tuple(sorted(sites)),
                   trigger=doc["trigger"], created_at=created.astimezone(UTC),
                   snapshot_digest=doc["snapshot_digest"],
                   accept_partial_sites=tuple(sorted(partial)))


def load(path: str, known_sites: set[str] | None = None) -> Request:
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except OSError as exc:
        raise RequestError(f"cannot read request {path}: {exc.strerror}") from None
    except json.JSONDecodeError as exc:
        raise RequestError(f"request {path} is not valid JSON: {exc.msg}") from None
    except UnicodeDecodeError:
        raise RequestError(f"request {path} is not UTF-8") from None
    return parse(doc, known_sites)


def _site_rows(path: str) -> list[list[str]]:
    rows = []
    with open(path, newline="") as fh:
        for row in csv.reader(fh, delimiter="\t"):
            if not row or row[0].startswith("#") or row[0] == "site":
                continue
            if len(row) < 5:
                raise RequestError(f"{path}: expected 5 columns, got {row!r}")
            rows.append(row)
    return rows


def load_sites(path: str = SITES_TSV) -> dict[str, str]:
    """site -> esco code, from sites.tsv (comments and the header skipped)."""
    return {row[0]: row[4] for row in _site_rows(path)}


def load_prefixes(path: str = SITES_TSV) -> dict[str, str]:
    """site -> the prefix of its published interval files (e.g. waterlilies)."""
    return {row[0]: row[3] for row in _site_rows(path)}
