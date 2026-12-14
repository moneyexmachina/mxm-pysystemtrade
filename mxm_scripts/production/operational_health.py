#!/usr/bin/env python3
"""Read-only operational health assessment for MXM v0.1."""

import argparse
from contextlib import redirect_stdout
import datetime as dt
import json
import mmap
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

with redirect_stdout(sys.stderr):
    import pandas as pd

    from sysdata.data_blob import dataBlob
    from sysproduction.data.reports import dataReports
    from sysproduction.reporting.data.status import (
        get_control_status_list_for_all_processes_as_df,
        get_control_config_list_for_all_processes_as_df,
        get_control_data_list_for_all_methods_as_df,
        get_methods_dict,
    )

UTC = dt.timezone.utc

LOG_DIR = (
    Path.home()
    / ".local/state/mxm-pysystemtrade/logs"
)

SERVICES = (
    "cron.service",
    "ibgateway-paper.service",
    "mongodb.service",
    "openbao-proxy.service",
    "tailscaled.service",
)

# Entry-point name differs from native process-control name.
PROCESS_ALIASES = {
    "run_daily_price_updates": "run_daily_prices_updates",
}

# Reserved by MXM convention, not by the native allocator.
# Native allocation starts at 100 and uses the lowest free ID.
BROKER_DIAGNOSTIC_CLIENT_ID = 9876

START_WARN = 60
START_FAIL = 300
STOP_GRACE = 60

GATES = []


def gate(key, status, subject, observed, expected=""):
    GATES.append({
        "id": key,
        "status": status,
        "subject": subject,
        "observed": str(observed),
        "expected": str(expected),
    })


def command(*args):
    result = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if result.returncode:
        raise RuntimeError(
            f"{' '.join(args)}: {result.stderr.strip()}"
        )
    return result.stdout.strip()


def timestamp(value):
    if value is None or str(value) in ("???", "NaT", "None", ""):
        return None

    parsed = pd.Timestamp(value)

    if pd.isna(parsed):
        return None

    if parsed.tzinfo is None:
        parsed = parsed.tz_localize("UTC")

    return parsed.to_pydatetime().astimezone(UTC)


def threshold(value, warn, fail):
    if value >= fail:
        return "FAIL"
    if value >= warn:
        return "WARN"
    return "PASS"


def infrastructure():
    disk = shutil.disk_usage("/")
    used = 100 * disk.used / disk.total

    gate(
        "INF-001", threshold(used, 80, 90),
        "Root filesystem",
        f"{used:.1f}% used",
        "Below 80%",
    )

    mem = {}

    for line in Path("/proc/meminfo").read_text().splitlines():
        key, value = line.split(":", 1)
        mem[key] = int(value.split()[0])

    available = 100 * mem["MemAvailable"] / mem["MemTotal"]

    gate(
        "INF-002", threshold(100 - available, 85, 95),
        "Available memory",
        f"{available:.1f}%",
        "At least 15%",
    )

    zone = command(
        "timedatectl", "show", "-p", "Timezone", "--value"
    )
    synced = command(
        "timedatectl", "show",
        "-p", "NTPSynchronized", "--value",
    )

    gate(
        "INF-003",
        "PASS" if zone in ("Etc/UTC", "UTC") and synced == "yes"
        else "FAIL",
        "System clock",
        f"timezone={zone}, synchronised={synced}",
        "UTC and synchronised",
    )

    failed = command(
        "systemctl", "--failed", "--no-legend",
        "--no-pager", "--plain",
    )

    gate(
        "INF-004",
        "PASS" if not failed else "WARN",
        "Failed systemd units",
        failed or "None",
        "None",
    )

    for service in SERVICES:
        state = command(
            "systemctl", "show", service,
            "-p", "ActiveState", "--value",
        )

        gate(
            "SVC-001",
            "PASS" if state == "active" else "FAIL",
            service, state, "active",
        )


def expand_weekdays(expression):
    """Supported MXM cron syntax: *, numeric days and ranges."""

    if expression == "*":
        return set(range(7))

    result = set()

    for part in expression.split(","):
        if "-" in part:
            first, last = map(int, part.split("-"))
            result.update(range(first, last + 1))
        else:
            result.add(int(part))

    if not result.issubset(set(range(8))):
        raise ValueError(f"Invalid weekdays: {expression}")

    return {day % 7 for day in result}


