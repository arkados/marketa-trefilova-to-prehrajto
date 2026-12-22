"""Films preparation could not source, kept for a manual lookup instead of dropped.

Preparation opens a review case for every film without any source or upload
whose complete FastShare search found no usable file, and for a film whose
verification failed several passes in a row. The cases are checkpointed to
``state/film-review.json`` on main. A collector on the workstation hands them in
batches to a dedicated reviewer agent, who searches the public FastShare index.

The reviewer answers in ``rules/film-review.json`` on main: one public file ID
and the query that lists it, or ``missing`` after a complete search. The next
preparation lists that query, takes exactly that file and lifts only the title
identity check for it. Audio language, subtitles, quality and a runtime bound
are verified from the media as for any other candidate, and the existing
manifests and target histories still guard against a second transfer. A
suggestion that fails verification reopens the case with the reason.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import threading

STATE_PATH = "state/film-review.json"
RULES_PATH = "rules/film-review.json"
# Transient errors (a timeout, a busy host) clear on a later pass; only a
# streak means the automatic verification cannot settle the film.
ERROR_STREAK = 3
MISSING_DAYS = 30
# A reviewed file may be another cut of the film, never a trailer, a fragment
# or a double feature.
MIN_RUNTIME_RATIO = 0.6
MAX_RUNTIME_RATIO = 1.6
OPEN = ("review", "suggested")
# Files with the film's title rejected only for their length or year are the
# most useful hint for the reviewer; other rejections are mostly noise.
NEAR_MISS_REASONS = {"wrong_runtime", "wrong_year"}
MAX_NEAR_MISSES = 15
FILE_ID = re.compile(r"[1-9][0-9]{0,15}")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def runtime_plausible(runtime_min, duration_sec) -> bool:
    """A reviewed file must have roughly the length of a full feature."""
    if not runtime_min or not duration_sec:
        return bool(duration_sec) and duration_sec >= 40 * 60
    ratio = duration_sec / 60 / runtime_min
    return MIN_RUNTIME_RATIO <= ratio <= MAX_RUNTIME_RATIO


def near_miss_row(candidate, match) -> dict | None:
    """Public facts of a file rejected for length or year; never a link or hash."""
    if match.reason not in NEAR_MISS_REASONS:
        return None
    return {"source_id": candidate.source_id, "name": (candidate.title or "")[:200],
            "minutes": round((candidate.duration_sec or 0) / 60), "reason": match.reason,
            **{k: v for k, v in match.evidence.items() if k in {"runtime_delta", "candidate_year"}}}


def parse_decisions(text: str | None) -> dict[str, dict]:
    """Valid decisions by film key; anything malformed is ignored."""
    try:
        rows = json.loads(text or "{}").get("decisions", {})
    except (ValueError, AttributeError):
        return {}
    if not isinstance(rows, dict):
        return {}
    decisions = {}
    for key, row in rows.items():
        if not (isinstance(row, dict) and str(key).isdigit() and type(row.get("seq")) is int):
            continue
        answer = str(row.get("answer", ""))
        query = row.get("query")
        if answer == "missing":
            decisions[str(key)] = {"seq": row["seq"], "answer": "missing"}
        elif (FILE_ID.fullmatch(answer) and isinstance(query, str) and 0 < len(query) <= 200
              and query.isprintable() and "://" not in query):
            decisions[str(key)] = {"seq": row["seq"], "answer": answer, "query": query}
    return decisions


class FilmReview:
    """The review cases preparation writes and the decisions it reads."""

    def __init__(self, root, clock=_now, *, policy=None):
        self.root = Path(root)
        self.path = self.root / STATE_PATH
        self.clock = clock
        self.policy = policy
        self.lock = threading.RLock()
        self.dirty = False
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.data = {}
        self.data.setdefault("seq", 0)
        self.data.setdefault("cases", {})
        self.data.setdefault("errors", {})
        self.decisions: dict[str, dict] = {}
        self.near_misses: dict[str, list[dict]] = {}
        self.load_decisions((self.root / RULES_PATH).read_text(encoding="utf-8")
                            if (self.root / RULES_PATH).exists() else None)

    @property
    def cases(self) -> dict:
        return self.data["cases"]

    def load_decisions(self, text: str | None) -> list[int]:
        """Apply the published decisions; return films with a new suggestion."""
        fresh = []
        with self.lock:
            self.decisions = parse_decisions(text)
            for key, decision in self.decisions.items():
                case = self.cases.get(key)
                if not case or case["seq"] != decision["seq"] or case["state"] != "review":
                    continue
                if decision["answer"] == "missing":
                    self._close(case, "missing",
                                until=(self.clock() + timedelta(days=MISSING_DAYS)).isoformat())
                elif not case.get("tried"):
                    fresh.append(int(key))
        return fresh

    def suggestion(self, film_id, *, untried_only=False) -> tuple[str, str] | None:
        """The reviewed ``(source_id, query)`` still waiting for this film."""
        key = str(film_id)
        with self.lock:
            case, decision = self.cases.get(key), self.decisions.get(key)
            if (case and decision and case["state"] in OPEN and case["seq"] == decision["seq"]
                    and decision["answer"] != "missing" and (not untried_only or not case.get("tried"))):
                return "fastshare:" + decision["answer"], decision["query"]
        return None

    def note_near_misses(self, film_id, rows) -> None:
        """Keep the latest completed search's near misses."""
        rows = list({r["source_id"]: r for r in rows if r}.values())[:MAX_NEAR_MISSES]
        with self.lock:
            self.near_misses[str(film_id)] = sorted(rows, key=lambda row: row["source_id"])

    def start(self, film_id) -> bool:
        """Mark a suggestion as being verified; True when the film has one."""
        key = str(film_id)
        with self.lock:
            if self.suggestion(film_id) is None:
                return False
            case = self.cases[key]
            if case["state"] != "suggested":
                case.update(state="suggested", tried=True, suggested_at=self.clock().isoformat())
                self.dirty = True
            return True

    def verification_queued(self, film_id) -> bool:
        """A file passed matching and waits for verification: no reviewer needed.

        A case opened before a matching rule changed would otherwise stay in the
        review queue, with its old near misses, next to a file the automat has
        already accepted. A failed verification opens a fresh case.
        """
        with self.lock:
            case = self.cases.get(str(film_id))
            if case and case["state"] == "review":
                self._close(case, "found", via="verification_queued")
                return True
        return False

    def _close(self, case, state, **extra):
        case.update(state=state, closed_at=self.clock().isoformat(), **extra)
        self.dirty = True

    def _open(self, film, english_title, reason, statuses, previous):
        self.data["seq"] += 1
        case = {
            "film_id": film.cr_film_id, "seq": self.data["seq"], "state": "review", "reason": reason,
            "title": film.title, "original_title": film.original_title, "english_title": english_title,
            "year": film.year, "runtime_min": film.runtime_min,
            "original_language": film.original_language, "priority_rank": film.priority_rank,
            "statuses": dict(sorted(statuses.items())), "opened_at": self.clock().isoformat(),
        }
        if self.policy is not None:
            case["policy"] = self.policy
        if self.near_misses.get(str(film.cr_film_id)):
            case["near_misses"] = self.near_misses[str(film.cr_film_id)]
        if previous and previous.get("state") == "suggested":
            decision = self.decisions.get(str(film.cr_film_id), {})
            case["rejected_suggestion"] = {"answer": decision.get("answer"), "query": decision.get("query"),
                                           "statuses": dict(sorted(statuses.items()))}
        self.cases[str(film.cr_film_id)] = case
        self.dirty = True

    def observe(self, film, english_title, statuses: dict[str, str], *, covered: bool,
                search_failed=False) -> str | None:
        """Record one finished film; return the state of its case, if any."""
        key = str(film.cr_film_id)
        with self.lock:
            case = self.cases.get(key)
            values = set(statuses.values())
            if "verified" in values or not values:
                if self.data["errors"].pop(key, None) is not None:
                    self.dirty = True
                if case and case["state"] in OPEN and "verified" in values:
                    self._close(case, "selected" if case["state"] == "suggested" else "found")
                return case["state"] if case else None
            if case and case["state"] == "suggested":
                if search_failed:
                    return "suggested"
                # The reviewed file did not pass verification: tell the reviewer why.
                self.data["errors"].pop(key, None)
                self._open(film, english_title, "suggestion_rejected", statuses, case)
                return "review"
            if covered:
                return case["state"] if case else None
            if values <= {"not_found"}:
                if self.data["errors"].pop(key, None) is not None:
                    self.dirty = True
                reason = "not_found"
            else:
                streak = self.data["errors"].get(key, 0) + 1
                self.data["errors"][key] = streak
                self.dirty = True
                if streak < ERROR_STREAK:
                    return case["state"] if case else None
                reason = Counter(v for v in statuses.values() if v != "not_found").most_common(1)[0][0]
            if case and case["state"] == "review":
                if not search_failed:
                    updated = dict(case, reason=reason, statuses=dict(sorted(statuses.items())))
                    if self.policy is not None:
                        updated["policy"] = self.policy
                    if key in self.near_misses:
                        if self.near_misses[key]:
                            updated["near_misses"] = self.near_misses[key]
                        else:
                            updated.pop("near_misses", None)
                    if updated != case:
                        self.cases[key] = updated
                        self.dirty = True
                return "review"
            if case and case["state"] == "missing" and case.get("until", "") > self.clock().isoformat():
                return "missing"
            self._open(film, english_title, reason, statuses, case)
            return "review"

    def publish(self) -> None:
        """Write the cases; the caller's checkpoint commits them with its other files."""
        with self.lock:
            if not self.dirty:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(self.data, ensure_ascii=False, sort_keys=True, indent=1) + "\n",
                                 encoding="utf-8")
            temporary.replace(self.path)
            self.dirty = False
