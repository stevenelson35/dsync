import json
import os
import pty
import subprocess
from pathlib import Path

import pytest


@pytest.fixture
def helper_environment(tmp_path):
    repo = tmp_path / "repo"
    scripts = repo / "scripts"
    scripts.mkdir(parents=True)
    original = Path(__file__).resolve().parents[1] / "scripts" / "sync_inboxes.sh"
    script = scripts / "sync_inboxes.sh"
    script.write_text(original.read_text().replace("/mnt/", f"{tmp_path}/mnt/"))

    for drive in "def":
        metadata = tmp_path / "mnt" / drive / "psort_inbox" / ".dsync"
        metadata.mkdir(parents=True)
        (metadata / "drive.json").write_text(json.dumps({"id": drive, "name": drive}))

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    commands = {
        "mountpoint": "#!/bin/bash\nexit 0\n",
        "sleep": "#!/bin/bash\nexec /usr/bin/sleep 0.05\n",
        "uv": (
            "#!/bin/bash\n"
            "echo \"uv $*\"\n"
            "/usr/bin/sleep 0.15\n"
            "if [[ ${FAIL_APPLY:-} == yes && $* == *--apply* ]]; then exit 7; fi\n"
        ),
    }
    for name, content in commands.items():
        path = bin_dir / name
        path.write_text(content)
        path.chmod(0o755)
    env = {**os.environ, "HOME": str(tmp_path), "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    return script, env, tmp_path


def test_helper_logs_heartbeat_and_success(helper_environment):
    script, env, tmp_path = helper_environment
    result = subprocess.run(
        ["bash", str(script), "--start", "1", "--end", "1", "--yes-apply"],
        env=env, text=True, capture_output=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    logs = list((tmp_path / "dsync-logs").glob("*.log"))
    assert len(logs) == 1
    log = logs[0].read_text()
    assert log == result.stdout
    assert "Still running: Inbox 1 dry run E: -> D: (elapsed " in log
    assert "Finished: Inbox 1 apply E: -> F:" in log
    assert "Inbox synchronization range complete." in log
    assert "Run ended with exit status 0" in log
    assert sum("--apply" in line for line in log.splitlines() if line.startswith("uv ")) == 2
    assert all("--progress" in line for line in log.splitlines() if line.startswith("uv "))
    assert "--delete" not in log


def test_helper_logs_failure_and_stops_before_next_target(helper_environment):
    script, env, tmp_path = helper_environment
    result = subprocess.run(
        ["bash", str(script), "--end", "1", "--yes-apply"],
        env={**env, "FAIL_APPLY": "yes"}, text=True, capture_output=True, timeout=10,
    )
    assert result.returncode == 7
    log = next((tmp_path / "dsync-logs").glob("*.log")).read_text()
    assert "Applying: E: -> D:" in log
    assert "Applying: E: -> F:" not in log
    assert "Run ended with exit status 7" in log
    assert "Inbox synchronization range complete." not in log


def test_helper_confirmation_still_works_with_logging(helper_environment):
    script, env, tmp_path = helper_environment
    master, slave = pty.openpty()
    try:
        process = subprocess.Popen(
            ["bash", str(script), "--end", "1"], env=env, stdin=slave,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        os.close(slave)
        slave = -1
        os.write(master, b"y\n")
        stdout, stderr = process.communicate(timeout=10)
    finally:
        os.close(master)
        if slave != -1:
            os.close(slave)
    assert process.returncode == 0, stderr
    assert "Apply inbox 1 from E: to D: and F:? [y/N]" in stdout
    assert "Finished: Inbox 1 apply E: -> F:" in stdout
    assert next((tmp_path / "dsync-logs").glob("*.log")).read_text() == stdout


def test_helper_without_terminal_still_stops_before_apply(helper_environment):
    script, env, tmp_path = helper_environment
    result = subprocess.run(
        ["bash", str(script), "--end", "1"],
        env=env, stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=10,
    )
    assert result.returncode == 1
    log = next((tmp_path / "dsync-logs").glob("*.log")).read_text()
    assert "No terminal is available for confirmation" in log
    assert "Applying:" not in log
    assert "Run ended with exit status 1" in log
