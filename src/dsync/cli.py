"""Command line interface for dsync."""

import json
import sqlite3
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Annotated, Callable

import typer

from . import inventory
from . import local_moves
from . import clone_copy
from . import clone_delete
from . import clone_directory_delete
from . import clone_discovery
from . import clone_queue
from . import clone_rename
from . import clone_reconcile
from .clone_compare import compare_set
from .clones import CloneError, CloneRegistry
from .compare import compare
from .sync import SyncError, assert_synced, run

app = typer.Typer(no_args_is_help=True, help="Safe checksum-backed removable-drive synchronization.")
clones_app = typer.Typer(no_args_is_help=True, help="Manage portable clone-set definitions.")
app.add_typer(clones_app, name="clones")


def _registry() -> CloneRegistry:
    return CloneRegistry(Path.home() / ".local" / "share" / "dsync" / "clones.sqlite3")


@app.command("tui")
def terminal_ui() -> None:
    """Open the clone dashboard and file browser."""
    from .tui import DsyncApp

    DsyncApp(Path.home() / ".local" / "share" / "dsync" / "clones.sqlite3").run()


def _show_local_move(registry: CloneRegistry, move_id: str) -> sqlite3.Row:
    move = local_moves.describe_move(registry, move_id)
    staged, ready, partial = local_moves._names(move["id"])
    source, destination = Path(move["source_dir"]), Path(move["destination_dir"])
    typer.echo(f"Local move {move['id']} ({move['status']})")
    typer.echo(f"  Source: {source / move['name']}\n  Staged source: {source / staged}")
    typer.echo(f"  Destination: {destination / move['name']}\n  Staged destination: {destination / ready}"
               f"\n  Partial: {destination / partial}")
    typer.echo(f"  {move['size']:,} bytes; SHA-256 {move['digest']}")
    return move


