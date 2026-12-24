#!/bin/bash
set -u
# Score the paper A/B and hand it to the shared site publisher. Run by session.py when a
# day's session ends. Mechanism: ~/personal/automation/LAUNCHD.md

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${JOB_PYTHON:-/opt/local/bin/python3.13}"
AB="$PROJECT_DIR/web/pm_btc_paper.json"
notify() { /usr/bin/osascript -e "display notification \"$1\" with title \"polymarket-btc\"" 2>/dev/null; }

{
    echo "=== $(date -u '+%Y-%m-%dT%H:%M:%SZ') publish ==="
    if ! env -u PYTHONPATH "$PY" "$PROJECT_DIR/ab_report.py" --output "$AB"; then
        echo "paper A/B: report FAILED"; notify "paper A/B report failed - see logs/session.log"
    elif ! "$HOME/personal/automation/publish_site.sh" pm_btc_paper "$AB" \
            "polymarket paper A/B: $(date -u +%Y-%m-%d)" polymarket-btc; then
        notify "paper A/B publish failed - see logs/session.log"
    fi
} >> "$PROJECT_DIR/logs/session.log" 2>&1
exit 0
