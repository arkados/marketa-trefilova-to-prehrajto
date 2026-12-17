import json
import os
import subprocess
from textwrap import dedent
import time
from dataclasses import replace
from pathlib import Path

import pytest

from marketa_sync import cli
from marketa_sync.discovery import EnglishProvider
from marketa_sync.producer import prepare_films
from test_source_repair import setup


class Checkpoints:
    def __init__(self, root):
        self.root = root
        self.reads = 0
        self.published = []

    def read_remote_files(self, paths):
        self.reads += 1
        return {p: (self.root / p).read_text() for p in paths}

    def __call__(self, path, event):
        assert event == "flush"
        self.published.append(len(json.loads(path.read_text())))


def empty_search(films, monkeypatch):
    providers = {
        kind: EnglishProvider(None, None, english_titles={f.cr_film_id: f.title for f in films},
                              czech_audio=kind == "cz")
        for kind in ("cz", "original")
    }
    for provider in providers.values():
        monkeypatch.setattr(provider, "search_by_quality", lambda query: [])
    return providers


def test_preparation_fills_empty_films_before_more_versions_and_batches_negative_results(tmp_path, monkeypatch):
    film, pipelines = setup(tmp_path)
    films = [replace(film, cr_film_id=i, priority_rank=i) for i in range(1, 204)]
    pipelines["cz"].state.record_success(1, {"target_video_id": "777"})
    names = {f.cr_film_id: f.title for f in films}
    persist = Checkpoints(tmp_path)
    providers = empty_search(films, monkeypatch)
    now = time.monotonic()
    assert prepare_films(tmp_path, films, names, None, 1, 1, persist, providers, clock=lambda: now) == 1
    assert set(json.loads((tmp_path / "state/film-discovery.json").read_text())) == {"2"}
    assert prepare_films(tmp_path, films, names, None, 0, 1, persist, providers, clock=lambda: now) == 202
    assert set(json.loads((tmp_path / "state/film-discovery.json").read_text())["2"]["variants"].values()) == {"not_found"}
    assert persist.reads == 2
    assert persist.published == [1, *range(21, 202, 20), 203]
    # Every film without any source is kept for a manual lookup; the film with
    # a Czech upload is not, although its other versions were not found either.
    cases = json.loads((tmp_path / "state/film-review.json").read_text())["cases"]
    assert set(cases) == {str(i) for i in range(2, 204)}
    assert {case["reason"] for case in cases.values()} == {"not_found"}


@pytest.mark.parametrize(("attempted", "elapsed", "expected"), [(2, 60, "true"), (2, 20, "false"), (0, 60, "false")])
def test_prepare_requests_successor_only_for_active_work_that_exhausted_budget(
        tmp_path, monkeypatch, attempted, elapsed, expected):
    calls = []
    output = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr("sys.argv", [
        "marketa-sync", "prepare", "--root", str(tmp_path), "--limit", "0", "--runtime-minutes", "1",
    ])
    monkeypatch.setattr(cli, "audit_history", lambda _: {})
    monkeypatch.setattr(cli, "read_rows", lambda _: [])
    monkeypatch.setattr(cli, "EnglishTitles", lambda _: None)
    monkeypatch.setattr(cli, "named_films", lambda *_: ([], {}))
    monkeypatch.setattr(cli, "source_session", object)
    monkeypatch.setattr(cli, "prepare_films", lambda *args: calls.append(args[4:6]) or attempted)
    clock = iter([100, 100 + elapsed])
    monkeypatch.setattr(cli.time, "monotonic", lambda: next(clock))
    assert cli.main() == 0
    assert calls == [(0, 1)]
    assert output.read_text().strip() == f"continue_preparation={expected}"


def test_production_prepare_propagates_unbounded_limit_and_successor_signal():
    workflows = Path(__file__).resolve().parents[1] / ".github/workflows"
    caller = (workflows / "prepare-sources.yml").read_text()
    reusable = (workflows / "sync.yml").read_text()
    assert "limit: 0" in caller
    assert 'BATCH_LIMIT: ${{ inputs.limit }}' in reusable
    assert "steps.prepare.outputs.continue_preparation" in reusable
    assert "jobs.sync.outputs.continue_preparation" in reusable
    assert "needs.prepare.outputs.continue_preparation == 'true'" in caller
    assert "prepare_minutes:" in caller and "inputs.runtime_minutes" in caller
    assert 'marketa-sync prepare --limit "$BATCH_LIMIT" --runtime-minutes "$PREPARE_MINUTES"' in reusable
    assert "gh workflow run prepare-sources.yml" in caller
    assert '.number > $GITHUB_RUN_NUMBER' in caller

@pytest.mark.parametrize(("active", "dispatch", "returncode"), [("0", True, 0), ("1", False, 0), ("error", False, 9)])
def test_resume_step_dispatches_once_only_after_checking_for_a_successor(tmp_path, active, dispatch, returncode):
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/prepare-sources.yml"
    shell = dedent(workflow.read_text().split("run: |\n", 1)[1])
    gh = tmp_path / "gh"
    gh.write_text("""#!/bin/sh
case "$1 $2" in
  'run list')
    if [ "$ACTIVE" = error ]; then exit 9; fi
    echo "$ACTIVE" ;;
  'workflow run')
    echo "$*" >> "$CALLS" ;;
  *) exit 99 ;;
esac
""")
    gh.chmod(0o755)
    calls = tmp_path / "dispatches"
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", ACTIVE=active, CALLS=str(calls),
               GITHUB_REPOSITORY="fixture/movies", GITHUB_RUN_NUMBER="42")
    result = subprocess.run(["bash", "-c", shell], env=env)
    assert result.returncode == returncode
    assert (calls.read_text().splitlines() if calls.exists() else []) == (
        ["workflow run prepare-sources.yml --repo fixture/movies --ref main -f automatic=true"] if dispatch else [])


def test_dispatch_duration_decodes_event_text_for_numeric_workflow_call():
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/prepare-sources.yml"
    value = next(line.split("prepare_minutes:", 1)[1].strip()
                 for line in workflow.read_text().splitlines() if line.strip().startswith("prepare_minutes:"))
    # workflow_dispatch sends e.g. "3" as text. GitHub rejects it before starting
    # a job if passed directly to a reusable workflow's numeric input.
    assert value == "${{ fromJSON(github.event.inputs.runtime_minutes || '210') }}"


def test_verification_runs_several_films_at_once(tmp_path, monkeypatch):
    import threading
    from marketa_sync import producer
    from marketa_sync.media.models import Candidate
    film, _ = setup(tmp_path)
    films = [replace(film, cr_film_id=i, priority_rank=i) for i in range(1, 7)]
    names = {f.cr_film_id: f.title for f in films}
    providers = empty_search(films, monkeypatch)
    cand = Candidate("9", "https://sdilej.cz/9/x.mkv", "x")
    monkeypatch.setattr(producer, "search_for_lanes",
                        lambda *a, **k: type("R", (), {"to_verify": [cand], "selected": {}, "statuses": {}})())
    barrier = threading.Barrier(2, timeout=10)
    seen = []

    def verify(film, wanted, providers, candidates, deadline, clock=None):
        seen.append(film.cr_film_id)
        barrier.wait()  # only passes when two verifications overlap
        return {}, dict.fromkeys(wanted, "not_found")

    monkeypatch.setattr(producer, "verify_for_lanes", verify)
    monkeypatch.setenv("VERIFY_WORKERS", "2")
    now = time.monotonic()
    prepare_films(tmp_path, films, names, None, 0, 1, Checkpoints(tmp_path), providers, clock=lambda: now)
    assert len(seen) >= 2
