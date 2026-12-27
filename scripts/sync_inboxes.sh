#!/usr/bin/env bash

set -Eeuo pipefail

usage() {
    cat <<'EOF'
Usage: scripts/sync_inboxes.sh [--start 1] [--end 13] [--yes-apply]

Registers missing dsync markers, dry-runs E: to D: and F:, then prompts before
applying each inbox. The --yes-apply option applies without prompting.
Output is saved to a new log in ~/dsync-logs, with periodic elapsed-time updates.

Inbox 1 is /mnt/<drive>/psort_inbox; later inboxes have a _2 through _13 suffix.
EOF
}

start=1
end=13
yes_apply=false

while (($#)); do
    case "$1" in
        --start)
            start=${2:?--start requires a value}
            shift 2
            ;;
        --end)
            end=${2:?--end requires a value}
            shift 2
            ;;
        --yes-apply)
            yes_apply=true
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Unknown argument: $1" >&2
            usage >&2
            exit 1
            ;;
    esac
done

if [[ ! "$start" =~ ^[0-9]+$ || ! "$end" =~ ^[0-9]+$ ]] ||
   ((start < 1 || end > 13 || start > end)); then
    echo "Inbox range must be 1 through 13, with start no greater than end." >&2
    exit 1
fi

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$repo_root"

inbox_root() {
    local drive=$1
    local number=$2

    if ((number == 1)); then
        printf '/mnt/%s/psort_inbox\n' "$drive"
    else
        printf '/mnt/%s/psort_inbox_%s\n' "$drive" "$number"
    fi
}

archive_name() {
    local archive=$1
    local number=$2

    if ((number == 1)); then
        printf 'archive-%s-psort-inbox\n' "$archive"
    else
        printf 'archive-%s-psort-inbox-%s\n' "$archive" "$number"
    fi
}

register_if_missing() {
    local root=$1
    local name=$2

    if [[ -f "$root/.dsync/drive.json" ]]; then
        echo "Already registered: $root"
        return
    fi

    echo "Registering $root as $name"
    run_with_status "Registering $root" uv run dsync init "$root" --name "$name"
}

run_with_status() (
    local label=$1
    shift
    local started=$SECONDS heartbeat_pid

    (
        timer=
        trap 'kill "$timer" 2>/dev/null || true; exit' TERM
        while true; do
            sleep 30 &
            timer=$!
            wait "$timer" || exit
            printf '[%s] Still running: %s (elapsed %ds)\n' \
                "$(date '+%Y-%m-%d %H:%M:%S%z')" "$label" "$((SECONDS - started))"
        done
    ) &
    heartbeat_pid=$!
    trap 'kill "$heartbeat_pid" 2>/dev/null || true; wait "$heartbeat_pid" 2>/dev/null || true' EXIT
    "$@"
    printf '[%s] Finished: %s (elapsed %ds)\n' \
        "$(date '+%Y-%m-%d %H:%M:%S%z')" "$label" "$((SECONDS - started))"
)

validate_markers() {
    local source=$1
    local target_d=$2
    local target_f=$3

    python3 - "$source" "$target_d" "$target_f" <<'PY'
import json
import sys
from pathlib import Path

roots = [Path(value) for value in sys.argv[1:]]
markers = {}
for root in roots:
    path = root / ".dsync" / "drive.json"
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise SystemExit(f"Cannot read dsync marker {path}: {exc}")
    marker_id = data.get("id")
    if not marker_id:
        raise SystemExit(f"Invalid dsync marker {path}: missing id")
    markers[root] = marker_id

by_id = {}
for root, marker_id in markers.items():
    if marker_id in by_id:
        raise SystemExit(
            f"Refusing to continue: {root} and {by_id[marker_id]} have the same "
            f"dsync UUID ({marker_id}). Each root must be initialized independently."
        )
    by_id[marker_id] = root
PY
}

mkdir -p "$HOME/dsync-logs"
log_file=$(mktemp "$HOME/dsync-logs/sync-inboxes-$(date '+%Y%m%d-%H%M%S')-XXXXXX.log")

{
started=$SECONDS
finish_log() {
    local status=$?
    printf '[%s] Run ended with exit status %d (elapsed %ds)\n' \
        "$(date '+%Y-%m-%d %H:%M:%S%z')" "$status" "$((SECONDS - started))"
}
trap finish_log EXIT

printf '[%s] Log: %s\n' "$(date '+%Y-%m-%d %H:%M:%S%z')" "$log_file"
printf 'Inbox range: %s through %s; automatic apply: %s\n' "$start" "$end" "$yes_apply"

for drive in d e f; do
    if ! mountpoint -q "/mnt/$drive"; then
        echo "/mnt/$drive is not mounted. Connect the drive and mount it in WSL first." >&2
        exit 1
    fi
done

for number in $(seq "$start" "$end"); do
    source=$(inbox_root e "$number")
    target_d=$(inbox_root d "$number")
    target_f=$(inbox_root f "$number")

    echo
    echo "=== Inbox $number ==="

    for pair in \
        "$source:$(archive_name a "$number")" \
        "$target_d:$(archive_name c "$number")" \
        "$target_f:$(archive_name b "$number")"; do
        root=${pair%%:*}
        name=${pair#*:}
        if [[ ! -d "$root" ]]; then
            echo "Inbox directory is missing: $root" >&2
            exit 1
        fi
        register_if_missing "$root" "$name"
    done

    validate_markers "$source" "$target_d" "$target_f"

    echo
    echo "Dry run: E: -> D:"
    run_with_status "Inbox $number dry run E: -> D:" uv run dsync sync "$source" "$target_d" --progress
    echo
    echo "Dry run: E: -> F:"
    run_with_status "Inbox $number dry run E: -> F:" uv run dsync sync "$source" "$target_f" --progress

    apply=false
    if "$yes_apply"; then
        apply=true
    elif [[ ! -t 0 ]]; then
        echo "No terminal is available for confirmation; stopping before apply for inbox $number." >&2
        exit 1
    else
        read -r -p "Apply inbox $number from E: to D: and F:? [y/N] " answer
        if [[ "$answer" == "y" || "$answer" == "Y" ]]; then
            apply=true
        fi
    fi

    if [[ "$apply" == true ]]; then
        echo
        echo "Applying: E: -> D:"
        run_with_status "Inbox $number apply E: -> D:" uv run dsync sync "$source" "$target_d" --apply --progress
        echo
        echo "Applying: E: -> F:"
        run_with_status "Inbox $number apply E: -> F:" uv run dsync sync "$source" "$target_f" --apply --progress
    else
        echo "Apply skipped for inbox $number."
    fi
done

echo
echo "Inbox synchronization range complete."
} 2>&1 | tee "$log_file"
