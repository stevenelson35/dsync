"""Discover registered clone drives without scanning their file contents."""

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .clones import CloneError, CloneRegistry
from .inventory import InventoryError, marker


@dataclass(frozen=True)
class Mapping:
    drive_id: str
    name: str
    root: Path
    previous: str | None


@dataclass(frozen=True)
class MappingPlan:
    mappings: tuple[Mapping, ...]
    displaced: tuple[tuple[str, str], ...]


def _marker_at(root: Path) -> dict | None:
    path = root / ".dsync" / "drive.json"
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return marker(root)


def _plan(registry: CloneRegistry, candidates: dict[str, Path]) -> MappingPlan:
    known = {
        row["drive_id"]: row["name"] for row in registry.conn.execute(
            "SELECT drive_id, MIN(drive_name) AS name FROM members GROUP BY drive_id"
        )
    }
    mounts = {
        row["drive_id"]: row["root"] for row in registry.conn.execute("SELECT drive_id, root FROM mounts")
    }
    if set(candidates) - set(known):
        raise CloneError("Clone membership changed during discovery; scan again.")
    mappings = []
    for drive_id, root in sorted(candidates.items()):
        info = _marker_at(root)
        if info is None or info["id"] != drive_id:
            raise CloneError(f"Drive marker changed during discovery at {root}; scan again.")
        previous = mounts.get(drive_id)
        if previous is not None and Path(previous) != root:
            old_info = _marker_at(Path(previous))
            if old_info is not None and old_info["id"] == drive_id:
                raise CloneError(f"Both {previous} and {root} have the same drive marker; refusing to guess.")
        mappings.append(Mapping(drive_id, known[drive_id], root, previous))
    roots = {str(root): drive_id for drive_id, root in candidates.items()}
    displaced = tuple(sorted(
        (drive_id, root) for drive_id, root in mounts.items()
        if root in roots and roots[root] != drive_id and drive_id not in candidates
    ))
    return MappingPlan(tuple(mappings), displaced)


def discover(registry: CloneRegistry, search_root: Path, depth: int,
             progress: Callable[[int], None] | None = None) -> MappingPlan:
    """Find known drive markers at or below search_root, bounded by depth."""
    if depth < 0:
        raise CloneError("Search depth must not be negative.")
    search_root = search_root.expanduser().resolve(strict=True)
    if not search_root.is_dir():
        raise CloneError(f"Not a directory: {search_root}")
    known = {row["drive_id"] for row in registry.conn.execute("SELECT DISTINCT drive_id FROM members")}
    candidates: dict[str, Path] = {}
    pending = [(search_root, 0)]
    checked = 0
    try:
        while pending:
            root, level = pending.pop()
            checked += 1
            if progress:
                progress(checked)
            info = _marker_at(root)
            if info is not None and info["id"] in known:
                drive_id = info["id"]
                if drive_id in candidates and candidates[drive_id] != root:
                    raise CloneError(
                        f"Both {candidates[drive_id]} and {root} have the same drive marker; refusing to guess."
                    )
                candidates[drive_id] = root
            if level < depth:
                with os.scandir(root) as entries:
                    for entry in entries:
                        if entry.name != ".dsync" and entry.is_dir(follow_symlinks=False):
                            pending.append((root / entry.name, level + 1))
        return _plan(registry, candidates)
    except (InventoryError, OSError) as exc:
        raise CloneError(f"Drive discovery failed: {exc}") from exc


def apply(registry: CloneRegistry, plan: MappingPlan) -> None:
    """Apply a validated mapping plan atomically, including swapped mount paths."""
    candidates = {item.drive_id: item.root for item in plan.mappings}
    try:
        with registry.conn:
            registry.conn.execute("BEGIN IMMEDIATE")
            if _plan(registry, candidates) != plan:
                raise CloneError("Mappings changed during discovery; scan again.")
            for item in plan.mappings:
                registry.conn.execute("DELETE FROM mounts WHERE drive_id=? OR root=?",
                                      (item.drive_id, str(item.root)))
            registry.conn.executemany("INSERT INTO mounts VALUES (?, ?)",
                                      [(item.drive_id, str(item.root)) for item in plan.mappings])
    except (InventoryError, OSError) as exc:
        raise CloneError(f"Cannot apply discovered mappings: {exc}") from exc
