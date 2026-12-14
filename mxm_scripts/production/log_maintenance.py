"""Lossless local maintenance of completed production invocation logs."""

import argparse
import fcntl
import gzip
import hashlib
import os
import re
import shutil
import tempfile

from pathlib import Path


LOG_DIR = Path.home() / ".local/state/mxm-pysystemtrade/logs"

INVOCATION_PATTERN = re.compile(
    r"^\d{8}T\d{6}Z-[A-Za-z0-9]+\.log$"
)

CHUNK_SIZE = 1024 * 1024


def sha256_stream(handle):
    digest = hashlib.sha256()

    while chunk := handle.read(CHUNK_SIZE):
        digest.update(chunk)

    return digest.hexdigest()


def has_completion_marker(handle, process):
    handle.seek(0, os.SEEK_END)
    size = handle.tell()
    handle.seek(max(0, size - 8192))

    lines = handle.read().splitlines()

    if not lines:
        return False

    pattern = (
        rb"=== END "
        + re.escape(process.encode())
        + rb" \S+ exit_status=\d+ ==="
    )

    return re.fullmatch(pattern, lines[-1]) is not None


def compress_verified(source, handle):
    destination = source.with_suffix(".log.gz")

    if destination.exists():
        raise FileExistsError(
            f"Archive already exists: {destination}"
        )

    temporary = None

    try:
        with tempfile.NamedTemporaryFile(
            dir=source.parent,
            prefix=".compress-",
            delete=False,
        ) as raw:
            temporary = Path(raw.name)

            handle.seek(0)
            original_digest = sha256_stream(handle)
            handle.seek(0)

            with gzip.GzipFile(
                filename=source.name,
                mode="wb",
                fileobj=raw,
                compresslevel=6,
                mtime=0,
            ) as compressed:
                shutil.copyfileobj(
                    handle, compressed, CHUNK_SIZE
                )

            raw.flush()
            os.fsync(raw.fileno())

        with gzip.open(temporary, "rb") as archived:
            archive_digest = sha256_stream(archived)

        if archive_digest != original_digest:
            raise RuntimeError(
                "Archive verification failed"
            )

        # Publish without replacing an existing archive.
        os.link(temporary, destination)

        # Persist the archive directory entry before removing
        # the redundant uncompressed representation.
        directory_fd = os.open(
            source.parent, os.O_RDONLY | os.O_DIRECTORY
        )

        try:
            os.fsync(directory_fd)
            source.unlink()
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

        return destination

    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def maintain_log(source, latest, process, dry_run=False):
    if source.is_symlink():
        return "SKIP", "Symbolic link"

    with source.open("rb") as handle:
        try:
            fcntl.flock(
                handle.fileno(),
                fcntl.LOCK_EX | fcntl.LOCK_NB,
            )
        except BlockingIOError:
            return "SKIP", "Active writer"

        # Never compress the latest invocation.
        if source.resolve() == latest.resolve():
            return "SKIP", "Latest invocation"

        if not has_completion_marker(handle, process):
            return "SKIP", "No completion marker"

        if source.with_suffix(".log.gz").exists():
            return "ERROR", "Archive already exists"

        if dry_run:
            return "ELIGIBLE", "Completed invocation"

        original_size = source.stat().st_size
        destination = compress_verified(source, handle)
        compressed_size = destination.stat().st_size

        return (
            "COMPRESSED",
            f"{original_size} -> {compressed_size} bytes",
        )


def maintain_logs(log_dir, dry_run=False):
    errors = 0

    for directory in sorted(log_dir.glob("run_*")):
        if not directory.is_dir() or directory.is_symlink():
            continue

        latest = directory / "latest.log"

        # Without a valid latest pointer, preserve all logs.
        if not latest.is_file():
            print(f"ERROR {directory}: invalid latest pointer")
            errors += 1
            continue

        for source in sorted(directory.glob("*.log")):
            if not INVOCATION_PATTERN.fullmatch(source.name):
                continue

            try:
                status, message = maintain_log(
                    source,
                    latest,
                    directory.name,
                    dry_run=dry_run,
                )
            except Exception as exc:
                status = "ERROR"
                message = f"{type(exc).__name__}: {exc}"

            print(
                f"{status:12} "
                f"{directory.name}/{source.name}: {message}"
            )

            if status == "ERROR":
                errors += 1

    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument(
        "--log-dir",
        type=Path,
        default=LOG_DIR,
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Identify eligible logs without modifying files",
    )

    args = parser.parse_args()

    if not args.log_dir.is_dir():
        parser.error(
            f"Log directory does not exist: {args.log_dir}"
        )

    errors = maintain_logs(
        args.log_dir,
        dry_run=args.dry_run,
    )

    print(f"Maintenance errors: {errors}")

    return int(errors != 0)


if __name__ == "__main__":
    raise SystemExit(main())
