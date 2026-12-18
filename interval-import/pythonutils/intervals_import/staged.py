"""Hard checks on a site's staged (melted) interval rows, before any DB write.

A staged file is one melt output, `register-interval-hh-*-<YYYY>M<MM>.csv`,
with the header `register_id,timestamp,kwh` and one row per register and
half-hour. Today's guards only check that melted files exist and have no
blank register_id, so a header-only melt passes. These checks fail a site
when:

  - it has no data rows at all;
  - a file's header isn't exactly register_id,timestamp,kwh;
  - a register_id isn't a UUID;
  - a timestamp isn't a UTC half-hour inside the month;
  - a kwh isn't a finite number;
  - the same (register_id, timestamp) is staged twice;
  - (checked by the runner, which needs the DB) a register doesn't belong to
    the site, or isn't mapped to a circuit (flows.circuit_register) at the
    row's timestamp.

A file with no data rows is only a warning: a site can have no meters of one
nature. Short meters (per-meter gaps) stay warnings; verify reports them.

Design: design-scheduled-import-fly.md, "Shared monthly workflow", step 3
("Stage and validate every site"). Stdlib only.
"""

import csv
import glob
import math
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

HEADER = ["register_id", "timestamp", "kwh"]
MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
# how many example problems to keep per kind; counts are always exact
EXAMPLES = 5


def parse_month(month: str) -> date:
    """'2026-10' -> date(2026, 10, 1)."""
    m = MONTH_RE.match(month or "")
    if not m:
        raise ValueError(f"invalid month {month!r} (expected YYYY-MM)")
    return date(int(m.group(1)), int(m.group(2)), 1)


def check_completed(month: str, today: date | None = None) -> date:
    """The month's first day, if the month is over (UTC); else ValueError.
    A partly imported current month would look imported to discover, and
    its remaining days would be missed."""
    first = parse_month(month)
    today = today or datetime.now(UTC).date()
    if first >= today.replace(day=1):
        raise ValueError(f"{month} is not a completed month (current month is {today:%Y-%m})")
    return first


def month_token(month: str) -> str:
    """'2026-10' -> '2026M10', the suffix in interval and melted file names."""
    first = parse_month(month)
    return f"{first.year}M{first.month:02d}"


def month_range(first: date) -> tuple[datetime, datetime]:
    """[start, end) of the month as UTC datetimes."""
    nxt = date(first.year + first.month // 12, first.month % 12 + 1, 1)
    return (datetime(first.year, first.month, 1, tzinfo=UTC),
            datetime(nxt.year, nxt.month, 1, tzinfo=UTC))


def staged_files(directory: str, month: str) -> list[str]:
    """The melted files for the month in a directory, sorted."""
    pattern = os.path.join(directory, f"register-interval-hh-*{month_token(month)}*.csv")
    return sorted(glob.glob(pattern))


@dataclass
class StagedSite:
    """What a site's staged files hold, and what is wrong with them."""

    files: list[str]
    rows: int = 0
    registers: set[str] = field(default_factory=set)
    rows_per_file: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def summary(self) -> dict[str, object]:
        return {
            "files": [os.path.basename(f) for f in self.files],
            "rows": self.rows,
            "registers": len(self.registers),
            "errors": self.errors,
            "warnings": self.warnings,
        }


class _Problems:
    """Counts problems by kind, keeping a few examples of each."""

    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.examples: dict[str, list[str]] = {}

    def add(self, kind: str, example: str) -> None:
        self.counts[kind] = self.counts.get(kind, 0) + 1
        if len(self.examples.setdefault(kind, [])) < EXAMPLES:
            self.examples[kind].append(example)

    def messages(self) -> list[str]:
        return [f"{n} {kind}: {'; '.join(self.examples[kind])}"
                for kind, n in self.counts.items()]


def _check_timestamp(text: str, start: datetime, end: datetime) -> str | None:
    """None if text is a UTC half-hour in [start, end), else the reason."""
    try:
        ts = datetime.fromisoformat(text)
    except ValueError:
        return "an unparseable timestamp"
    if ts.tzinfo is None or ts.utcoffset() != timedelta(0):
        return "a timestamp not in UTC"
    if not start <= ts < end:
        return "a timestamp outside the month"
    if ts.minute not in (0, 30) or ts.second or ts.microsecond:
        return "a timestamp not on a half-hour"
    return None


def check_site(files: list[str], month: str) -> StagedSite:
    """Check a site's staged files for one month (no DB)."""
    start, end = month_range(parse_month(month))
    site = StagedSite(files=list(files))
    problems = _Problems()
    seen: set[tuple[str, str]] = set()

    if not files:
        site.errors.append("no staged files")
        return site

    for path in files:
        name = os.path.basename(path)
        n = 0
        with open(path, newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader, None)
            if header != HEADER:
                site.errors.append(f"{name}: header {header!r}, expected {HEADER!r}")
                site.rows_per_file[name] = 0
                continue
            for lineno, row in enumerate(reader, start=2):
                where = f"{name}:{lineno}"
                if len(row) != 3:
                    problems.add("rows without 3 fields", where)
                    continue
                register_id, ts_text, kwh_text = row
                try:
                    register_id = str(uuid.UUID(register_id))
                except ValueError:
                    problems.add("rows with a bad register_id", f"{where} {register_id!r}")
                    continue
                reason = _check_timestamp(ts_text, start, end)
                if reason:
                    problems.add(f"rows with {reason}", f"{where} {ts_text!r}")
                    continue
                try:
                    kwh = float(kwh_text)
                except ValueError:
                    kwh = math.nan
                if not math.isfinite(kwh):
                    problems.add("rows with a bad kwh", f"{where} {kwh_text!r}")
                    continue
                key = (register_id, datetime.fromisoformat(ts_text).isoformat())
                if key in seen:
                    problems.add("duplicate (register_id, timestamp) rows", f"{where} {key[0]} {ts_text}")
                    continue
                seen.add(key)
                site.registers.add(register_id)
                n += 1
        site.rows_per_file[name] = n
        site.rows += n
        if n == 0:
            site.warnings.append(f"{name}: no data rows")

    site.errors.extend(problems.messages())
    if site.rows == 0 and not site.errors:
        site.errors.append("no data rows in any staged file")
    return site
