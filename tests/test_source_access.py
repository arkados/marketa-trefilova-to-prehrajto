from pathlib import Path
import subprocess
from unittest.mock import Mock

import pytest
import requests

from marketa_sync import cli, source_access
from marketa_sync.media.git_state import SOURCE_LOGIN_COOLDOWN, GitStatePersister
from marketa_sync.media.sdilej import SourceLoginRateLimited, login


@pytest.mark.parametrize("phase", ["page", "submit", "verify"])
def test_source_login_returns_429_without_retrying_any_phase(phase):
    session = Mock(headers={}, cookies={"SDILEJ": "fixture"})
    allowed = Mock(status_code=200)
    limited = Mock(status_code=429, headers={"Retry-After": "2400"})
    session.get.side_effect = [
        limited if phase == "page" else allowed,
        limited if phase == "verify" else allowed,
    ]
    session.post.return_value = limited if phase == "submit" else allowed

    with pytest.raises(SourceLoginRateLimited) as error:
        login("fixture@example.com", "fixture", session=session)

    assert error.value.retry_after == 2400
    assert session.get.call_count == (2 if phase == "verify" else 1)
    assert session.post.call_count == (0 if phase == "page" else 1)
    limited.close.assert_called_once()


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.mark.parametrize("retry_after, delay", [(0, 1800), (2400, 2400)])
def test_429_cooldown_survives_a_fresh_runner(tmp_path, monkeypatch, retry_after, delay):
    remote = tmp_path / "remote"
    remote.mkdir()
    git(remote, "init", "-b", "main")
    git(remote, "config", "receive.denyCurrentBranch", "updateInstead")
    marker = remote / SOURCE_LOGIN_COOLDOWN
    marker.parent.mkdir()
    marker.write_text("0\n")
    git(remote, "add", ".")
    git(remote, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Initialize")
    first = tmp_path / "first"
    second = tmp_path / "second"
    for runner in (first, second):
        git(tmp_path, "clone", str(remote), str(runner))
        git(runner, "config", "user.name", "Test")
        git(runner, "config", "user.email", "test@example.com")

    clock = Mock(return_value=10000)
    monkeypatch.setattr(source_access, "time", Mock(time=clock))
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    authenticate = Mock(side_effect=[SourceLoginRateLimited(retry_after), "authenticated"])
    assert source_access.session_or_defer(first, authenticate, durable=True) is None
    assert marker.read_text() == f"{10000 + delay}\n"

    clock.return_value = 10000 + delay - 1
    assert source_access.session_or_defer(second, authenticate, durable=True) is None
    authenticate.assert_called_once()
    assert output.read_text().splitlines() == ["source_login_deferred=true"] * 2

    clock.return_value += 1
    assert source_access.session_or_defer(second, authenticate, durable=True) == "authenticated"
    assert authenticate.call_count == 2

    # A runner that checked out before the first block may publish a shorter
    # one after it. The shared checkpoint must preserve the longer delay.
    shorter = second / SOURCE_LOGIN_COOLDOWN
    shorter.write_text(f"{10000 + delay - 10}\n")
    monkeypatch.setattr("marketa_sync.media.git_state.time.sleep", lambda _: None)
    GitStatePersister(second)(shorter, "flush")
    assert marker.read_text() == f"{10000 + delay}\n"


def test_continuous_uses_one_source_login_with_private_worker_sessions(tmp_path, monkeypatch):
    # The production cap is one; lift it to keep covering private sessions per worker.
    monkeypatch.setattr(cli, "MAX_UPLOAD_WORKERS", 3)
    monkeypatch.setattr("sys.argv", ["marketa-sync", "continuous", "--root", str(tmp_path), "--workers", "3"])
    monkeypatch.setattr(cli, "audit_history", lambda _: {})
    monkeypatch.setattr(cli, "read_rows", lambda _: [])
    (tmp_path / "config").mkdir()
    (tmp_path / "config/english-titles.json").write_text("{}")
    initial = requests.Session()
    initial.cookies.set("SDILEJ", "fixture", domain="sdilej.cz")
    authenticate = Mock(return_value=initial)
    monkeypatch.setattr(cli, "source_session", authenticate)
    monkeypatch.setattr(cli, "target_session", Mock(side_effect=lambda: object()))

    def drain(*args, session_pairs, **kwargs):
        sessions = [source for source, _ in session_pairs]
        assert len({id(session) for session in sessions}) == 3
        assert all(session.cookies.get("SDILEJ") == "fixture" for session in sessions)
        sessions[1].cookies.clear()
        assert sessions[0].cookies.get("SDILEJ") == sessions[2].cookies.get("SDILEJ") == "fixture"
        return {"planned": 0, "uploaded": 0, "processing": 0, "failed": 0}

    monkeypatch.setattr(cli, "drain_queue", drain)
    assert cli.main() == 0
    authenticate.assert_called_once()


def test_automatic_upload_recovery_observes_source_cooldown():
    workflows = Path(__file__).parents[1] / ".github/workflows"
    sync = (workflows / "sync.yml").read_text()
    assert "value: ${{ jobs.sync.outputs.source_login_deferred }}" in sync
    assert "steps.source-session.outputs.source_login_deferred || steps.continuous.outputs.source_login_deferred" in sync
    assert "needs.upload.outputs.source_login_deferred != 'true'" in (workflows / "continuous.yml").read_text()
    assert SOURCE_LOGIN_COOLDOWN in (workflows / "pipeline-health.yml").read_text()


def test_workflows_publish_the_verified_session_before_media_setup():
    github = Path(__file__).parents[1] / ".github"
    action = (github / "actions/source-session/action.yml").read_text()
    assert action.index("actions/cache/restore@v4") < action.index("python -m marketa_sync.source_access")
    assert action.index("python -m marketa_sync.source_access") < action.index("actions/cache/save@v4")
    assert "if: steps.bootstrap.outputs.available == 'true'" in action
    assert "path: ${{ runner.temp }}/${{ inputs.provider }}-sessions" in action
    assert "restore-keys: marketa-${{ inputs.provider }}-sessions-v1-" in action
    for workflow, media_step in (("sync.yml", "Install media tools"), ("repair.yml", "Install discovery runtime")):
        content = (github / "workflows" / workflow).read_text()
        assert content.index("uses: ./.github/actions/source-session") < content.index(media_step)
        assert "SDILEJ_SESSION_CACHE_DIR: ${{ runner.temp }}/sdilej-sessions" in content
        assert "FASTSHARE_SESSION_CACHE_DIR: ${{ runner.temp }}/fastshare-sessions" in content
        assert "SOURCE_PROVIDER: ${{ vars.SOURCE_PROVIDER || 'sdilej' }}" in content
        assert "provider: ${{ env.SOURCE_PROVIDER }}" in content