def installed_schedule():
    schedule = {}

    for line in command("crontab", "-l").splitlines():
        line = line.strip()

        if not line or line.startswith("#"):
            continue

        if "$RUNNER" not in line:
            continue

        minute, hour, dom, month, dow, runner, process = (
            line.split()
        )

        if (
            dom != "*" or month != "*"
            or not minute.isdigit()
            or not hour.isdigit()
            or runner != "$RUNNER"
        ):
            raise ValueError(f"Unsupported cron entry: {line}")

        if process in schedule:
            raise ValueError(f"Duplicate cron process: {process}")

        schedule[process] = (
            int(hour), int(minute), expand_weekdays(dow)
        )

    if not schedule:
        raise RuntimeError("No MXM production cron entries found")

    return schedule


def most_recent_due(specification, now):
    hour, minute, weekdays = specification

    for days_back in range(8):
        day = now.date() - dt.timedelta(days=days_back)

        # Python: Monday=0. Cron: Sunday=0.
        cron_day = (day.weekday() + 1) % 7

        if cron_day not in weekdays:
            continue

        candidate = dt.datetime.combine(
            day, dt.time(hour, minute), UTC
        )

        if candidate <= now:
            return candidate

    raise RuntimeError("Unable to determine expected invocation")


def stop_deadline(due, end_time):
    stop = dt.time.fromisoformat(str(end_time))
    deadline = dt.datetime.combine(due.date(), stop, UTC)

    if deadline <= due:
        deadline += dt.timedelta(days=1)

    return deadline


def last_marker(mapping, prefix):
    marker = prefix.encode()
    offset = len(mapping)

    while offset > 0:
        index = mapping.rfind(marker, 0, offset)

        if index < 0:
            return None

        if index == 0 or mapping[index - 1:index] == b"\n":
            end = mapping.find(b"\n", index)

            if end < 0:
                end = len(mapping)

            return mapping[index:end].decode(
                "utf-8", errors="replace"
            )

        offset = index

    return None


def process_log_path(process):
    """Locate the latest invocation, supporting legacy log files."""
    latest = LOG_DIR / process / "latest.log"

    if latest.is_symlink() or latest.exists():
        return latest

    return LOG_DIR / f"{process}.log"


def runner_state(process):
    path = process_log_path(process)

    if not path.exists() or path.stat().st_size == 0:
        return None, None, None

    # Search backwards in the binary log without loading the
    # potentially multi-gigabyte file into Python memory.
    with path.open("rb") as handle:
        with mmap.mmap(
            handle.fileno(), 0, access=mmap.ACCESS_READ
        ) as mapping:
            start = last_marker(
                mapping, f"=== START {process} "
            )
            end = last_marker(
                mapping, f"=== END {process} "
            )

    start_time = None
    end_time = None
    exit_status = None

    if start:
        start_time = timestamp(start.split()[3])

    if end:
        end_time = timestamp(end.split()[3])
        match = re.search(r"exit_status=(\d+)", end)

        if match:
            exit_status = int(match.group(1))

    return start_time, end_time, exit_status


def live_pid(pid, entrypoint):
    if pid <= 0:
        return False

    try:
        args = (
            Path(f"/proc/{pid}/cmdline")
            .read_bytes()
            .split(b"\x00")
        )
        expected = f"sysproduction.{entrypoint}".encode()
        return expected in args

    except (FileNotFoundError, ProcessLookupError):
        return False


