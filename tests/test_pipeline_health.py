import os
from pathlib import Path
import subprocess
from textwrap import dedent

import pytest


WORKFLOW = Path(__file__).parents[1] / ".github/workflows/pipeline-health.yml"
CHECK_STEP = "Resume continuous uploads when no uploader is active"
QUEUE_STEP = "Queue a recurring supervision pass"


@pytest.fixture
def run_health_step(tmp_path):
    fake_gh = tmp_path / "gh"
    fake_gh.write_text(dedent("""\
        #!/usr/bin/env bash
        set -euo pipefail
        case "$1 $2" in
          "run list")
            if [[ "$*" == *"pipeline-health.yml"* ]]; then
              printf '%s\\n' "$WATCHDOG_RUNS"
            else
              printf '0\\n'
            fi
            ;;
          "api repos/example/uploader/contents/state/source-login-cooldown")
            printf '%s\\n' "$RETRY_AT"
            ;;
          "workflow run")
            printf '%s\\n' "$*" >> "$DISPATCH_LOG"
            ;;
          *) exit 2 ;;
        esac
        """))
    fake_gh.chmod(0o755)
    dispatches = tmp_path / "dispatches"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "example/uploader",
        "GITHUB_RUN_ID": "42",
        "UPLOAD_WORKFLOW": "continuous.yml",
        "DISPATCH_LOG": str(dispatches),
    }
    steps = WORKFLOW.read_text().split("      - name: ")[1:]

    def run(name, *, retry_at="0", watchdog_runs="[]"):
        step = next(step for step in steps if step.startswith(f"{name}\n"))
        script = dedent(step.split("        run: |\n", 1)[1])
        subprocess.run(
            ["bash", "-c", script],
            env={**env, "RETRY_AT": retry_at, "WATCHDOG_RUNS": watchdog_runs},
            check=True,
        )
        return dispatches.read_text().splitlines() if dispatches.exists() else []

    return run


def test_supervision_recurs_when_the_source_is_cooling_down(run_health_step):
    assert run_health_step(CHECK_STEP, retry_at="4102444800") == []
    assert run_health_step(
        QUEUE_STEP, watchdog_runs='[{"databaseId": 42, "status": "in_progress"}]'
    ) == ["workflow run pipeline-health.yml --repo example/uploader --ref main -f delay_seconds=600"]
    assert run_health_step(CHECK_STEP)[-1] == (
        "workflow run continuous.yml --repo example/uploader --ref main -f automatic=true"
    )


@pytest.mark.parametrize("status", ["queued", "pending", "requested", "waiting"])
def test_supervision_keeps_an_existing_pending_pass(run_health_step, status):
    assert run_health_step(
        QUEUE_STEP, watchdog_runs=f'[{{"databaseId": 43, "status": "{status}"}}]'
    ) == []