@app.command("local-move-list")
def local_move_list() -> None:
    """List local cross-filesystem move journals."""
    registry = _registry()
    try:
        for move in local_moves.moves(registry):
            _show_local_move(registry, move["id"])
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@app.command("local-move-resume")
def local_move_resume(move_id: str) -> None:
    """Review and resume a journaled cross-filesystem move."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            move = _show_local_move(registry, move_id)
            if move["status"] == "completed":
                typer.echo("Move already completed.")
                return
            if move["status"] == "cancelled":
                raise CloneError("This move was cancelled.")
            typer.echo("Resuming may remove the original source after verifying the destination. "
                       "No existing destination will be overwritten.")
            if not typer.confirm("Resume this move?", default=False):
                typer.echo("Move unchanged.")
                return
            last_report = time.monotonic()

            def progress(message: str) -> None:
                nonlocal last_report
                now = time.monotonic()
                if not message.startswith("Copying or verifying:") or now - last_report >= 5:
                    typer.echo(message)
                    last_report = now

            local_moves.finish_move(registry, move["id"], progress=progress)
            typer.echo("Move completed.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@app.command("local-move-cancel")
def local_move_cancel(move_id: str) -> None:
    """Cancel a move when its original source is still verified and unstaged."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            move = _show_local_move(registry, move_id)
            typer.echo("The source remains; any partial, staged destination, or published destination is retained.")
            if not typer.confirm("Cancel this move without removing any files?", default=False):
                typer.echo("Move unchanged.")
                return
            local_moves.cancel_move(registry, move["id"])
            typer.echo("Move cancelled; no files were removed.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@app.command("local-move-reconcile")
def local_move_reconcile(move_id: str) -> None:
    """Record an inspected missing staged source as resolved."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            move = _show_local_move(registry, move_id)
            typer.echo("A missing staged source may have been removed or moved elsewhere. Inspect both source "
                       "names and the destination; this records your resolution, not proof of removal.")
            if typer.prompt("Type RECONCILE to record this move as resolved", default="",
                            show_default=False) != "RECONCILE":
                typer.echo("Move unchanged.")
                return
            local_moves.reconcile_move(registry, move["id"])
            typer.echo("Move recorded as resolved; no files were removed.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("create")
def clones_create(name: str) -> None:
    """Create an empty clone set."""
    registry = _registry()
    try:
        registry.create(name)
        typer.echo(f"Created clone set {name!r}.")
    except CloneError as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("add")
def clones_add(name: str, root: Path, directory: Path) -> None:
    """Add DIRECTORY inside a registered dsync ROOT."""
    registry = _registry()
    try:
        registry.add_member(name, root, directory)
        typer.echo(f"Added {directory} to {name!r}.")
    except (CloneError, inventory.InventoryError, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("remove")
def clones_remove(name: str, member_number: int) -> None:
    """Remove a member's records without deleting its files."""
    registry = _registry()
    try:
        members = registry.members(name)
        if member_number < 1 or member_number > len(members):
            raise CloneError(f"Member number must be between 1 and {len(members)}.")
        member = members[member_number - 1]
        registry.check_member_removal(name, member["drive_id"], member["relative_path"])
        expected = tuple((m["drive_id"], m["drive_name"], m["relative_path"], m["root"]) for m in members)
        typer.echo(f"Remove from {name!r}: {member['drive_name']} [{member['drive_id']}]\n"
                   f"  {member['root'] or '(not mapped)'} / {member['relative_path']}")
        typer.echo("Files will not be deleted. Other registries and their jobs will not be changed.")
        typer.confirm("Remove this member and its cached comparison entries?", abort=True)
        registry.remove_member(name, member["drive_id"], member["relative_path"], expected_members=expected)
        typer.echo("Member removed. Compare again; update other registries separately.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("map")
def clones_map(root: Path) -> None:
    """Map a registered root to this computer."""
    registry = _registry()
    try:
        drive_id = registry.map_drive(root)
        typer.echo(f"Mapped {drive_id} to {root}.")
    except (CloneError, inventory.InventoryError, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("discover")
def clones_discover(
    search_root: Path,
    depth: Annotated[int, typer.Option(min=0, help="Maximum directory levels below SEARCH_ROOT.")] = 2,
    apply: Annotated[bool, typer.Option(help="Apply the displayed mappings.")] = False,
) -> None:
    """Find known drive markers and preview or apply local mappings."""
    registry = _registry()
    last_report = time.monotonic()

    def report(checked: int) -> None:
        nonlocal last_report
        now = time.monotonic()
        if now - last_report >= 5:
            typer.echo(f"Checked {checked:,} directories for drive markers.")
            last_report = now

    try:
        with clone_queue.job_lock(registry) if apply else nullcontext():
            typer.echo(f"Searching {search_root} to depth {depth}; directory symlinks are not followed.")
            plan = clone_discovery.discover(registry, search_root, depth, progress=report)
            for item in plan.mappings:
                previous = item.previous or "(not mapped)"
                typer.echo(f"  {item.name} [{item.drive_id[:8]}]: {previous} -> {item.root}")
            for drive_id, root in plan.displaced:
                typer.echo(f"  [{drive_id[:8]}]: {root} -> (not mapped; path now belongs to another drive)")
            if not plan.mappings:
                typer.echo("No known clone drives found in the searched directories.")
            elif apply:
                clone_discovery.apply(registry, plan)
                typer.echo("Mappings updated.")
            else:
                typer.echo("Preview only. Add --apply to update these mappings.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("list")
def clones_list() -> None:
    """List clone sets and their locally mapped roots."""
    registry = _registry()
    try:
        for item in registry.sets():
            typer.echo(item["name"])
            for number, member in enumerate(registry.members(item["name"]), start=1):
                root = member["root"] or "(not mapped)"
                typer.echo(f"  {number}. {member['drive_name']} [{member['drive_id']}]: "
                           f"{root} / {member['relative_path']}")
    finally:
        registry.close()


@clones_app.command("compare")
def clones_compare(
    name: str,
    full: Annotated[bool, typer.Option(help="Rehash all files rather than using cached checksums.")] = False,
    paths: Annotated[bool, typer.Option(help="Print differing paths.")] = False,
) -> None:
    """Scan every member and compare regular files and directories."""
    registry = _registry()
    previous_label = ""
    last_report = 0.0
    latest = (0, 0, 0)

    def report(label: str, checked: int, hashed: int, reused: int) -> None:
        nonlocal previous_label, last_report, latest
        now = time.monotonic()
        if label != previous_label:
            if previous_label:
                typer.echo(f"{previous_label}: {latest[0]:,} files checked ({latest[1]:,} hashed, "
                           f"{latest[2]:,} cached).")
            typer.echo(f"Scanning {label} (total unknown until complete).")
            previous_label, last_report = label, now
        elif now - last_report >= 5:
            typer.echo(f"{label}: {checked:,} files checked ({hashed:,} hashed, {reused:,} cached).")
            last_report = now
        latest = checked, hashed, reused

    try:
        comparison = compare_set(registry, name, full=full, progress=report)
        if previous_label:
            typer.echo(f"{previous_label}: {latest[0]:,} files checked ({latest[1]:,} hashed, "
                       f"{latest[2]:,} cached).")
        count = 0
        for row in comparison.differences():
            count += 1
            if paths:
                typer.echo(
                    f"{row['path']}\t{row['present']}/{comparison.members} present; "
                    f"{row['versions']} version(s)"
                )
                for detail in comparison.details(row["path"]):
                    label = f"{detail['drive_name']} [{detail['drive_id'][:8]}]:{detail['relative_path']}"
                    if detail["kind"] == "file":
                        value = f"{detail['size']:,} bytes; SHA-256 {detail['digest']}"
                    else:
                        value = "directory" if detail["kind"] == "dir" else "missing"
                    typer.echo(f"  {label}: {value}")
        if count:
            typer.echo(f"{count:,} differing path(s).")
            raise typer.Exit(2)
        typer.echo("No differences found during the scans.")
    except (CloneError, sqlite3.Error) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("reconcile")
def clones_reconcile(
    name: str,
    apply: Annotated[bool, typer.Option(help="Queue and apply missing regular-file copies.")] = False,
    full: Annotated[bool, typer.Option(help="Rehash all files before reconciliation.")] = True,
) -> None:
    """Preview or apply a single-command reconciliation for a clone set."""
    registry = _registry()
    try:
        plan = clone_reconcile.plan_set(registry, name, full=full)
        typer.echo(
            f"{name}: {plan.differing:,} differing path(s); "
            f"{len(plan.missing_actions):,} missing-copy action(s); "
            f"{len(plan.conflict_paths):,} conflict/action(s) requiring review."
        )
        for action in plan.missing_actions[:20]:
            targets = ", ".join(action.target_names)
            typer.echo(f"  Restore {action.path} from {action.source_name} to {targets}")
        if len(plan.missing_actions) > 20:
            typer.echo(f"  ... and {len(plan.missing_actions) - 20:,} more missing-copy actions")
        for path in plan.conflict_paths[:20]:
            typer.echo(f"  Review conflict or non-missing difference: {path}")
        if len(plan.conflict_paths) > 20:
            typer.echo(f"  ... and {len(plan.conflict_paths) - 20:,} more conflicts")

        if not apply:
            typer.echo("Preview only. Add --apply to queue and copy the missing regular files.")
            if plan.differing:
                raise typer.Exit(2)
            return
        if plan.missing_actions and not typer.confirm(
            f"Queue and apply {len(plan.missing_actions)} missing-copy job(s)?"
        ):
            raise typer.Abort()

        queued, pending = clone_reconcile.apply_plan(registry, plan)
        typer.echo(f"Queued and applied {queued:,} missing-copy job(s); {pending:,} target(s) remain pending.")
        comparison = clone_reconcile.verify_set(registry, name, full=full)
        count = sum(1 for _ in comparison.differences())
        if count:
            typer.echo(f"{count:,} differing path(s) remain after reconciliation.")
            raise typer.Exit(2)
        typer.echo("Full verification passed: all clone members match.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("reconcile-group")
def clones_reconcile_group(
    group_name: str,
    apply: Annotated[bool, typer.Option(help="Queue and apply missing regular-file copies.")] = False,
    full: Annotated[bool, typer.Option(help="Rehash all files before reconciliation.")] = True,
) -> None:
    """Preview or reconcile every clone set in a named group."""
    registry = _registry()
    try:
        group = next((row for row in registry.groups() if row["name"] == group_name), None)
        if group is None:
            raise CloneError(f"Clone-set group {group_name!r} does not exist.")
        set_rows = registry.group_sets(group["id"])
        plans = [clone_reconcile.plan_set(registry, row["name"], full=full) for row in set_rows]

        missing = sum(len(plan.missing_actions) for plan in plans)
        differing = sum(plan.differing for plan in plans)
        conflicts = sum(len(plan.conflict_paths) for plan in plans)
        typer.echo(
            f"{group_name}: {len(plans):,} set(s); {differing:,} differing path(s); "
            f"{missing:,} missing-copy action(s); {conflicts:,} conflict/action(s) requiring review."
        )
        for plan in plans:
            if plan.differing:
                typer.echo(
                    f"  {plan.set_name}: {plan.differing:,} differing; "
                    f"{len(plan.missing_actions):,} missing-copy; "
                    f"{len(plan.conflict_paths):,} review"
                )

        if not apply:
            typer.echo("Preview only. Add --apply to queue and copy missing regular files.")
            if differing:
                raise typer.Exit(2)
            return
        if missing and not typer.confirm(
            f"Queue and apply {missing} missing-copy job(s) across {len(plans)} set(s)?"
        ):
            raise typer.Abort()

        queued = pending = 0
        for plan in plans:
            current_queued, current_pending = clone_reconcile.apply_plan(registry, plan)
            queued += current_queued
            pending += current_pending
        typer.echo(f"Queued and applied {queued:,} missing-copy job(s); {pending:,} target(s) remain pending.")

        remaining = []
        for plan in plans:
            comparison = clone_reconcile.verify_set(registry, plan.set_name, full=full)
            count = sum(1 for _ in comparison.differences())
            if count:
                remaining.append((plan.set_name, count))
        if remaining:
            for name, count in remaining:
                typer.echo(f"  {name}: {count:,} differing path(s) remain")
            raise typer.Exit(2)
        typer.echo("Full verification passed: every selected clone set matches.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("queue-add")
def clones_queue_add(name: str, member: int, path: str) -> None:
    """Queue a file already in MEMBER for copying to other members."""
    registry = _registry()
    last_report = time.monotonic()

    def report() -> None:
        nonlocal last_report
        now = time.monotonic()
        if now - last_report >= 5:
            typer.echo("Still hashing the source file...")
            last_report = now

    try:
        typer.echo("Hashing source file; no files will be copied yet.")
        with clone_queue.job_lock(registry):
            job_id = clone_queue.add_file(registry, name, member, path, progress=report)
        typer.echo(f"Queued job {job_id}. Review with `dsync clones queue-list` before applying.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("copy-to")
def clones_copy_to(
    name: str,
    member: int,
    source: Path,
    path: str,
    apply: Annotated[bool, typer.Option(help="Copy the file and queue propagation.")] = False,
) -> None:
    """Preview or copy SOURCE into MEMBER and queue the other members."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            selected, root, source_path, info = clone_copy.inspect_copy(registry, name, member, source, path)
            members = registry.members(name)
            member_snapshot = tuple((m["drive_id"], m["relative_path"], m["root"]) for m in members)
            typer.echo(f"Source: {source_path} ({info.st_size:,} bytes)")
            typer.echo(f"Destination: {selected['drive_name']} [{selected['drive_id'][:8]}]: {root} / {path}")
            typer.echo("Other members to queue:")
            for target in members:
                if (target["drive_id"], target["relative_path"]) != (
                    selected["drive_id"], selected["relative_path"]
                ):
                    typer.echo(f"  {target['drive_name']} [{target['drive_id'][:8]}]: "
                               f"{target['root'] or '(not mapped)'} / {target['relative_path']}")
            typer.echo("Conflicting destination files are not overwritten; propagation requires confirmation.")
            if not apply:
                typer.echo("Preview only. Add --apply to copy and queue propagation.")
                return
            typer.echo("Hashing source file...")
            last_report = time.monotonic()

            def report() -> None:
                nonlocal last_report
                now = time.monotonic()
                if now - last_report >= 5:
                    typer.echo("Still hashing the source file...")
                    last_report = now

            copy_id = clone_copy.start_copy(
                registry, name, member, source_path, path, progress=report,
                expected_member=(selected["drive_id"], selected["relative_path"]),
                expected_stat=info, expected_members=member_snapshot,
            )
            typer.echo(f"Journaled copy {copy_id}; use `dsync clones copy-resume {copy_id}` if interrupted.")
            clone_copy.finish_copy(registry, copy_id, progress=typer.echo, expected_members=member_snapshot)
            typer.echo("Propagation is pending; review with `dsync clones queue-list`.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("copy-list")
def clones_copy_list() -> None:
    """List journaled copies and their queueing status."""
    registry = _registry()
    try:
        for copy in clone_copy.copies(registry):
            typer.echo(f"{copy['id']}  {copy['name']}: {copy['source_path']} -> "
                       f"{copy['drive_name']}:{copy['member_path']}/{copy['path']} ({copy['status']})")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("copy-resume")
def clones_copy_resume(copy_id: str) -> None:
    """Confirm and resume an interrupted copy into a clone member."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            copy = clone_copy.describe_copy(registry, copy_id)
            members = registry.members(copy["name"])
            member_snapshot = tuple((m["drive_id"], m["relative_path"], m["root"]) for m in members)
            destination = clone_queue._member(registry, copy["set_id"], copy["drive_id"], copy["member_path"])
            typer.echo(f"Source: {copy['source_path']} ({copy['size']:,} bytes)")
            typer.echo(f"Destination: {copy['drive_name']} [{copy['drive_id'][:8]}]: "
                       f"{destination['root'] or '(not mapped)'} / {copy['member_path']} / {copy['path']}")
            typer.echo("Other members to queue:")
            for target in members:
                if (target["drive_id"], target["relative_path"]) != (copy["drive_id"], copy["member_path"]):
                    typer.echo(f"  {target['drive_name']} [{target['drive_id'][:8]}]: "
                               f"{target['root'] or '(not mapped)'} / {target['relative_path']}")
            if copy["status"] == "queued":
                clone_copy.finish_copy(registry, copy_id)
                typer.echo(f"Copy already completed; propagation job {copy['id']} is queued.")
                return
            if len(members) < 2:
                raise CloneError("A clone set needs at least two members before resuming the copy.")
            if not typer.confirm("Resume the copy and queue propagation?", default=False):
                typer.echo("No files copied.")
                return
            clone_copy.finish_copy(registry, copy_id, progress=typer.echo, expected_members=member_snapshot)
            typer.echo("Propagation is pending; review with `dsync clones queue-list`.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("queue-list")
def clones_queue_list() -> None:
    """Show queued file and directory propagation jobs."""
    registry = _registry()
    try:
        for job in clone_queue.jobs(registry):
            description = (f"{job['size']:,} bytes" if job["kind"] == "file" else "directory")
            typer.echo(f"{job['id']}  {job['name']}: {job['kind']} {job['path']} ({description}; "
                       f"{job['pending']}/{job['targets']} pending"
                       f"{'; cancelled' if job['cancelled'] else ''})")
            typer.echo(f"  Source: {job['source_name']}:{job['source_member']}"
                       + (f"; SHA-256 {job['digest']}" if job["kind"] == "file" else ""))
            for target in clone_queue.targets(registry, job["id"]):
                typer.echo(f"  {target['drive_name']} [{target['drive_id'][:8]}]:"
                           f"{target['member_path']} - {target['status']}")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("queue-apply")
def clones_queue_apply(job_id: str) -> None:
    """Confirm and apply a queued file or directory to available clone members."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            job = clone_queue.describe_job(registry, job_id)
            if job["cancelled"]:
                typer.echo("This propagation job was cancelled; no changes applied.")
                return
            pending = [row for row in clone_queue.targets(registry, job_id) if row["status"] == "pending"]
            if not pending:
                typer.echo("No pending targets.")
                return
            typer.echo(f"{job['kind'].capitalize()}: {job['name']} / {job['path']}"
                       + (f" ({job['size']:,} bytes)" if job["kind"] == "file" else ""))
            typer.echo(f"Source: {job['source_name']}:{job['source_member']}"
                       + (f"; SHA-256 {job['digest']}" if job["kind"] == "file" else ""))
            typer.echo("Pending targets:")
            for target in pending:
                typer.echo(f"  {target['drive_name']} [{target['drive_id'][:8]}]:{target['member_path']}")
            if not typer.confirm("Apply the queued operation to available targets?", default=False):
                typer.echo("No changes applied.")
                return
            remaining = clone_queue.apply_job(registry, job_id, progress=typer.echo)
            if remaining:
                typer.secho(f"{remaining} target(s) remain pending; reconnect or remap and retry.",
                            fg="yellow", err=True)
                raise typer.Exit(2)
            typer.echo("All queued targets verified.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("queue-export")
def clones_queue_export(path: Path) -> None:
    """Export queued job definitions to a new portable JSON file."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            clone_queue.export_jobs(registry, path)
        typer.echo(f"Exported jobs and cancellations to {path}; completion status is not exported.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("queue-cancel")
def clones_queue_cancel(job_id: str) -> None:
    """Confirm cancellation of the remaining targets of a propagation job."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            job = clone_queue.describe_job(registry, job_id)
            targets = clone_queue.targets(registry, job["id"])
            if job["cancelled"] or not any(target["status"] == "pending" for target in targets):
                raise CloneError("This job is cancelled or has no pending targets.")
            typer.echo(f"Job {job['id']}: {job['name']} / {job['path']}")
            for target in targets:
                typer.echo(f"  {target['drive_name']} [{target['drive_id'][:8]}]: "
                           f"{target['member_path']} - {target['status']}")
            typer.echo("Completed copies and partial files remain. Other computers are unchanged until "
                       "they import a new cancellation snapshot.")
            if not typer.confirm("Cancel the remaining targets?", default=False):
                typer.echo("Job not cancelled.")
                return
            clone_queue.cancel_job(registry, job["id"])
            typer.echo("Remaining targets cancelled. No files were removed.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("queue-import")
def clones_queue_import(
    path: Path,
    accept_cancellations: Annotated[
        bool, typer.Option(help="Accept reviewed cancellation records in this snapshot.")
    ] = False,
) -> None:
    """Import job definitions as pending after importing their clone sets."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            clone_queue.import_jobs(registry, path, accept_cancellations=accept_cancellations)
        typer.echo("Imported snapshot; review jobs and any accepted cancellations before copying.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


def _rename_heartbeat() -> Callable[[], None]:
    last_report = time.monotonic()

    def report() -> None:
        nonlocal last_report
        now = time.monotonic()
        if now - last_report >= 5:
            typer.echo("Still verifying the file...")
            last_report = now

    return report


@clones_app.command("rename-file")
def clones_rename_file(
    name: str,
    member: int,
    path: str,
    new_name: str,
    apply: Annotated[bool, typer.Option(help="Rename the selected copy and queue the other members.")] = False,
) -> None:
    """Preview or rename one clone file and queue the other members."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            selected, root, info = clone_rename.inspect_file_rename(registry, name, member, path, new_name)
            members = registry.members(name)
            member_snapshot = tuple((m["drive_id"], m["relative_path"], m["root"]) for m in members)
            typer.echo(f"Clone set: {name}")
            typer.echo(f"Source: {selected['drive_name']} [{selected['drive_id'][:8]}]: {root} / {path}")
            typer.echo(f"New name: {new_name} ({info.st_size:,} bytes)")
            typer.echo("Other members to queue:")
            for target in members:
                if (target["drive_id"], target["relative_path"]) != (
                    selected["drive_id"], selected["relative_path"]
                ):
                    typer.echo(f"  {target['drive_name']} [{target['drive_id'][:8]}]: "
                               f"{target['root'] or '(not mapped)'} / {target['relative_path']}")
            typer.echo("The selected copy will be renamed without overwriting; other members require confirmation.")
            if not apply:
                typer.echo("Preview only. Add --apply to rename the selected copy.")
                return
            typer.echo("Verifying the source file...")
            rename_id = clone_rename.start_file_rename(
                registry, name, member, path, new_name, progress=_rename_heartbeat(),
                expected_member=(selected["drive_id"], selected["relative_path"]), expected_stat=info,
                expected_members=member_snapshot,
            )
            typer.echo(f"Journaled rename {rename_id}; use `dsync clones rename-resume {rename_id}` if interrupted.")
            clone_rename.finish_file_rename(registry, rename_id, progress=_rename_heartbeat())
            typer.echo("Other members are pending; review with `dsync clones rename-list`.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("move-file")
def clones_move_file(
    name: str,
    member: int,
    path: str,
    destination: str,
    apply: Annotated[bool, typer.Option(help="Move the selected copy and queue the other members.")] = False,
) -> None:
    """Preview or move one clone file to another path within the same member."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            selected, root, info, destination_info = clone_rename.inspect_file_move(
                registry, name, member, path, destination
            )
            members = registry.members(name)
            member_snapshot = tuple((m["drive_id"], m["relative_path"], m["root"]) for m in members)
            typer.echo(f"Clone set: {name}")
            typer.echo(f"Source: {selected['drive_name']} [{selected['drive_id'][:8]}]: {root} / {path}")
            typer.echo(f"Destination: {root} / {destination} ({info.st_size:,} bytes)")
            typer.echo("Other members to queue:")
            for target in members:
                if (target["drive_id"], target["relative_path"]) != (
                    selected["drive_id"], selected["relative_path"]
                ):
                    typer.echo(f"  {target['drive_name']} [{target['drive_id'][:8]}]: "
                               f"{target['root'] or '(not mapped)'} / {target['relative_path']}")
            typer.echo("The selected copy will be moved without overwriting; other members require confirmation.")
            if not apply:
                typer.echo("Preview only. Add --apply to move the selected copy.")
                return
            typer.echo("Verifying the source file...")
            rename_id = clone_rename.start_file_move(
                registry, name, member, path, destination, progress=_rename_heartbeat(),
                expected_member=(selected["drive_id"], selected["relative_path"]), expected_stat=info,
                expected_members=member_snapshot, expected_destination=destination_info,
            )
            typer.echo(f"Journaled move {rename_id}; use `dsync clones rename-resume {rename_id}` if interrupted.")
            clone_rename.finish_file_rename(
                registry, rename_id, progress=_rename_heartbeat(),
                expected_destination=(destination_info.st_dev, destination_info.st_ino),
            )
            typer.echo("Other members are pending; review with `dsync clones rename-list`.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


def _show_rename(registry: CloneRegistry, rename_id: str) -> sqlite3.Row:
    rename = clone_rename.describe_rename(registry, rename_id)
    typer.echo(f"Rename {rename['id']}  {rename['name']}: {rename['old_path']} -> {rename['new_path']}")
    typer.echo(f"  Source: {rename['source_name'] or '(missing member)'} [{rename['source_drive'][:8]}]: "
               f"{rename['source_root'] or '(not mapped)'} / {rename['source_member']}")
    typer.echo(f"  {rename['size']:,} bytes; SHA-256 {rename['digest']}; {rename['status']}")
    for target in clone_rename.targets(registry, rename["id"]):
        typer.echo(f"  Target: {target['drive_name'] or '(missing member)'} [{target['drive_id'][:8]}]: "
                   f"{target['root'] or '(not mapped)'} / {target['member_path']} - {target['status']}")
    return rename


@clones_app.command("rename-list")
def clones_rename_list() -> None:
    """List clone-file rename and move journals and their target status."""
    registry = _registry()
    try:
        for rename in clone_rename.renames(registry):
            _show_rename(registry, rename["id"])
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("rename-resume")
def clones_rename_resume(rename_id: str) -> None:
    """Confirm and resume an interrupted source rename or move."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            rename = _show_rename(registry, rename_id)
            clone_rename.validate_rename_members(registry, rename["id"])
            if rename["status"] == "queued":
                typer.echo("Source rename already completed; other members may still be pending.")
                return
            if not typer.confirm("Resume the source rename or move and queue the other members?", default=False):
                typer.echo("No files renamed or moved.")
                return
            clone_rename.finish_file_rename(registry, rename["id"], progress=_rename_heartbeat())
            typer.echo("Source rename completed; other members remain pending.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("rename-apply")
def clones_rename_apply(rename_id: str) -> None:
    """Confirm and apply a queued rename or move to available clone members."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            rename = _show_rename(registry, rename_id)
            clone_rename.validate_rename_members(registry, rename["id"])
            if rename["status"] != "queued":
                raise CloneError("Finish the source rename with rename-resume before applying it to other members.")
            if not any(row["status"] == "pending" for row in clone_rename.targets(registry, rename["id"])):
                typer.echo("No pending targets.")
                return
            if not typer.confirm("Rename or move matching files on available targets?", default=False):
                typer.echo("No files renamed or moved.")
                return
            remaining = clone_rename.apply_file_rename(registry, rename["id"], progress=typer.echo)
            if remaining:
                typer.secho(f"{remaining} target(s) remain pending; reconnect or remap and retry.",
                            fg="yellow", err=True)
                raise typer.Exit(2)
            typer.echo("All queued targets verified.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


def _show_deletion(registry: CloneRegistry, deletion_id: str) -> sqlite3.Row:
    deletion = clone_delete.describe_deletion(registry, deletion_id)
    ordinary = deletion["path"] == deletion["original_path"]
    kind = "ordinary file" if ordinary else "quarantined file"
    original_label = "Source" if ordinary else "Original"
    typer.echo(f"Deletion ({kind}) {deletion['id']}  {deletion['name']}: {deletion['path']}")
    typer.echo(f"  {original_label}: {deletion['original_path']}; staged: {deletion['staging_path']}")
    typer.echo(f"  {deletion['size']:,} bytes; SHA-256 {deletion['digest']}"
               f"{' (cancelled)' if deletion['cancelled'] else ''}")
    for target in clone_delete.targets(registry, deletion["id"]):
        typer.echo(f"  Target {target['id']}: {target['drive_name'] or '(missing member)'} "
                   f"[{target['drive_id'][:8]}]: {target['root'] or '(not mapped)'} / "
                   f"{target['member_path']} - {target['status']}")
    return deletion


@clones_app.command("delete-queue")
def clones_delete_queue(
    name: str,
    member: int,
    path: str,
    queue: Annotated[bool, typer.Option(help="Record the deletion for later review; do not delete files.")] = False,
) -> None:
    """Preview or queue permanent deletion of matching quarantined clone files."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            selected, root, info = clone_delete.inspect_deletion(registry, name, member, path)
            members = registry.members(name)
            snapshot = tuple((m["drive_id"], m["relative_path"], m["root"]) for m in members)
            typer.echo(f"Clone set: {name}")
            typer.echo(f"Selected: {selected['drive_name']} [{selected['drive_id'][:8]}]: {root} / {path}")
            typer.echo(f"Size: {info.st_size:,} bytes. All members will be queued:")
            for target in members:
                typer.echo(f"  {target['drive_name']} [{target['drive_id'][:8]}]: "
                           f"{target['root'] or '(not mapped)'} / {target['relative_path']}")
            typer.echo("Queueing does not modify files. Applying permanently deletes matching quarantined "
                       "copies and requires separate confirmation.")
            if not queue:
                typer.echo("Preview only. Add --queue to record the job.")
                return
            deletion_id = clone_delete.queue_deletion(
                registry, name, member, path, progress=_rename_heartbeat(),
                expected_member=(selected["drive_id"], selected["relative_path"]), expected_stat=info,
                expected_members=snapshot,
            )
            typer.echo(f"Queued deletion {deletion_id}; review it with `dsync clones delete-list`.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("delete-list")
def clones_delete_list() -> None:
    """List clone deletion jobs and target states."""
    registry = _registry()
    try:
        for deletion in clone_delete.deletions(registry):
            _show_deletion(registry, deletion["id"])
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("delete-apply")
def clones_delete_apply(deletion_id: str) -> None:
    """Confirm and permanently delete available matching file copies."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            deletion = _show_deletion(registry, deletion_id)
            if deletion["cancelled"]:
                raise CloneError("This deletion was cancelled.")
            if not any(row["status"] != "completed" for row in clone_delete.targets(registry, deletion["id"])):
                typer.echo("No pending targets.")
                return
            typer.echo(f"IRREVERSIBLE: matching {('ordinary ' if deletion['path'] == deletion['original_path'] else '')}"
                       "files on ALL available targets, including the selected member, will be permanently "
                       "deleted without a recycle bin.")
            if typer.prompt("Type DELETE to continue", default="", show_default=False) != "DELETE":
                typer.echo("No files deleted.")
                return
            remaining = clone_delete.apply_deletion(registry, deletion["id"], progress=typer.echo)
            if remaining:
                typer.secho(f"{remaining} target(s) remain pending; inspect, reconnect or remap and retry.",
                            fg="yellow", err=True)
                raise typer.Exit(2)
            typer.echo("All targets resolved.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("delete-cancel")
def clones_delete_cancel(deletion_id: str) -> None:
    """Cancel remaining targets without restoring or deleting files."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            deletion = _show_deletion(registry, deletion_id)
            typer.echo("Previously deleted files will not be restored. All remaining targets must be "
                       "online and free of staged files.")
            if not typer.confirm("Cancel remaining targets?", default=False):
                typer.echo("Deletion job unchanged.")
                return
            clone_delete.cancel_deletion(registry, deletion["id"])
            typer.echo("Remaining targets cancelled; no files were changed.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("delete-reconcile")
def clones_delete_reconcile(deletion_id: str, target_id: str) -> None:
    """Record an inspected missing target as resolved, without deleting anything."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            deletion = _show_deletion(registry, deletion_id)
            typer.echo("A missing file may have been deleted or moved elsewhere. Inspect the "
                       "target and all three names above; this records your resolution, not proof of deletion.")
            if typer.prompt("Type RECONCILE to record this target as resolved", default="",
                            show_default=False) != "RECONCILE":
                typer.echo("Deletion job unchanged.")
                return
            clone_delete.reconcile_missing(registry, deletion["id"], target_id)
            typer.echo("Target recorded as resolved; no files were changed.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("delete-export")
def clones_delete_export(deletion_id: str, path: Path) -> None:
    """Export one deletion definition to a new portable JSON file."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            _show_deletion(registry, deletion_id)
            clone_delete.export_deletion(registry, deletion_id, path)
        typer.echo(f"Exported deletion to {path}; target completion states are not exported.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("delete-import")
def clones_delete_import(
    path: Path,
    accept_cancellation: Annotated[
        bool, typer.Option(help="Accept the reviewed cancellation after checking local staging files.")
    ] = False,
) -> None:
    """Import one deletion as pending after importing its clone set."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            deletion_id = clone_delete.import_deletion(registry, path, accept_cancellation=accept_cancellation)
            _show_deletion(registry, deletion_id)
        typer.echo("Imported deletion; no files were deleted. Review and separately confirm any application.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


def _show_directory_deletion(registry: CloneRegistry, deletion_id: str) -> sqlite3.Row:
    deletion = clone_directory_delete.describe_directory_deletion(registry, deletion_id)
    size = sum(json.loads(line)[2] for line in deletion["manifest"].splitlines()
               if line and json.loads(line)[0] == "file")
    typer.echo(f"Directory deletion {deletion['id']}  {deletion['name']}: {deletion['path']}")
    typer.echo(f"  Original: {deletion['original_path']}; staged: {deletion['staging_path']}")
    typer.echo(f"  {size:,} file bytes; tree SHA-256 {deletion['digest']}"
               f"{' (cancelled)' if deletion['cancelled'] else ''}")
    for target in clone_directory_delete.directory_deletion_targets(registry, deletion["id"]):
        typer.echo(f"  Target {target['id']}: {target['drive_name'] or '(missing member)'} "
                   f"[{target['drive_id'][:8]}]: {target['root'] or '(not mapped)'} / "
                   f"{target['member_path']} - {target['status']}")
    return deletion


@clones_app.command("directory-delete-queue")
def clones_directory_delete_queue(
    name: str,
    member: int,
    path: str,
    queue: Annotated[bool, typer.Option(help="Record the deletion for later review; do not modify files.")] = False,
) -> None:
    """Preview or queue permanent deletion of matching quarantined clone directories."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            selected, root, info, manifest, digest = clone_directory_delete.inspect_directory_deletion(
                registry, name, member, path, _rename_heartbeat()
            )
            members = registry.members(name)
            snapshot = tuple((item["drive_id"], item["relative_path"], item["root"]) for item in members)
            size = sum(json.loads(line)[2] for line in manifest.splitlines()
                       if line and json.loads(line)[0] == "file")
            typer.echo(f"Clone set: {name}")
            typer.echo(f"Selected: {selected['drive_name']} [{selected['drive_id'][:8]}]: {root} / {path}")
            typer.echo(f"Tree: {size:,} file bytes; SHA-256 {digest}. All members will be queued:")
            for target in members:
                typer.echo(f"  {target['drive_name']} [{target['drive_id'][:8]}]: "
                           f"{target['root'] or '(not mapped)'} / {target['relative_path']}")
            typer.echo("Queueing changes no files. Applying permanently deletes only exact matching trees "
                       "and requires separate confirmation.")
            if not queue:
                typer.echo("Preview only. Add --queue to record the job.")
                return
            deletion_id = clone_directory_delete.queue_directory_deletion(
                registry, name, member, path, progress=_rename_heartbeat(),
                expected_member=(selected["drive_id"], selected["relative_path"]),
                expected_stat=info, expected_manifest=manifest, expected_digest=digest,
                expected_members=snapshot,
            )
            typer.echo(f"Queued directory deletion {deletion_id}; review it with "
                       "`dsync clones directory-delete-list`.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("directory-delete-list")
def clones_directory_delete_list() -> None:
    """List clone-directory deletion jobs and target states."""
    registry = _registry()
    try:
        for deletion in clone_directory_delete.directory_deletions(registry):
            _show_directory_deletion(registry, deletion["id"])
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("directory-delete-apply")
def clones_directory_delete_apply(deletion_id: str) -> None:
    """Confirm and permanently delete available matching quarantined directory trees."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            deletion = _show_directory_deletion(registry, deletion_id)
            if deletion["cancelled"]:
                raise CloneError("This directory deletion was cancelled.")
            if not any(target["status"] != "completed"
                       for target in clone_directory_delete.directory_deletion_targets(registry, deletion["id"])):
                typer.echo("No pending targets.")
                return
            typer.echo("IRREVERSIBLE: matching quarantined directory trees on ALL available targets, including "
                       "the selected member, will be permanently deleted without a recycle bin.")
            if typer.prompt("Type DELETE to continue", default="", show_default=False) != "DELETE":
                typer.echo("No directory trees deleted.")
                return
            remaining = clone_directory_delete.apply_directory_deletion(
                registry, deletion["id"], progress=typer.echo, checkpoint=_rename_heartbeat()
            )
            if remaining:
                typer.secho(f"{remaining} target(s) remain pending; inspect, reconnect or remap and retry.",
                            fg="yellow", err=True)
                raise typer.Exit(2)
            typer.echo("All targets resolved.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("directory-delete-cancel")
def clones_directory_delete_cancel(deletion_id: str) -> None:
    """Cancel remaining unstaged directory-deletion targets."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            deletion = _show_directory_deletion(registry, deletion_id)
            typer.echo("Previously deleted directory trees will not be restored.")
            if not typer.confirm("Cancel remaining targets?", default=False):
                typer.echo("Directory deletion job unchanged.")
                return
            clone_directory_delete.cancel_directory_deletion(registry, deletion["id"])
            typer.echo("Remaining targets cancelled; no additional files were changed.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("directory-delete-reconcile")
def clones_directory_delete_reconcile(deletion_id: str, target_id: str) -> None:
    """Record an inspected missing directory-deletion target as resolved."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            deletion = _show_directory_deletion(registry, deletion_id)
            typer.echo("Inspect the target and its original, quarantined, and staged names. "
                       "This records your resolution, not proof of deletion.")
            if typer.prompt("Type RECONCILE to record this target as resolved", default="",
                            show_default=False) != "RECONCILE":
                typer.echo("Directory deletion job unchanged.")
                return
            clone_directory_delete.reconcile_missing_directory_deletion(
                registry, deletion["id"], target_id
            )
            typer.echo("Target recorded as resolved; no files were changed.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("directory-delete-export")
def clones_directory_delete_export(deletion_id: str, path: Path) -> None:
    """Export one clone-directory deletion definition to a new portable JSON file."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            _show_directory_deletion(registry, deletion_id)
            clone_directory_delete.export_directory_deletion(registry, deletion_id, path)
        typer.echo(f"Exported directory deletion to {path}; target completion states are not exported.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("directory-delete-import")
def clones_directory_delete_import(
    path: Path,
    accept_cancellation: Annotated[
        bool, typer.Option(help="Accept the reviewed cancellation after checking local staging directories.")
    ] = False,
) -> None:
    """Import one directory deletion after importing the matching clone set."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            deletion_id = clone_directory_delete.import_directory_deletion(
                registry, path, accept_cancellation=accept_cancellation
            )
            _show_directory_deletion(registry, deletion_id)
        typer.echo("Imported directory deletion; no files were deleted. Review and separately confirm application.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("rename-export")
def clones_rename_export(path: Path) -> None:
    """Export rename definitions to a new portable JSON file."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            clone_rename.export_renames(registry, path)
        typer.echo(f"Exported rename definitions to {path}; target completion status is not exported.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("rename-import")
def clones_rename_import(path: Path) -> None:
    """Import rename definitions as pending after importing their clone sets."""
    registry = _registry()
    try:
        with clone_queue.job_lock(registry):
            clone_rename.import_renames(registry, path)
        typer.echo("Imported rename definitions; review and confirm before renaming.")
    except (CloneError, sqlite3.Error, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("export")
def clones_export(path: Path) -> None:
    """Write clone-set definitions to a new portable JSON file."""
    registry = _registry()
    try:
        registry.export_file(path)
        typer.echo(f"Exported clone-set definitions to {path}.")
    except (CloneError, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


@clones_app.command("import")
def clones_import(path: Path) -> None:
    """Import clone-set definitions without replacing conflicting local sets."""
    registry = _registry()
    try:
        registry.import_file(path)
        typer.echo(f"Imported clone-set definitions from {path}. Map the drives on this computer.")
    except (CloneError, OSError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    finally:
        registry.close()


def _root(path: Path) -> Path:
    return path.expanduser().resolve()


def _scan_with_progress(root: Path, label: str, *, full: bool = False) -> None:
    started = time.monotonic()
    last_report = started
    typer.echo(f"{label}: scanning (total file count unknown until complete).")

    def report(stats: inventory.ScanStats) -> None:
        nonlocal last_report
        now = time.monotonic()
        if now - last_report >= 5:
            typer.echo(
                f"{label}: {stats.scanned:,} files checked "
                f"({stats.hashed:,} hashed, {stats.reused:,} reused; {now - started:.0f}s elapsed)."
            )
            last_report = now

    stats = inventory.scan(root, full=full, progress=report)
    typer.echo(
        f"{label}: completed {stats.scanned:,} files "
        f"({stats.hashed:,} hashed, {stats.reused:,} reused; "
        f"{time.monotonic() - started:.0f}s elapsed)."
    )


@app.command("init")
def init(
    root: Annotated[Path, typer.Argument(help="Mounted drive root")],
    name: Annotated[str, typer.Option("--name", prompt=True, help="Stable, human-readable drive name")],
) -> None:
    """Register a drive and create its local .dsync inventory."""
    data = inventory.initialize(_root(root), name.strip())
    typer.echo(f"Registered {data['name']} ({data['id'][:12]}) at {root}")


@app.command("scan")
def scan(
    root: Annotated[Path, typer.Argument(help="Registered drive root")],
    full: Annotated[bool, typer.Option(help="Rehash every file; detects same-size/mtime corruption.")] = False,
) -> None:
    """Update the drive's persistent inventory."""
    root = _root(root)
    stats = inventory.scan(root, full=full)
    typer.echo(
        f"Scanned {stats.scanned} file(s): {stats.hashed} hashed, {stats.reused} reused; "
        f"{stats.added} added, {stats.changed} changed, {stats.removed} removed."
    )


@app.command("status")
def status(root: Annotated[Path, typer.Argument(help="Registered drive root")]) -> None:
    """Show drive identity and latest inventory summary."""
    try:
        info = inventory.summary(_root(root))
    except inventory.InventoryError as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"{info['name']} ({info['id']})")
    typer.echo(f"Files: {info['files']:,}  Bytes: {info['bytes']:,}")
    if info["last_scan"]:
        last = info["last_scan"]
        typer.echo(f"Last scan: {last['finished_at']} ({'full' if last['full'] else 'incremental'})")
    else:
        typer.echo("Not scanned yet.")


@app.command("compare")
def compare_cmd(
    source: Annotated[Path, typer.Argument(help="Reference drive root")],
    target: Annotated[Path, typer.Argument(help="Drive to compare")],
    paths: Annotated[bool, typer.Option(help="Print every differing path.")] = False,
) -> None:
    """Compare the saved inventories of two registered drives."""
    source, target = _root(source), _root(target)
    try:
        diff = compare(source, target)
    except (inventory.InventoryError, ValueError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"Missing from target: {len(diff.only_source)}")
    typer.echo(f"Extra on target:      {len(diff.only_target)}")
    typer.echo(f"Different:            {len(diff.different)}")
    if paths:
        for label, rows in (("MISSING", diff.only_source), ("EXTRA", diff.only_target),
                            ("DIFFERENT", diff.different)):
            for path in rows:
                typer.echo(f"{label}\t{path}")
    if not diff.equal:
        raise typer.Exit(2)
    typer.echo("Inventories match.")


@app.command("sync")
def sync(
    source: Annotated[Path, typer.Argument(help="Reference drive root; never modified")],
    target: Annotated[Path, typer.Argument(help="Destination drive root")],
    apply: Annotated[bool, typer.Option(help="Apply the rsync copy; otherwise dry-run only.")] = False,
    checksum: Annotated[bool, typer.Option("-c", "--checksum", help="Compare file contents while transferring.")] = False,
    delete: Annotated[bool, typer.Option(help="Also delete target-only files.")] = False,
    yes_delete: Annotated[bool, typer.Option("--yes-delete", help="Confirm deletion non-interactively.")] = False,
    progress: Annotated[bool, typer.Option(help="Show live scan and rsync progress.")] = False,
) -> None:
    """Copy source to target with rsync. Dry-run by default; --delete is explicit."""
    source, target = _root(source), _root(target)
    try:
        source_info, target_info = inventory.marker(source), inventory.marker(target)
        if delete and not yes_delete:
            confirm = typer.prompt(
                f"Type the target drive name {target_info['name']!r} to permit deletions"
            )
            if confirm != target_info["name"]:
                typer.secho("Deletion cancelled; the drive name did not match.", fg="red", err=True)
                raise typer.Exit(1)
        typer.echo(f"Updating inventories: {source_info['name']} -> {target_info['name']}")
        if progress:
            _scan_with_progress(source, "Source inventory")
            _scan_with_progress(target, "Target inventory")
            typer.echo("Rsync: checking and transferring files." if apply else "Rsync: checking files (dry run).")
        else:
            inventory.scan(source)
            inventory.scan(target)
        result = run(source, target, apply=apply, checksum=checksum, delete=delete,
                     progress=(lambda line: typer.echo(line, nl=False)) if progress else None)
        if not progress:
            typer.echo(result.output, nl=bool(result.output and not result.output.endswith("\n")))
        if not apply:
            typer.echo("Dry run complete. Add --apply to copy files.")
            return
        if progress:
            _scan_with_progress(target, "Target verification", full=True)
        else:
            inventory.scan(target, full=True)
        differences = compare(source, target)
        assert_synced(differences, delete=delete)
        typer.echo("Post-sync full checksum verification passed.")
    except (inventory.InventoryError, SyncError, ValueError) as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc


@app.command("verify")
def verify(
    root: Annotated[Path, typer.Argument(help="Registered drive root")],
    full: Annotated[bool, typer.Option(help="Rehash every file rather than trusting unchanged stat values.")] = False,
    json_output: Annotated[Path | None, typer.Option("--json", help="Write a small verification report here.")] = None,
) -> None:
    """Verify drive files against or update the persistent inventory."""
    root = _root(root)
    try:
        info = inventory.marker(root)
        before = inventory.files(root)
        stats = inventory.scan(root, full=full)
        report = {
            "drive": info,
            "full": full,
            "previous_files": len(before),
            "scan": stats.__dict__,
            "healthy": stats.changed == 0 and stats.removed == 0,
        }
    except inventory.InventoryError as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1) from exc
    if json_output:
        json_output.parent.mkdir(parents=True, exist_ok=True)
        json_output.write_text(json.dumps(report, indent=2) + "\n")
    typer.echo(
        f"{'Full' if full else 'Incremental'} verification of {info['name']}: "
        f"{stats.changed} changed, {stats.removed} missing."
    )
    if not report["healthy"]:
        raise typer.Exit(2)
