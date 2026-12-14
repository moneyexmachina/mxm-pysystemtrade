import gzip
import subprocess

from pathlib import Path

import pytest

from mxm_scripts.production import log_maintenance as lm
from mxm_scripts.production import operational_health as health


PROCESS = "run_systems"
RUNNER = Path("mxm_scripts/production/run_process.sh")


@pytest.fixture
def environment(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()

    logs = tmp_path / "logs"
    poetry = tmp_path / "poetry"

    poetry.write_text(
        '#!/usr/bin/env bash\n'
        'echo "Dummy application output"\n'
        'exit "${TEST_EXIT_STATUS:-0}"\n'
    )
    poetry.chmod(0o700)

    source = RUNNER.read_text()

    replacements = {
        'REPO_DIR="/home/mxm/mxm-pysystemtrade"':
            f'REPO_DIR="{repo}"',
        'POETRY="/home/mxm/.local/bin/poetry"':
            f'POETRY="{poetry}"',
        'LOG_DIR="/home/mxm/.local/state/mxm-pysystemtrade/logs"':
            f'LOG_DIR="{logs}"',
    }

    for original, replacement in replacements.items():
        assert source.count(original) == 1
        source = source.replace(original, replacement, 1)

    runner = tmp_path / "run_process.sh"
    runner.write_text(source)

    monkeypatch.setattr(health, "LOG_DIR", logs)

    return runner, logs


def invoke(environment, monkeypatch, status=0):
    runner, logs = environment

    monkeypatch.setenv("TEST_EXIT_STATUS", str(status))

    result = subprocess.run(
        ["bash", str(runner), PROCESS],
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == status, result.stderr

    pointer = logs / PROCESS / "latest.log"

    assert pointer.is_symlink()
    assert pointer.is_file()

    return pointer.resolve()


@pytest.mark.parametrize("status", [0, 1, 17])
def test_runner_preserves_exit_status(
    environment, monkeypatch, status
):
    log = invoke(environment, monkeypatch, status)

    content = log.read_text()

    assert f"=== START {PROCESS} " in content
    assert "Dummy application output" in content
    assert f"exit_status={status} ===" in content

    start, end, observed_status = health.runner_state(PROCESS)

    assert start is not None
    assert end is not None
    assert end >= start
    assert observed_status == status


def test_repeated_invocations_create_distinct_logs(
    environment, monkeypatch
):
    first = invoke(environment, monkeypatch)
    original = first.read_bytes()

    second = invoke(environment, monkeypatch, status=1)

    assert first != second
    assert first.read_bytes() == original
    assert second.exists()

    _, logs = environment

    assert health.process_log_path(PROCESS).resolve() == second

    assert lm.maintain_logs(logs) == 0

    assert not first.exists()
    assert second.exists()

    with gzip.open(
        first.with_suffix(".log.gz"), "rb"
    ) as archive:
        assert archive.read() == original

    _, _, status = health.runner_state(PROCESS)
    assert status == 1


def test_legacy_health_lookup(environment):
    _, logs = environment

    logs.mkdir()

    legacy = logs / f"{PROCESS}.log"

    legacy.write_text(
        f"=== START {PROCESS} "
        "2026-12-14T00:25:00+00:00 ===\n"
        f"=== END {PROCESS} "
        "2026-12-14T00:27:00+00:00 "
        "exit_status=0 ===\n"
    )

    assert health.process_log_path(PROCESS) == legacy

    start, end, status = health.runner_state(PROCESS)

    assert start is not None
    assert end is not None
    assert status == 0


def test_new_layout_takes_precedence(
    environment, monkeypatch
):
    _, logs = environment
    logs.mkdir()

    legacy = logs / f"{PROCESS}.log"
    legacy.write_text("Historical evidence")

    latest = invoke(environment, monkeypatch)

    assert health.process_log_path(PROCESS).resolve() == latest
    assert legacy.read_text() == "Historical evidence"


def test_broken_pointer_does_not_use_legacy(environment):
    _, logs = environment

    directory = logs / PROCESS
    directory.mkdir(parents=True)

    legacy = logs / f"{PROCESS}.log"
    legacy.write_text("Historical evidence")

    pointer = directory / "latest.log"
    pointer.symlink_to("missing.log")

    assert health.process_log_path(PROCESS) == pointer
    assert health.runner_state(PROCESS) == (None, None, None)


def test_incomplete_invocation_has_no_completion(
    environment, monkeypatch
):
    latest = invoke(environment, monkeypatch)

    content = latest.read_text()
    latest.write_text(content.split("=== END")[0])

    start, end, status = health.runner_state(PROCESS)

    assert start is not None
    assert end is None
    assert status is None


def test_invalid_process_rejected(environment):
    runner, logs = environment

    result = subprocess.run(
        ["bash", str(runner), "invalid_process"],
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == 2
    assert not logs.exists()
