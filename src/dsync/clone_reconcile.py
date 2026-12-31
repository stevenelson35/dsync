"""One-step reconciliation plans for clone sets."""

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import clone_queue
from .clone_compare import Comparison, compare_set
from .clones import CloneError, CloneRegistry


@dataclass(frozen=True)
class ReconcileAction:
    set_name: str
    path: str
    source_drive: str
    source_name: str
    source_member: str
    member_number: int
    size: int
    digest: str
    target_names: tuple[str, ...]


@dataclass(frozen=True)
class ReconcilePlan:
    set_name: str
    differing: int
    missing_actions: tuple[ReconcileAction, ...]
    conflict_paths: tuple[str, ...]


def _pending_paths(registry: CloneRegistry, set_name: str) -> set[str]:
    set_row = registry.get_set(set_name)
    paths: set[str] = set()
    for job in clone_queue.jobs(registry):
        if job["name"] != set_name or job["cancelled"] or not job["pending"]:
            continue
        paths.add(job["path"])
    return paths


def plan_set(
    registry: CloneRegistry,
    set_name: str,
    *,
    full: bool = True,
    progress: Callable[[str, int, int, int], None] | None = None,
) -> ReconcilePlan:
    comparison = compare_set(registry, set_name, full=full, progress=progress)
    members = registry.members(set_name)
    pending = _pending_paths(registry, set_name)
    actions: list[ReconcileAction] = []
    conflicts: list[str] = []
    differing = 0

    for row in comparison.differences():
        differing += 1
        path = row["path"]
        if path in pending:
            continue
        details = comparison.details(path).fetchall()
        files = [detail for detail in details if detail["kind"] == "file"]
        missing = [detail for detail in details if detail["kind"] is None]
        if (
            len(details) != len(members)
            or len(files) == 0
            or len(missing) == 0
            or any(detail["kind"] not in (None, "file") for detail in details)
        ):
            conflicts.append(path)
            continue
        if len({(detail["size"], detail["digest"]) for detail in files}) != 1:
            conflicts.append(path)
            continue

        source = files[0]
        source_key = (source["drive_id"], source["relative_path"])
        member_number = next(
            (index for index, member in enumerate(members, 1)
             if (member["drive_id"], member["relative_path"]) == source_key),
            None,
        )
        if member_number is None:
            conflicts.append(path)
            continue
        target_names = tuple(
            member["drive_name"]
            for member in members
            if (member["drive_id"], member["relative_path"]) != source_key
        )
        actions.append(ReconcileAction(
            set_name=set_name,
            path=path,
            source_drive=source["drive_id"],
            source_name=source["drive_name"],
            source_member=source["relative_path"],
            member_number=member_number,
            size=source["size"],
            digest=source["digest"],
            target_names=target_names,
        ))

    return ReconcilePlan(set_name, differing, tuple(actions), tuple(conflicts))


def apply_plan(
    registry: CloneRegistry,
    plan: ReconcilePlan,
    *,
    progress: Callable[[str], None] | None = None,
) -> tuple[int, int]:
    if not plan.missing_actions:
        return 0, 0

    queued = 0
    pending_targets = 0
    members_snapshot = tuple(
        (member["drive_id"], member["relative_path"])
        for member in registry.members(plan.set_name)
    )
    with clone_queue.job_lock(registry):
        for action in plan.missing_actions:
            if progress:
                progress(f"Queueing {plan.set_name}: {action.path}")
            job_id = clone_queue.add_file(
                registry,
                plan.set_name,
                action.member_number,
                action.path,
                expected_member=(action.source_drive, action.source_member),
                expected_digest=action.digest,
                expected_members=members_snapshot,
            )
            queued += 1
            remaining = clone_queue.apply_job(
                registry,
                job_id,
                progress=progress,
            )
            pending_targets += remaining
    return queued, pending_targets


def verify_set(
    registry: CloneRegistry,
    set_name: str,
    *,
    full: bool = True,
    progress: Callable[[str, int, int, int], None] | None = None,
) -> Comparison:
    return compare_set(registry, set_name, full=full, progress=progress)
