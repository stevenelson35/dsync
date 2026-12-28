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
            if any(source == (root / path).resolve() or (root / path).resolve() in source.parents for path in paths):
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
                relative == PurePosixPath(member["relative_path"]) / path
                or PurePosixPath(member["relative_path"]) / path in relative.parents for path in paths
            ):
                return True
    return False


def check_pending_local_moves(registry: CloneRegistry, path: Path, *, is_directory: bool = False,
                              exclude: str | None = None) -> None:
    """Protect unfinished local-move source, destination, and staging names."""
    if registry.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_file_moves'"
    ).fetchone() is None:
        return
    for row in registry.conn.execute(
        "SELECT * FROM local_file_moves WHERE status NOT IN ('completed', 'cancelled')"
    ):
        if row["id"] == exclude:
            continue
        source, destination = Path(row["source_dir"]), Path(row["destination_dir"])
        protected = (
            source / row["name"], source / f".dsync-move-{row['id']}.source",
            destination / row["name"], destination / f".dsync-move-{row['id']}.ready",
            destination / f".dsync-move-{row['id']}.partial",
        )
        for item in protected:
            for left, right in ((path, item), (path.resolve(), item.resolve())):
                if left == right or (is_directory and left in right.parents):
                    raise CloneError("A pending local move references this path; resolve it before continuing.")


def check_pending_directory_renames(registry: CloneRegistry, set_id: str, relative: str, source: Path | None = None,
                                    *, exclude: str | None = None) -> None:
    """Block work under either path of an unfinished clone-directory operation."""
    if registry.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='clone_directory_renames'"
    ).fetchone() is None:
        return
    renames = registry.conn.execute(
        """SELECT r.* FROM clone_directory_renames r WHERE r.status='local_pending' OR EXISTS
           (SELECT 1 FROM clone_directory_rename_targets t WHERE t.rename_id=r.id AND t.status='pending')"""
    ).fetchall()
    candidates = registry.conn.execute(
        """SELECT m.drive_id, m.relative_path, p.root FROM members m
           LEFT JOIN mounts p ON p.drive_id=m.drive_id WHERE m.set_id=?""", (set_id,)
    ).fetchall()
    for rename in renames:
        if rename["id"] == exclude:
            continue
        members = registry.conn.execute(
            """SELECT x.drive_id, x.member_path AS relative_path, p.root FROM
                 (SELECT source_drive AS drive_id, source_member AS member_path
                    FROM clone_directory_renames WHERE id=?
                  UNION SELECT drive_id, member_path FROM clone_directory_rename_targets WHERE rename_id=?) x
               LEFT JOIN mounts p ON p.drive_id=x.drive_id""", (rename["id"], rename["id"])
        ).fetchall()
        paths = (PurePosixPath(rename["old_path"]), PurePosixPath(rename["new_path"]))
        for candidate in candidates:
            candidate_path = PurePosixPath(candidate["relative_path"]) / relative
            for member in members:
                for path in paths:
                    affected = PurePosixPath(member["relative_path"]) / path
                    if candidate["drive_id"] == member["drive_id"] and _intersects(candidate_path, affected):
                        raise CloneError("A pending directory rename references this path; resolve it first.")
                    if candidate["root"] and member["root"]:
                        left = (Path(candidate["root"]) / candidate_path).resolve()
                        right = (Path(member["root"]) / affected).resolve()
                        if _intersects(left, right):
                            raise CloneError("A pending directory rename references this path; resolve it first.")
        if source is not None and source_matches(members, paths, source):
            raise CloneError("A pending directory rename references the copy source; resolve it first.")


