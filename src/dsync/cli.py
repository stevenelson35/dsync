"""Command line interface for dsync."""

import json
import time
from pathlib import Path
from typing import Annotated

import typer

from . import inventory
from .compare import compare
from .sync import SyncError, assert_synced, run

app = typer.Typer(no_args_is_help=True, help="Safe checksum-backed removable-drive synchronization.")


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