def process_checks(schedule, controls, configs, now):
    cycles = {}

    for entrypoint, spec in schedule.items():
        native = PROCESS_ALIASES.get(entrypoint, entrypoint)
        due = most_recent_due(spec, now)

        if native not in controls.index or native not in configs.index:
            gate(
                "PRC-000", "UNKNOWN", entrypoint,
                "Native process record missing",
            )
            continue

        row = controls.loc[native]
        cfg = configs.loc[native]
        deadline = stop_deadline(due, cfg["end_time"])

        configured_start = dt.time.fromisoformat(
            str(cfg["start_time"])
        )
        cron_start = due.time()

        gate(
            "CFG-001",
            "PASS" if configured_start == cron_start else "FAIL",
            entrypoint,
            f"native={configured_start}, cron={cron_start}",
            "Matching start times",
        )

        start, end, exit_code = runner_state(entrypoint)

        if start is None or start < due:
            waiting = (now - due).total_seconds()

            gate(
                "PRC-001",
                "FAIL" if waiting > START_FAIL else "UNKNOWN",
                entrypoint,
                f"No invocation found for {due.isoformat()}",
                "Scheduled invocation",
            )
            continue

        delay = (start - due).total_seconds()

        gate(
            "PRC-001",
            threshold(delay, START_WARN, START_FAIL),
            entrypoint,
            f"Started {delay:.0f}s after schedule",
            "Within 60s",
        )

        native_start = timestamp(row["start"])
        native_end = timestamp(row["end"])

        agreement = (
            native_start is not None
            and abs((native_start - start).total_seconds()) <= 15
        )

        gate(
            "PRC-004",
            "PASS" if agreement else "FAIL",
            entrypoint,
            f"runner={start}, native={native_start}",
            "Start timestamps agree within 15s",
        )

        running = str(row["running"]).lower() == "running"
        completed = end is not None and end >= start

        cycles[native] = {
            "start": start,
            "end": end if completed else None,
            "deadline": deadline,
            "running": running,
            "entrypoint": entrypoint,
        }

        if completed:
            gate(
                "PRC-002",
                "PASS" if exit_code == 0 else "FAIL",
                entrypoint,
                f"COMPLETED, exit_status={exit_code}",
                "Exit status 0",
            )

            gate(
                "PRC-003",
                "PASS" if end <= deadline + dt.timedelta(
                    seconds=STOP_GRACE
                ) else "FAIL",
                entrypoint,
                f"Ended {end.isoformat()}",
                f"Deadline {deadline.isoformat()}",
            )

            end_agreement = (
                not running
                and native_end is not None
                and abs((native_end - end).total_seconds()) <= 15
            )

            gate(
                "PRC-004",
                "PASS" if end_agreement else "FAIL",
                f"{entrypoint}: completion",
                f"runner={end}, native={native_end}",
                "Completion records agree",
            )

        else:
            pid = int(row["PID"])
            alive = live_pid(pid, entrypoint)

            gate(
                "PRC-005",
                "PASS" if running and alive else "FAIL",
                entrypoint,
                f"Native running={running}, PID={pid}, live={alive}",
                "Matching live process",
            )

            gate(
                "PRC-003",
                "PASS" if now <= deadline + dt.timedelta(
                    seconds=STOP_GRACE
                ) else "FAIL",
                entrypoint,
                "RUNNING",
                f"Deadline {deadline.isoformat()}",
            )

    if "run_backups" not in schedule:
        state = (
            str(controls.loc["run_backups", "status"])
            if "run_backups" in controls.index
            else "UNKNOWN"
        )

        gate(
            "CFG-002",
            "PASS" if state == "STOP" else "UNKNOWN",
            "Backups",
            f"Not scheduled; native state={state}",
            "Intentionally disabled",
        )

    return cycles


def method_checks(methods, method_config, cycles, reports, now):
    for process, configured in method_config.items():
        if process not in cycles:
            continue

        cycle = cycles[process]

        if process == "run_reports":
            required = set(reports)
        elif process == "run_cleaners":
            # Active cleaner selection not yet independently
            # established. Avoid treating inactive methods as failures.
            required = {
                "clean_backtest_states",
                "clean_echo_files",
            }
        else:
            required = set(configured)

        for method in sorted(required):
            cfg = configured.get(method, {})
            subject = f"{process}/{method}"

            if cfg.get("run_on_completion_only") and cycle["running"]:
                continue

            rows = methods[
                (methods["process_name"] == process)
                & (methods["method_or_strategy"] == method)
            ]

            if len(rows) != 1:
                gate(
                    "MTH-001", "UNKNOWN", subject,
                    f"Found {len(rows)} native records",
                    "Exactly one record",
                )
                continue

            row = rows.iloc[0]
            start = timestamp(row["last_start"])
            end = timestamp(row["last_end"])

            fresh_completion = (
                start is not None
                and end is not None
                and start >= cycle["start"]
                and end >= start
            )

            recurring = (
                cfg.get("max_executions", 1) != 1
                and cycle["running"]
            )

            if recurring:
                frequency = cfg.get("frequency", 0)

                if frequency == 0:
                    warn_after, fail_after = 60, 300
                else:
                    warn_after = frequency * 60 + 300
                    fail_after = frequency * 60 + 900

                # Recurring methods may already have started
                # their next invocation. Evaluate the latest
                # completion independently of the latest start.
                valid_completion = (
                    end is not None
                    and cycle["start"] <= end <= now
                )

                reference = (
                    end if valid_completion else cycle["start"]
                )
                age = max(0, (now - reference).total_seconds())

                status = threshold(age, warn_after, fail_after)

                if not valid_completion and status == "PASS":
                    status = "UNKNOWN"

                # Also detect an overdue invocation in progress.
                in_progress = (
                    str(row["currently_running"]).lower() == "true"
                    and start is not None
                    and start >= cycle["start"]
                    and (end is None or start > end)
                )

                if in_progress:
                    runtime = max(
                        0, (now - start).total_seconds()
                    )
                    if runtime >= fail_after:
                        status = "FAIL"
                    elif runtime >= warn_after and status != "FAIL":
                        status = "WARN"

                gate(
                    "MTH-002", status, subject,
                    f"Last completion={end}; age={age:.0f}s",
                    f"Warning after {warn_after}s",
                )

            else:
                status = "PASS" if fresh_completion else (
                    "UNKNOWN" if cycle["running"] else "FAIL"
                )

                gate(
                    "MTH-001", status, subject,
                    f"start={start}, end={end}",
                    "Completed within current invocation",
                )


