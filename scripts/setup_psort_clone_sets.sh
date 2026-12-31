#!/usr/bin/env bash

set -Eeuo pipefail

usage() {
    cat <<'EOF'
Usage: scripts/setup_psort_clone_sets.sh [--start 2] [--end 13]

Creates and populates psort inbox clone sets 2 through 13 on
/mnt/i, /mnt/j, and /mnt/k. Existing sets and members are reused.
EOF
}

start=2
end=13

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
   ((start < 2 || end > 13 || start > end)); then
    echo "Clone-set range must be 2 through 13, with start no greater than end." >&2
    exit 1
fi

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$repo_root"

for root in /mnt/i /mnt/j /mnt/k; do
    if [[ ! -d "$root" ]]; then
        echo "Drive root is missing or not mounted: $root" >&2
        exit 1
    fi
done

for number in $(seq "$start" "$end"); do
    set_name="psort inbox $number"
    directory_name="psort_inbox_$number"

    list_output=$(uv run dsync clones list)
    if ! grep -Fxq "$set_name" <<<"$list_output"; then
        echo "Creating clone set: $set_name"
        uv run dsync clones create "$set_name"
        list_output=$(uv run dsync clones list)
    else
        echo "Clone set already exists: $set_name"
    fi

    for root in /mnt/i /mnt/j /mnt/k; do
        directory="$root/psort_inboxes/$directory_name"
        relative="psort_inboxes/$directory_name"

        if [[ ! -d "$directory" ]]; then
            echo "Clone directory is missing: $directory" >&2
            exit 1
        fi
        if [[ ! -f "$root/.dsync/drive.json" ]]; then
            echo "Drive is not initialized with dsync: $root" >&2
            exit 1
        fi
        if ! grep -Fq "$root / $relative" <<<"$list_output"; then
            echo "Adding member: $set_name <- $directory"
            uv run dsync clones add "$set_name" "$root" "$directory"
            list_output=$(uv run dsync clones list)
        else
            echo "Member already exists: $set_name <- $directory"
        fi
    done
done

echo "Finished adding psort clone sets $start through $end."
