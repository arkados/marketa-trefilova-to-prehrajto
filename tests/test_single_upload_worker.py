"""Markéta's Prehraj.to account takes at most one upload at a time."""
from pathlib import Path

import pytest

from marketa_sync.cli import MAX_UPLOAD_WORKERS, parse_args

ROOT = Path(__file__).resolve().parents[1]


def test_default_is_one_worker(monkeypatch):
    monkeypatch.delenv("UPLOAD_WORKERS", raising=False)
    assert MAX_UPLOAD_WORKERS == 1
    assert parse_args(["continuous"]).workers == 1


@pytest.mark.parametrize("workers", [0, 2, 3, 6])
@pytest.mark.parametrize("via_env", [False, True])
def test_more_than_one_worker_is_rejected(monkeypatch, workers, via_env):
    monkeypatch.delenv("UPLOAD_WORKERS", raising=False)
    argv = ["continuous"]
    if via_env:
        monkeypatch.setenv("UPLOAD_WORKERS", str(workers))
    else:
        argv += ["--workers", str(workers)]
    with pytest.raises(SystemExit):
        parse_args(argv)


def test_deployment_and_workflow_defaults_use_one_worker():
    assert "UPLOAD_WORKERS=1" in (ROOT / "deploy/forpsi/runtime.env.example").read_text()
    assert "UPLOAD_WORKERS:-1" in (ROOT / "deploy/forpsi/run").read_text()
    assert "workers: 1" in (ROOT / ".github/workflows/continuous.yml").read_text()
    sync = (ROOT / ".github/workflows/sync.yml").read_text()
    assert "inputs.workers || '1'" in sync
    assert "default: 3" not in sync.split("concurrency:")[0].split("workers:", 1)[1]