def application():
    with dataBlob() as data:
        controls = (
            get_control_status_list_for_all_processes_as_df(data)
        )
        configs = (
            get_control_config_list_for_all_processes_as_df(data)
        )
        methods = (
            get_control_data_list_for_all_methods_as_df(data)
        )

        # Native reporting may store method_or_strategy
        # as the DataFrame index rather than a column.
        if "method_or_strategy" not in methods.columns:
            methods = (
                methods
                .rename_axis("method_or_strategy")
                .reset_index()
            )
        method_config = get_methods_dict(data)

        reports = dataReports(data).get_report_configs_to_run()

        now = dt.datetime.now(UTC)
        schedule = installed_schedule()

        cycles = process_checks(
            schedule, controls, configs, now
        )

        method_checks(
            methods, method_config, cycles, reports, now
        )



def broker_checks():
    """Independent, read-only broker API health probe."""

    probe = """
import json
import sys
from ib_async import IB
from syscore.constants import arg_not_supplied
from sysbrokers.IB.ib_connection_defaults import ib_defaults
from sysbrokers.IB.ib_connection import get_broker_account

host, port, _ = ib_defaults(
    ib_ipaddress=arg_not_supplied,
    ib_port=arg_not_supplied,
)

account = get_broker_account()
ib = IB()
ib.RequestTimeout = 10

result = {
    "connected": False,
    "account_accessible": False,
    "server_time": None,
    "error": None,
}

try:
    ib.connect(
        host,
        port,
        clientId=int(sys.argv[1]),
        timeout=10,
        readonly=True,
        account=account,
    )

    result["connected"] = (
        ib.isConnected() and ib.client.isReady()
    )
    result["account_accessible"] = (
        account in ib.managedAccounts()
    )
    result["server_time"] = ib.reqCurrentTime().isoformat()

except Exception as exc:
    result["error"] = f"{type(exc).__name__}: {exc}"

finally:
    ib.disconnect()

print("MXM_BROKER_RESULT=" + json.dumps(result))
"""

    try:
        response = subprocess.run(
            [
                sys.executable, "-c", probe,
                str(BROKER_DIAGNOSTIC_CLIENT_ID),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )

    except subprocess.TimeoutExpired:
        gate(
            "BRK-001", "FAIL", "Broker API probe",
            "Probe exceeded 30-second timeout",
        )
        return

    marker = "MXM_BROKER_RESULT="
    results = [
        line[len(marker):]
        for line in response.stdout.splitlines()
        if line.startswith(marker)
    ]

    if response.returncode != 0 or not results:
        gate(
            "BRK-001", "UNKNOWN", "Broker API probe",
            f"Diagnostic process exited {response.returncode}; "
            f"{response.stderr[-500:]}",
        )
        return

    result = json.loads(results[-1])

    connected = result["connected"]

    gate(
        "BRK-001",
        "PASS" if connected else "FAIL",
        "Authenticated broker API",
        result["error"] or f"Connected and ready: {connected}",
        "Authenticated API connection",
    )

    gate(
        "BRK-002",
        (
            "PASS" if result["account_accessible"]
            else "FAIL" if connected else "UNKNOWN"
        ),
        "Expected broker account",
        f"Accessible: {result['account_accessible']}",
        "Configured account accessible",
    )

    gate(
        "BRK-003",
        (
            "PASS" if result["server_time"]
            else "FAIL" if connected else "UNKNOWN"
        ),
        "Broker API responsiveness",
        result["server_time"] or "No server response",
        "Fresh server time response",
    )


def logging_checks():
    processes = {
        path.stem for path in LOG_DIR.glob("run_*.log")
    }
    processes.update(
        path.name for path in LOG_DIR.glob("run_*")
        if path.is_dir()
    )

    for process in sorted(processes):
        path = process_log_path(process)

        if not path.is_file():
            gate(
                "LOG-001", "FAIL", process,
                "Latest invocation log unavailable",
            )
            continue

        size = path.stat().st_size / (1024 ** 2)

        gate(
            "LOG-001",
            "WARN" if size >= 500 else "PASS",
            path.name,
            f"{size:.1f} MiB",
            "Below 500 MiB",
        )


    # Include historical and compressed evidence, without
    # counting symbolic links as additional stored copies.
    total_bytes = sum(
        path.stat().st_size
        for path in LOG_DIR.rglob("*")
        if not path.is_symlink() and path.is_file()
    )

    total_gib = total_bytes / (1024 ** 3)

    gate(
        "LOG-002",
        "WARN" if total_gib >= 10 else "PASS",
        "Total log storage",
        f"{total_gib:.3f} GiB",
        "Below 10 GiB",
    )

    usage = shutil.disk_usage(LOG_DIR)
    used_pct = 100 * usage.used / usage.total
    free_gib = usage.free / (1024 ** 3)

    gate(
        "LOG-003",
        (
            "FAIL" if used_pct >= 90
            else "WARN" if used_pct >= 80
            else "PASS"
        ),
        "Log filesystem capacity",
        f"{used_pct:.1f}% used; {free_gib:.1f} GiB available",
        "Below 80% utilisation",
    )


def run_group(name, func):
    try:
        func()
    except Exception as exc:
        gate(
            f"{name}-ERROR", "UNKNOWN", name,
            f"{type(exc).__name__}: {exc}",
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Show all individual health gates",
    )
    args = parser.parse_args()

    started = dt.datetime.now(UTC)
    timer = time.monotonic()

    with redirect_stdout(sys.stderr):
        run_group("INF", infrastructure)
        run_group("APP", application)
        run_group("BRK", broker_checks)
        run_group("LOG", logging_checks)

    counts = {
        status: sum(g["status"] == status for g in GATES)
        for status in ("PASS", "WARN", "FAIL", "UNKNOWN")
    }

    overall = next(
        (
            status for status in ("FAIL", "UNKNOWN", "WARN", "PASS")
            if counts[status]
        ),
        "UNKNOWN",
    )

    report = {
        "schema_version": "0.1",
        "generated_at": started.isoformat(),
        "duration_seconds": round(time.monotonic() - timer, 2),
        "host": os.uname().nodename,
        "status": overall,
        "counts": counts,
        "gates": GATES,
    }

    if args.format == "json":
        print(json.dumps(report, indent=2))
    else:
        print("\n=== MXM OPERATIONAL HEALTH ===")
        print(f"Host: {report['host']}")
        print(f"Time: {report['generated_at']}")

        if not args.verbose:
            print("\n=== HEALTH GROUPS ===")

            groups = sorted({
                g["id"].split("-")[0] for g in GATES
            })

            for group in groups:
                members = [
                    g for g in GATES
                    if g["id"].split("-")[0] == group
                ]

                group_counts = {
                    status: sum(
                        g["status"] == status for g in members
                    )
                    for status in (
                        "PASS", "WARN", "FAIL", "UNKNOWN"
                    )
                }

                status = next(
                    s for s in (
                        "FAIL", "UNKNOWN", "WARN", "PASS"
                    )
                    if group_counts[s]
                )

                print(
                    f"[{status:7}] {group:4} "
                    + " | ".join(
                        f"{n} {s.lower()}"
                        for s, n in group_counts.items() if n
                    )
                )

            print("\n=== EXCEPTIONS ===")

        for g in GATES:
            if not args.verbose and g["status"] == "PASS":
                continue

            print(
                f"[{g['status']:7}] "
                f"{g['id']:12} "
                f"{g['subject']}"
            )
            print(f"          Observed: {g['observed']}")

            if g["status"] != "PASS" and g["expected"]:
                print(f"          Expected: {g['expected']}")

        print("\n=== SUMMARY ===")

        for status, count in counts.items():
            print(f"{status:7}: {count}")

        print(f"Overall: {overall}")
        print(f"Duration: {report['duration_seconds']}s")

    return {
        "PASS": 0,
        "WARN": 1,
        "FAIL": 2,
        "UNKNOWN": 3,
    }[overall]


if __name__ == "__main__":
    raise SystemExit(main())
