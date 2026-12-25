"""Lane outcomes — evaluate each lane's `expect:` against what it actually produced (okengine#892).

`lane_expect.py` defines and validates the `expect:` shapes. This module judges them. It reads no
files itself: fleet-health hands it the lane's run records, receipts, artifact ages and a page-type
lookup, so every judgment here is a pure function of evidence and can be tested on real record
shapes.

Rules that come from incidents, not taste:

* **Attribute by lane, never by namespace population.** Three lanes write `briefings/`. Counting the
  namespace would have shown a weekly lane "meeting" for the 16 weeks it wrote nothing while the
  daily lane kept the namespace busy. Only writes in THIS lane's own run records count.
* **Any run without a write is an idle run, whatever its status.** The same gate skip was recorded
  as `succeeded` one week and `failed` ("requires at least one verified write") the next. A run
  record carries no wakeAgent flag, so a skip cannot be told apart from a starved or failed run;
  this does not pretend to.
* **Retention is not history.** Records start when the deployment began keeping them, so an empty
  record set reads `unknown`, and "nothing in the retained records" names how far back they go
  instead of claiming the lane never produced.
* **A script lane is judged by its corpus-journal writer** (okengine#1127). Its run records carry
  no writes, so a `no_agent` lane that declares `produces.writer` is judged from the committed
  journal entries of that writer instead. Without one it stays `unknown`.
* **Missing evidence is `unknown`, never `not producing`.** A script lane records no writes, a
  per-selected-item lane records its writes only in receipts, and a write whose page cannot be
  found has no known type. Each says so.

Outcomes never raise the fleet's red/orange state and never wake anyone (#889: no new alerts). The
dashboard section and the metrics are the whole signal.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Iterable, Iterator

# Worst first: the order the dashboard sorts by.
STATES = ("not-producing", "never-met", "under", "unknown", "meeting", "undeclared")
_RANK = {state: rank for rank, state in enumerate(STATES)}
ICON = {"not-producing": "🔴", "never-met": "🔴", "under": "🟠", "unknown": "⚪",
        "meeting": "🟢", "undeclared": "▫️"}
LABEL = {"not-producing": "not producing", "never-met": "never met", "under": "under",
         "unknown": "unknown", "meeting": "meeting", "undeclared": "undeclared"}
_WINDOW = re.compile(r"^([1-9][0-9]*)([hdwx])\Z")
_UNIT_S = {"h": 3600.0, "d": 86400.0, "w": 604800.0}
# A drain made progress when items left its queue. A deferred, failed or undisposed item did not.
_PROGRESS_COUNTS = ("accepted", "updated", "merged", "duplicate")
DEFAULT_MAX_STALLED_RUNS = 3


@dataclass
class Outcome:
    state: str
    detail: str
    last_met: float | None = None        # unix time this lane last produced, when known
    shapes: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        out = {"state": self.state, "detail": self.detail}
        if self.last_met is not None:
            out["last_met"] = _date(self.last_met)
        return out


class Replayable:
    """An iterator that several shape evaluators can each read from the start.

    Run records are read lazily, newest first: an evaluator stops as soon as its answer is decided,
    and nothing past that point is ever loaded."""

    def __init__(self, source: Iterable):
        self._source: Iterator = iter(source)
        self._seen: list = []

    def __iter__(self):
        index = 0
        while True:
            if index < len(self._seen):
                yield self._seen[index]
            else:
                try:
                    item = next(self._source)
                except StopIteration:
                    return
                self._seen.append(item)
                yield item
            index += 1


def _date(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def window_seconds(spec: str, interval: float | None) -> float | None:
    """Seconds in a window like `7d` or `3x` (3 × the lane's cadence). None when undecidable."""
    match = _WINDOW.match(spec) if isinstance(spec, str) else None
    if not match:
        return None
    count, unit = int(match.group(1)), match.group(2)
    if unit == "x":
        return count * interval if interval else None
    return count * _UNIT_S[unit]


def parse_time(value) -> float | None:
    """Unix time from a run record's ISO timestamp, or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.timestamp()


def _ended(records: Iterable[dict]) -> Iterator[tuple[float, dict]]:
    """(start time, record) for finished runs, newest first. A run still going proves nothing."""
    for record in records:
        if not isinstance(record, dict) or not record.get("ended_at"):
            continue
        started = parse_time(record.get("started_at"))
        if started is not None:
            yield started, record


def _write_paths(record: dict) -> list[str]:
    writes = record.get("writes")
    if not isinstance(writes, list):
        return []
    paths = []
    for write in writes:
        path = write.get("path") if isinstance(write, dict) else None
        if isinstance(path, str) and path.strip():
            path = path.strip().lstrip("/")
            paths.append(path[len("wiki/"):] if path.startswith("wiki/") else path)
    return paths


def _write_evidence_gap(lane: dict) -> str | None:
    """Why this lane's run records cannot show its writes, or None when they can."""
    if lane.get("no_agent"):
        return ("a script lane: its run records carry no writes; declare produces.writer to judge "
                "it from the corpus journal")
    completion = (lane.get("output_contract") or {}).get("completion")
    if completion not in (None, "run"):
        return f"completion {completion!r}: its writes are recorded in receipts, not run records"
    return None


def _matches(path: str, spec: dict, page_type: Callable[[str], str | None]) -> bool | None:
    """Whether one written path counts toward `produces`; None when its type is unknown."""
    namespace = spec.get("namespace")
    if namespace and path.split("/", 1)[0] != namespace:
        return False
    wanted = spec.get("type")
    if not wanted:
        return True
    found = page_type(path)
    return None if found is None else found == wanted


def journal_records(entries: Iterable[dict], writer: str) -> list[dict]:
    """Run-record-shaped evidence from one writer's committed corpus-journal entries, newest first.

    Each committed publication becomes a finished "run" whose writes are its affected paths, so
    `evaluate_produces` judges a script lane exactly as it judges an agent lane's run records."""
    out = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("writer") != writer \
                or entry.get("status") != "committed":
            continue
        started = entry.get("started_at")
        if parse_time(started) is None:
            continue
        paths = [item.get("path") for item in entry.get("affected_paths") or []
                 if isinstance(item, dict) and item.get("after_sha256")]
        out.append({"started_at": started, "ended_at": entry.get("finished_at") or started,
                    "writes": [{"path": path} for path in paths if isinstance(path, str)]})
    out.sort(key=lambda record: parse_time(record["started_at"]), reverse=True)
    return out


def evaluate_produces(spec: dict, lane: dict, records: Iterable[dict], now: float,
                      interval: float | None,
                      page_type: Callable[[str], str | None],
                      journal: Iterable[dict] = ()) -> Outcome:
    gap = _write_evidence_gap(lane)
    from_journal = bool(gap and lane.get("no_agent") and spec.get("writer"))
    if from_journal:
        records, gap = journal_records(journal, spec["writer"]), None
    if gap:
        return Outcome("unknown", f"produces: {gap}")
    window = window_seconds(spec.get("per", ""), interval)
    if window is None:
        return Outcome("unknown", f"produces: window {spec.get('per')!r} has no known cadence")
    need = int(spec.get("at_least") or 1)
    start = now - window
    produced: set[str] = set()
    unresolved = 0
    last_met = None
    oldest = None
    for started, record in _ended(records):
        oldest = started
        for path in _write_paths(record):
            hit = _matches(path, spec, page_type)
            if hit is None and started >= start:
                unresolved += 1
            elif hit:
                if last_met is None:
                    last_met = started
                if started >= start:
                    produced.add(path)
            if from_journal and len(produced) >= need:
                break                         # met: reading more page types cannot change it
        if (from_journal and len(produced) >= need) or (started < start and last_met is not None):
            break                             # the window is counted and the last production found
    what = spec.get("namespace") or spec.get("type")
    per = spec.get("per")
    if oldest is None:
        return Outcome("unknown", "produces: no finished run on record")
    if len(produced) >= need:
        return Outcome("meeting", f"{len(produced)} {what} page(s) in {per} (needs {need})",
                       last_met)
    if unresolved:
        return Outcome("unknown", f"produces: {unresolved} write(s) in {per} whose page type could "
                                  f"not be read", last_met)
    if produced:
        return Outcome("under", f"{len(produced)} of {need} {what} page(s) in {per}", last_met)
    if last_met is not None:
        return Outcome("not-producing", f"no {what} page since {_date(last_met)} (needs {need} "
                                        f"per {per})", last_met)
    if oldest > start:
        return Outcome("unknown", f"produces: run records begin {_date(oldest)}, inside the "
                                  f"first {per} window")
    return Outcome("not-producing", f"no {what} page in any retained run record (records begin "
                                    f"{_date(oldest)})")


def evaluate_may_idle(spec: dict, lane: dict, records: Iterable[dict]) -> Outcome:
    gap = _write_evidence_gap(lane)
    if gap:
        return Outcome("unknown", f"may_idle: {gap}")
    limit = int(spec.get("max_idle_runs") or 1)
    streak = 0
    since = None
    for started, record in _ended(records):
        if _write_paths(record):
            break
        streak += 1
        since = started
    else:
        if since is None:
            return Outcome("unknown", "may_idle: no finished run on record")
        if streak >= limit:
            return Outcome("under", f"{streak} consecutive runs without a write — every retained "
                                    f"run since {_date(since)} (allows {limit})")
        return Outcome("meeting", f"{streak} run(s) without a write (allows {limit})")
    if streak >= limit:
        return Outcome("under", f"{streak} consecutive runs without a write since {_date(since)} "
                                f"(allows {limit})")
    return Outcome("meeting", f"{streak} run(s) without a write since the last write "
                              f"(allows {limit})")


def evaluate_maintains(spec: dict, artifact_mtime: float | None, now: float,
                       interval: float | None) -> Outcome:
    artifact = spec.get("artifact")
    window = window_seconds(spec.get("max_age", ""), interval)
    if window is None:
        return Outcome("unknown", f"maintains: max_age {spec.get('max_age')!r} has no known cadence")
    if artifact_mtime is None:
        return Outcome("never-met", f"{artifact} does not exist")
    age = now - artifact_mtime
    if age > window:
        return Outcome("not-producing", f"{artifact} not refreshed since {_date(artifact_mtime)} "
                                        f"(max age {spec.get('max_age')})", artifact_mtime)
    return Outcome("meeting", f"{artifact} refreshed {_date(artifact_mtime)}", artifact_mtime)


def _receipt_counts(receipt: dict) -> dict | None:
    """A receipt's disposition counts, or None when the receipt is not evidence.

    A failed receipt (e.g. "selection manifest unavailable") carries all-zero counts. Read as data
    it says "selected nothing — the queue is empty"; it actually says the run never looked."""
    if not isinstance(receipt, dict) or receipt.get("valid") is False:
        return None
    if receipt.get("state") == "failed":
        return None
    counts = receipt.get("counts")
    return counts if isinstance(counts, dict) else None


def evaluate_drains(spec: dict, receipts: Iterable[dict]) -> Outcome:
    limit = int(spec.get("max_stalled_runs") or DEFAULT_MAX_STALLED_RUNS)
    stalled = 0
    seen = 0
    for receipt in receipts:
        counts = _receipt_counts(receipt)
        if counts is None:
            continue
        seen += 1
        selected = int(counts.get("selected") or 0)
        progress = sum(int(counts.get(key) or 0) for key in _PROGRESS_COUNTS)
        if selected == 0 or progress:
            break
        stalled += 1
    if not seen:
        return Outcome("unknown", "drains: no valid receipt, so the backlog is not measured")
    if stalled >= limit:
        return Outcome("under", f"{stalled} consecutive runs selected work and cleared none "
                                f"(allows {limit})")
    return Outcome("meeting", f"{stalled} stalled run(s) since the last progress (allows {limit})")


def evaluate(lane: dict, *, now: float, interval: float | None, records: Iterable[dict] = (),
             receipts: Iterable[dict] = (), artifact_mtime: float | None = None,
             page_type: Callable[[str], str | None] = lambda _path: None,
             journal: Iterable[dict] = ()) -> Outcome:
    """The lane's outcome: the worst of its declared shapes."""
    expect = lane.get("expect") if isinstance(lane, dict) else None
    if not isinstance(expect, dict) or not expect:
        return Outcome("undeclared", "no expect: declared")
    records = Replayable(records)
    receipts = Replayable(receipts)
    shapes: dict[str, Outcome] = {}
    if isinstance(expect.get("produces"), dict):
        shapes["produces"] = evaluate_produces(expect["produces"], lane, records, now, interval,
                                               page_type, journal)
    if isinstance(expect.get("may_idle"), dict):
        shapes["may_idle"] = evaluate_may_idle(expect["may_idle"], lane, records)
    if isinstance(expect.get("maintains"), dict):
        shapes["maintains"] = evaluate_maintains(expect["maintains"], artifact_mtime, now, interval)
    if isinstance(expect.get("drains"), dict):
        shapes["drains"] = evaluate_drains(expect["drains"], receipts)
    if not shapes:
        return Outcome("unknown", "expect: declares no shape this evaluator knows")
    worst = min(shapes.values(), key=lambda o: _RANK[o.state])
    last = [o.last_met for o in shapes.values() if o.last_met is not None]
    detail = "; ".join(o.detail for o in sorted(shapes.values(), key=lambda o: _RANK[o.state]))
    return Outcome(worst.state, detail, max(last) if last else None, shapes)


def rank(state: str) -> int:
    return _RANK.get(state, len(STATES))
