#!/usr/bin/env bash

set -euo pipefail

REPO_DIR="/home/mxm/mxm-pysystemtrade"
POETRY="/home/mxm/.local/bin/poetry"
LOG_DIR="/home/mxm/.local/state/mxm-pysystemtrade/logs"

export TZ=UTC
export PATH="/home/mxm/.local/bin:/usr/local/bin:/usr/bin:/bin"
export PYTHONUNBUFFERED=1

if [[ $# -ne 1 ]]; then
    echo "Usage: $0 <production_process>" >&2
    exit 2
fi

PROCESS="$1"

case "$PROCESS" in
    run_daily_fx_and_contract_updates|\
    run_daily_price_updates|\
    run_daily_update_multiple_adjusted_prices|\
    run_capital_update|\
    run_systems|\
    run_strategy_order_generator|\
    run_stack_handler|\
    run_reports|\
    run_backups|\
    run_cleaners)
        ;;
    *)
        echo "Unknown production process: $PROCESS" >&2
        exit 2
        ;;
esac

cd "$REPO_DIR"
PROCESS_LOG_DIR="$LOG_DIR/$PROCESS"
mkdir -p "$PROCESS_LOG_DIR"

# Each invocation has its own physical execution trace.
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
LOG_FILE="$(mktemp "$PROCESS_LOG_DIR/${STAMP}-XXXXXXXX.log")"

# Protect the invocation log throughout execution.
exec 9>> "$LOG_FILE"
flock -x 9

exec >> "$LOG_FILE" 2>&1

printf '\n=== START %s %s ===\n' \
    "$PROCESS" "$(date -u --iso-8601=seconds)"

# Publish the latest invocation atomically after its START
# marker has been written.
LINK_TMP="$LOG_FILE.latest"
ln -s "$(basename "$LOG_FILE")" "$LINK_TMP"
mv -Tf "$LINK_TMP" "$PROCESS_LOG_DIR/latest.log"

STATUS=0

"$POETRY" run python -m "sysproduction.${PROCESS}" </dev/null \
    || STATUS=$?

printf '=== END %s %s exit_status=%s ===\n' \
    "$PROCESS" "$(date -u --iso-8601=seconds)" "$STATUS"

exit "$STATUS"
