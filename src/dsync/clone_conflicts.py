"""Checks for operations that would invalidate pending clone renames."""

import os
import sqlite3
from pathlib import Path, PurePosixPath

from .clones import CloneError, CloneRegistry
from .inventory import InventoryError, marker


def _intersects(left: PurePosixPath, right: PurePosixPath) -> bool:
    return left == right or left in right.parents or right in left.parents


def source_matches(members: list[sqlite3.Row], paths: tuple[PurePosixPath, ...], source: Path) -> bool:
    """Match a source by mapped path or drive marker, including remounted drives."""
    source = source.resolve()
    for member in members:
        if member["root"]:
            root = Path(member["root"]) / member["relative_path"]
            if any(source == (root / path).resolve() for path in paths):
                return True
    for root in source.parents:
        marker_path = root / ".dsync" / "drive.json"
        if not os.path.lexists(marker_path):
            continue
        try:
            drive_id = marker(root)["id"]
        except InventoryError as exc:
            raise CloneError(f"Cannot verify a nearby drive marker: {exc}") from exc
        relative = PurePosixPath(source.relative_to(root).as_posix())
        for member in members:
            if member["drive_id"] == drive_id and any(
                relative == PurePosixPath(member["relative_path"]) / path for path in paths
            ):
                return True
    return False


def check_pending_renames(registry: CloneRegistry, set_id: str, relative: str, source: Path | None = None) -> None:
    """Reject jobs that would affect a pending rename; recheck inside the write transaction."""
    if registry.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='clone_file_renames'"
    ).fetchone() is None:
        return
    renames = registry.conn.execute(
        """SELECT r.* FROM clone_file_renames r
           WHERE r.status='local_pending'
              OR EXISTS (SELECT 1 FROM clone_file_rename_targets t
                         WHERE t.rename_id=r.id AND t.status='pending')
              OR NOT EXISTS (SELECT 1 FROM clone_file_rename_targets t WHERE t.rename_id=r.id)"""
    ).fetchall()
    if not renames:
        return
    candidates = registry.conn.execute(
        """SELECT m.drive_id, m.relative_path, p.root FROM members m
           LEFT JOIN mounts p ON p.drive_id=m.drive_id WHERE m.set_id=?""", (set_id,)
    ).fetchall()
    for rename in renames:
        members = registry.conn.execute(
            """SELECT x.drive_id, x.member_path AS relative_path, p.root FROM
                 (SELECT source_drive AS drive_id, source_member AS member_path
                    FROM clone_file_renames WHERE id=?
                  UNION SELECT drive_id, member_path FROM clone_file_rename_targets WHERE rename_id=?) x
               LEFT JOIN mounts p ON p.drive_id=x.drive_id""", (rename["id"], rename["id"])
        ).fetchall()
        paths = (PurePosixPath(rename["old_path"]), PurePosixPath(rename["new_path"]))
        for candidate in candidates:
            candidate_path = PurePosixPath(candidate["relative_path"]) / relative
            for member in members:
                for path in paths:
                    affected = PurePosixPath(member["relative_path"]) / path
                    if candidate["drive_id"] == member["drive_id"] and _intersects(candidate_path, affected):
                        raise CloneError("A pending rename references this path; resolve it before queueing this job.")
                    if candidate["root"] and member["root"]:
                        left = (Path(candidate["root"]) / candidate_path).resolve()
                        right = (Path(member["root"]) / affected).resolve()
                        if _intersects(left, right):
                            raise CloneError(
                                "A pending rename references this path; resolve it before queueing this job."
                            )
        if source is not None and source_matches(members, paths, source):
            raise CloneError("A pending rename references the copy source; resolve it before queueing this job.")