def check_pending_deletions(registry: CloneRegistry, set_id: str, relative: str, source: Path | None = None,
                            *, exclude: str | None = None) -> None:
    """Block work that intersects any member of an unfinished deletion."""
    if registry.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='clone_deletions'"
    ).fetchone() is None:
        return
    deletions = registry.conn.execute(
        """SELECT d.* FROM clone_deletions d WHERE EXISTS
           (SELECT 1 FROM clone_deletion_targets t WHERE t.deletion_id=d.id AND t.status!='completed')
           AND NOT EXISTS
           (SELECT 1 FROM clone_deletion_cancellations c WHERE c.deletion_id=d.id)"""
    ).fetchall()
    if not deletions:
        return
    candidates = registry.conn.execute(
        """SELECT m.drive_id, m.relative_path, p.root FROM members m
           LEFT JOIN mounts p ON p.drive_id=m.drive_id WHERE m.set_id=?""", (set_id,)
    ).fetchall()
    for deletion in deletions:
        if deletion["id"] == exclude:
            continue
        members = registry.conn.execute(
            """SELECT t.drive_id, t.member_path AS relative_path, p.root FROM clone_deletion_targets t
               LEFT JOIN mounts p ON p.drive_id=t.drive_id WHERE t.deletion_id=?""", (deletion["id"],)
        ).fetchall()
        paths = tuple(PurePosixPath(deletion[key]) for key in ("path", "original_path", "staging_path"))
        for candidate in candidates:
            candidate_path = PurePosixPath(candidate["relative_path"]) / relative
            for member in members:
                for path in paths:
                    affected = PurePosixPath(member["relative_path"]) / path
                    if candidate["drive_id"] == member["drive_id"] and _intersects(candidate_path, affected):
                        raise CloneError("A pending deletion references this path; resolve it before continuing.")
                    if candidate["root"] and member["root"]:
                        left = (Path(candidate["root"]) / candidate_path).resolve()
                        right = (Path(member["root"]) / affected).resolve()
                        if _intersects(left, right):
                            raise CloneError("A pending deletion references this path; resolve it before continuing.")
        if source is not None and source_matches(members, paths, source):
            raise CloneError("A pending deletion references the copy source; resolve it before continuing.")


def check_pending_directory_deletions(registry: CloneRegistry, set_id: str, relative: str,
                                      source: Path | None = None, *, exclude: str | None = None) -> None:
    """Block work that intersects a pending clone-directory deletion."""
    if registry.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='clone_directory_deletions'"
    ).fetchone() is None:
        return
    deletions = registry.conn.execute(
        """SELECT d.* FROM clone_directory_deletions d WHERE EXISTS
           (SELECT 1 FROM clone_directory_deletion_targets t
            WHERE t.deletion_id=d.id AND t.status!='completed')
           AND NOT EXISTS
           (SELECT 1 FROM clone_directory_deletion_cancellations c WHERE c.deletion_id=d.id)"""
    ).fetchall()
    candidates = registry.conn.execute(
        """SELECT m.drive_id, m.relative_path, p.root FROM members m
           LEFT JOIN mounts p ON p.drive_id=m.drive_id WHERE m.set_id=?""", (set_id,)
    ).fetchall()
    for deletion in deletions:
        if deletion["id"] == exclude:
            continue
        members = registry.conn.execute(
            """SELECT t.drive_id, t.member_path AS relative_path, p.root
               FROM clone_directory_deletion_targets t LEFT JOIN mounts p ON p.drive_id=t.drive_id
               WHERE t.deletion_id=?""", (deletion["id"],)
        ).fetchall()
        paths = tuple(PurePosixPath(deletion[key])
                      for key in ("path", "original_path", "staging_path"))
        for candidate in candidates:
            candidate_path = PurePosixPath(candidate["relative_path"]) / relative
            for member in members:
                for path in paths:
                    affected = PurePosixPath(member["relative_path"]) / path
                    if candidate["drive_id"] == member["drive_id"] and _intersects(candidate_path, affected):
                        raise CloneError(
                            "A pending clone-directory deletion references this path; resolve it first."
                        )
                    if candidate["root"] and member["root"]:
                        left = (Path(candidate["root"]) / candidate_path).resolve()
                        right = (Path(member["root"]) / affected).resolve()
                        if _intersects(left, right):
                            raise CloneError(
                                "A pending clone-directory deletion references this path; resolve it first."
                            )
        if source is not None and source_matches(members, paths, source):
            raise CloneError("A pending clone-directory deletion references the copy source; resolve it first.")


def check_pending_renames(registry: CloneRegistry, set_id: str, relative: str, source: Path | None = None) -> None:
    """Reject jobs that would affect a pending rename; recheck inside the write transaction."""
    check_pending_deletions(registry, set_id, relative, source)
    check_pending_directory_deletions(registry, set_id, relative, source)
    check_pending_directory_renames(registry, set_id, relative, source)
    if source is not None:
        check_pending_local_moves(registry, source)
    for member in registry.conn.execute(
        """SELECT m.relative_path, p.root FROM members m
           LEFT JOIN mounts p ON p.drive_id=m.drive_id WHERE m.set_id=?""", (set_id,)
    ):
        if member["root"]:
            check_pending_local_moves(registry, Path(member["root"]) / member["relative_path"] / relative,
                                      is_directory=True)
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
