import fcntl
import gzip

import pytest

from mxm_scripts.production import log_maintenance as lm


PROCESS = "run_stack_handler"


def create_log(directory, suffix, completed=True, status=0):
    path = directory / f"20261214T010500Z-{suffix}.log"

    content = (
        f"=== START {PROCESS} "
        "2026-12-14T01:05:00+00:00 ===\n"
        "Example application output\n"
    )

    if completed:
        content += (
            f"=== END {PROCESS} "
            "2026-12-14T20:00:00+00:00 "
            f"exit_status={status} ===\n"
        )

    path.write_text(content)
    return path


@pytest.fixture
def logs(tmp_path):
    directory = tmp_path / PROCESS
    directory.mkdir()

    latest = create_log(directory, "latest123")
    pointer = directory / "latest.log"
    pointer.symlink_to(latest.name)

    return directory, latest, pointer


def test_completed_log_compressed_losslessly(logs):
    directory, _, pointer = logs
    source = create_log(directory, "older1234")
    expected = source.read_bytes()

    status, _ = lm.maintain_log(
        source, pointer, PROCESS
    )

    assert status == "COMPRESSED"
    assert not source.exists()

    with gzip.open(
        source.with_suffix(".log.gz"), "rb"
    ) as archive:
        assert archive.read() == expected


def test_latest_log_remains_uncompressed(logs):
    _, latest, pointer = logs

    status, _ = lm.maintain_log(
        latest, pointer, PROCESS
    )

    assert status == "SKIP"
    assert latest.exists()


def test_active_locked_log_is_preserved(logs):
    directory, _, pointer = logs
    source = create_log(directory, "active123")

    with source.open("ab") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)

        status, _ = lm.maintain_log(
            source, pointer, PROCESS
        )

    assert status == "SKIP"
    assert source.exists()


def test_interrupted_log_is_preserved(logs):
    directory, _, pointer = logs

    source = create_log(
        directory, "partial12", completed=False
    )

    status, _ = lm.maintain_log(
        source, pointer, PROCESS
    )

    assert status == "SKIP"
    assert source.exists()


def test_failed_completed_invocation_is_preserved(logs):
    directory, _, pointer = logs

    source = create_log(
        directory, "failed123", status=1
    )
    expected = source.read_bytes()

    status, _ = lm.maintain_log(
        source, pointer, PROCESS
    )

    assert status == "COMPRESSED"

    with gzip.open(
        source.with_suffix(".log.gz"), "rb"
    ) as archive:
        assert archive.read() == expected


def test_dry_run_does_not_modify_files(logs):
    directory, _, pointer = logs
    source = create_log(directory, "dryrun123")

    status, _ = lm.maintain_log(
        source, pointer, PROCESS, dry_run=True
    )

    assert status == "ELIGIBLE"
    assert source.exists()
    assert not source.with_suffix(".log.gz").exists()


def test_existing_archive_is_not_overwritten(logs):
    directory, _, pointer = logs
    source = create_log(directory, "collision")

    archive = source.with_suffix(".log.gz")
    archive.write_bytes(b"Existing evidence")

    status, _ = lm.maintain_log(
        source, pointer, PROCESS
    )

    assert status == "ERROR"
    assert source.exists()
    assert archive.read_bytes() == b"Existing evidence"


def test_compression_failure_preserves_source(
    logs, monkeypatch
):
    directory, _, pointer = logs
    source = create_log(directory, "error1234")
    expected = source.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("Simulated storage failure")

    monkeypatch.setattr(lm.os, "link", fail)

    with pytest.raises(OSError):
        lm.maintain_log(source, pointer, PROCESS)

    assert source.read_bytes() == expected
    assert not source.with_suffix(".log.gz").exists()
    assert not list(directory.glob(".compress-*"))


def test_legacy_logs_are_not_modified(tmp_path):
    legacy = tmp_path / f"{PROCESS}.log"
    legacy.write_text("Historical evidence")

    assert lm.maintain_logs(tmp_path) == 0
    assert legacy.read_text() == "Historical evidence"


def test_broken_latest_pointer_prevents_compression(logs):
    directory, latest, _ = logs

    source = create_log(directory, "older1234")
    latest.unlink()

    assert lm.maintain_logs(directory.parent) == 1
    assert source.exists()


def test_repeated_maintenance_is_idempotent(logs):
    directory, latest, _ = logs
    source = create_log(directory, "older1234")

    assert lm.maintain_logs(directory.parent) == 0
    assert lm.maintain_logs(directory.parent) == 0

    assert latest.exists()
    assert source.with_suffix(".log.gz").exists()
