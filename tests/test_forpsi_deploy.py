import os
from pathlib import Path
import subprocess
from textwrap import dedent

import pytest


DEPLOY = Path(__file__).parents[1] / "deploy/forpsi"
RUN = DEPLOY / "run"


@pytest.fixture
def server(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    git = bin_dir / "git"
    git.write_text(dedent("""\
        #!/usr/bin/env bash
        printf 'git %s\\n' "$*" >> "$CALL_LOG"
        """))
    python = bin_dir / "python"
    python.write_text(dedent("""\
        #!/usr/bin/env bash
        printf 'python run=%s %s\\n' "$GITHUB_RUN_ID" "$*" >> "$CALL_LOG"
        [[ "$*" != *" $FAIL_COMMAND "* ]]
        """))
    for tool in (git, python):
        tool.chmod(0o755)

    def run(mode, passes=2, fail=""):
        env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "CALL_LOG": str(log),
               "MARKETA_PYTHON": str(python), "MARKETA_PASSES": str(passes),
               "PASS_DELAY_SECONDS": "0", "INVOCATION_ID": "abc", "FAIL_COMMAND": fail or "-"}
        result = subprocess.run([str(RUN), mode], cwd=tmp_path, env=env, capture_output=True, text=True)
        calls = log.read_text().splitlines() if log.exists() else []
        return result, calls

    return run


def test_every_continuous_pass_starts_from_the_newest_github_checkpoint(server):
    result, calls = server("continuous")

    assert result.returncode == 0, result.stderr
    syncs = [call for call in calls if "marketa_sync.cli" in call]
    assert [call.split()[1] for call in syncs] == ["run=forpsi-abc-1", "run=forpsi-abc-2"]
    assert all("continuous --limit 3 --workers 1" in call and call.endswith("--persist-git-state")
               for call in syncs)
    # Each pass resets the clone to the remote state before the history audit and the transfer.
    first_pass = calls[:calls.index(syncs[0]) + 1]
    assert first_pass[:3] == ["git fetch --depth 1 origin main", "git reset --hard origin/main", "git clean -fdq"]
    assert "audit_history" in first_pass[3]


def test_prepare_survives_a_failed_catalog_refresh_and_still_verifies_sources(server):
    result, calls = server("prepare", passes=1, fail="catalog")

    assert result.returncode == 0, result.stderr
    modes = [call.split("marketa_sync.cli ")[1].split()[0] for call in calls if "marketa_sync.cli" in call]
    assert modes == ["catalog", "titles", "prepare"]
    assert any("prepare --limit 0 --runtime-minutes 210 --persist-git-state" in call for call in calls)


def test_a_failed_transfer_pass_stops_the_service_for_a_systemd_restart(server):
    result, calls = server("continuous", fail="continuous")

    assert result.returncode != 0
    assert sum("marketa_sync.cli" in call for call in calls) == 1


def test_unknown_mode_is_refused_before_touching_the_clone(server):
    result, calls = server("upload")

    assert result.returncode == 2
    assert calls == []


def test_unit_template_runs_each_mode_in_its_own_clone_with_private_credentials():
    unit = (DEPLOY / "marketa-trefilova-to-prehrajto@.service").read_text()

    assert "WorkingDirectory=/var/lib/marketa-trefilova-to-prehrajto/%i" in unit
    assert "ExecStart=/opt/marketa-trefilova-to-prehrajto/run %i" in unit
    assert "EnvironmentFile=/etc/marketa-trefilova-to-prehrajto/runtime.env" in unit
    assert "User=marketa-sync" in unit
    example = (DEPLOY / "runtime.env.example").read_text()
    assert "SOURCE_PROVIDER=fastshare" in example
    assert all(line.endswith("=") for line in example.splitlines()
               if line.split("=")[0].endswith(("PASSWORD", "EMAIL", "KEY")))
