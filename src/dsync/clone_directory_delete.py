"""Journaled permanent deletion of quarantined clone directory trees."""

import hashlib
import json
import os
import re
import sqlite3
import stat
import uuid
from pathlib import Path, PurePosixPath
from typing import Callable

from . import clone_directory, clone_queue, clone_rename
from .clone_compare import _member_path
from .clone_quarantine import original_name
from .clones import CloneError, CloneRegistry, _check_registry_path
from .safe_fs import rename_noreplace


def _schema(registry: CloneRegistry) -> None:
    clone_directory._schema(registry)
    registry.conn.executescript("""
        CREATE TABLE IF NOT EXISTS clone_directory_deletions (
            id TEXT PRIMARY KEY, set_id TEXT NOT NULL REFERENCES clone_sets(id),
            path TEXT NOT NULL, original_path TEXT NOT NULL, staging_path TEXT NOT NULL,
            manifest TEXT NOT NULL, digest TEXT NOT NULL,
            UNIQUE(set_id, path, id)
        );
        CREATE TABLE IF NOT EXISTS clone_directory_deletion_targets (
            id TEXT PRIMARY KEY, deletion_id TEXT NOT NULL REFERENCES clone_directory_deletions(id),
            drive_id TEXT NOT NULL, member_path TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('pending', 'staged', 'completed')),
            UNIQUE(deletion_id, drive_id, member_path)
        );
        CREATE TABLE IF NOT EXISTS clone_directory_deletion_cancellations (
            deletion_id TEXT PRIMARY KEY REFERENCES clone_directory_deletions(id)
        );
    """)


def _deletion(registry: CloneRegistry, deletion_id: str) -> sqlite3.Row:
    if registry.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='clone_directory_deletions'"
    ).fetchone() is None:
        _schema(registry)
    if not re.fullmatch(r"[0-9a-f]{4,32}", deletion_id):
        raise CloneError("Directory deletion ID must uniquely identify a job (at least four hexadecimal characters).")
    rows = registry.conn.execute(
        "SELECT * FROM clone_directory_deletions WHERE id LIKE ?", (deletion_id + "%",)
    ).fetchall()
    if len(rows) != 1:
        raise CloneError("Directory deletion ID must uniquely identify a job (at least four hexadecimal characters).")
    return rows[0]


def _paths(deletion: sqlite3.Row) -> tuple[PurePosixPath, PurePosixPath, PurePosixPath]:
    return (
        clone_directory._relative(deletion["path"]),
        clone_directory._relative(deletion["original_path"]),
        clone_directory._relative(deletion["staging_path"]),
    )


def _validate_manifest(manifest: str, digest: str) -> None:
    if (not isinstance(manifest, str) or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise CloneError("Invalid directory manifest or digest in deletion export.")
    if not manifest.endswith("\n") or hashlib.sha256(manifest.encode()).hexdigest() != digest:
        raise CloneError("Invalid directory manifest or digest in deletion export.")
    lines = [line for line in manifest.splitlines() if line]
    if lines != sorted(lines):
        raise CloneError("Directory manifest records are not in canonical order.")
    kinds: dict[str, str] = {}
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError as exc:
            raise CloneError("Invalid directory manifest record in deletion export.") from exc
        if not isinstance(record, list) or not record or record[0] not in ("file", "dir"):
            raise CloneError("Invalid directory manifest record in deletion export.")
        if record[0] == "file":
            if (len(record) != 4 or not isinstance(record[1], str) or type(record[2]) is not int
                    or record[2] < 0 or not isinstance(record[3], str)
                    or not re.fullmatch(r"[0-9a-f]{64}", record[3])):
                raise CloneError("Invalid file record in directory deletion manifest.")
        elif len(record) != 2 or not isinstance(record[1], str):
            raise CloneError("Invalid directory record in directory deletion manifest.")
        relative = clone_directory._relative(record[1])
        if relative.as_posix() != record[1]:
            raise CloneError("Directory manifest paths must be normalized.")
        if json.dumps(record, separators=(",", ":")) != line:
            raise CloneError("Directory manifest records are not canonical.")
        if record[1] in kinds:
            raise CloneError("Duplicate path in directory deletion manifest.")
        kinds[record[1]] = record[0]
    for relative, kind in kinds.items():
        for parent in PurePosixPath(relative).parents:
            parent_path = parent.as_posix()
            if parent_path == ".":
                continue
            if kinds.get(parent_path) != "dir":
                raise CloneError("Directory deletion manifest has an invalid parent structure.")


def _members(registry: CloneRegistry, deletion: sqlite3.Row) -> list[sqlite3.Row]:
    row = registry.conn.execute("SELECT name FROM clone_sets WHERE id=?", (deletion["set_id"],)).fetchone()
    if row is None:
        raise CloneError("The clone set for this directory deletion no longer exists.")
    members = registry.members(row["name"])
    keys = {(member["drive_id"], member["relative_path"]) for member in members}
    targets = registry.conn.execute(
        "SELECT drive_id, member_path FROM clone_directory_deletion_targets WHERE deletion_id=?",
        (deletion["id"],),
    ).fetchall()
    if len(keys) < 2 or keys != {(target["drive_id"], target["member_path"]) for target in targets}:
        raise CloneError("Clone membership changed since the directory deletion was queued; review the job.")
    return members


def _check_conflicts(registry: CloneRegistry, deletion: sqlite3.Row,
                     members: list[sqlite3.Row]) -> None:
    path, original, staging = _paths(deletion)
    clone_rename._check_other_sets(registry, deletion["set_id"], members, path, staging)
    clone_rename._check_other_sets(registry, deletion["set_id"], members, path, original)
    clone_rename._check_pending(
        registry, deletion["set_id"], members, path, staging,
        exclude_directory_deletion=deletion["id"],
    )
    clone_rename._check_pending(
        registry, deletion["set_id"], members, path, original,
        exclude_directory_deletion=deletion["id"],
    )


def inspect_directory_deletion(registry: CloneRegistry, set_name: str, member_number: int,
                               relative_path: str, progress: Callable[[], None] | None = None
                               ) -> tuple[sqlite3.Row, Path, os.stat_result, str, str]:
    _schema(registry)
    path = clone_directory._relative(relative_path)
    original = original_name(path.name)
    if original is None:
        raise CloneError("Only a quarantined clone directory can be queued for permanent deletion.")
    original_path = path.with_name(original)
    members = registry.members(set_name)
    if len(members) < 2 or not 1 <= member_number <= len(members):
        raise CloneError("Choose a valid member in a clone set with at least two members.")
    member = members[member_number - 1]
    root = _member_path(member)
    for item in (path, original_path):
        _check_registry_path(registry, root / item, True)
    set_id = registry.get_set(set_name)["id"]
    clone_rename._check_other_sets(registry, set_id, members, path, original_path)
    clone_rename._check_pending(registry, set_id, members, path, original_path)
    from .tui_local_delete import _check_mounts

    _check_mounts(root / path)
    manifest, digest, info = clone_directory._manifest(root, path, progress)
    if not stat.S_ISDIR(info.st_mode):
        raise CloneError(f"Not a directory: {path}")
    with clone_rename._parent(root, path.parts[:-1]) as parent_fd:
        if clone_rename._stat_at(parent_fd, original_path.name) is not None:
            raise CloneError("The original directory name exists; resolve it before deleting the quarantine.")
        clone_rename._check_parent(root, path.parts[:-1], parent_fd)
    return member, root, info, manifest, digest


def queue_directory_deletion(registry: CloneRegistry, set_name: str, member_number: int,
                             relative_path: str, progress: Callable[[], None] | None = None, *,
                             expected_member: tuple[str, str] | None = None,
                             expected_stat: os.stat_result | None = None,
                             expected_manifest: str | None = None,
                             expected_digest: str | None = None,
                             expected_members: tuple[tuple[str, str, str | None], ...] | None = None) -> str:
    member, root, info, manifest, digest = inspect_directory_deletion(
        registry, set_name, member_number, relative_path, progress
    )
    snapshot = tuple((item["drive_id"], item["relative_path"], item["root"])
                     for item in registry.members(set_name))
    key = (member["drive_id"], member["relative_path"])
    if expected_member is not None and key != expected_member:
        raise CloneError("Clone membership changed since preview; review again.")
    if expected_stat is not None and (
        info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    ) != (
        expected_stat.st_dev, expected_stat.st_ino, expected_stat.st_mode, expected_stat.st_size,
        expected_stat.st_mtime_ns, expected_stat.st_ctime_ns
    ):
        raise CloneError("The selected directory changed since preview; review again.")
    if expected_manifest is not None and (manifest, digest) != (expected_manifest, expected_digest):
        raise CloneError("The selected directory tree changed since preview; review again.")
    if expected_members is not None and snapshot != expected_members:
        raise CloneError("Clone membership or mappings changed since preview; review again.")

    path = clone_directory._relative(relative_path)
    original_path = path.with_name(original_name(path.name) or "")
    deletion_id = uuid.uuid4().hex
    staging_path = path.with_name(f".dsync-delete-{deletion_id}")
    set_id = registry.get_set(set_name)["id"]
    _check_registry_path(registry, root / staging_path, True)
    with clone_rename._parent(root, path.parts[:-1]) as parent_fd:
        if clone_rename._stat_at(parent_fd, staging_path.name) is not None:
            raise CloneError("The staging directory already exists; nothing was modified.")
    with registry.conn:
        registry.conn.execute("BEGIN IMMEDIATE")
        current = registry.members(set_name)
        if tuple((item["drive_id"], item["relative_path"], item["root"]) for item in current) != snapshot:
            raise CloneError("Clone membership or mappings changed during verification; review again.")
        clone_rename._check_other_sets(registry, set_id, current, path, staging_path)
        clone_rename._check_other_sets(registry, set_id, current, path, original_path)
        clone_rename._check_pending(registry, set_id, current, path, staging_path)
        clone_rename._check_pending(registry, set_id, current, path, original_path)
        with clone_rename._parent(root, path.parts[:-1]) as parent_fd:
            if clone_rename._stat_at(parent_fd, original_path.name) is not None:
                raise CloneError("The original directory name exists; resolve it before deleting the quarantine.")
            current_manifest, current_digest, current_info = clone_directory._manifest(root, path, progress)
        if ((current_info.st_dev, current_info.st_ino, current_info.st_mtime_ns, current_info.st_ctime_ns)
                != (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
                or (current_manifest, current_digest) != (manifest, digest)):
            raise CloneError("The selected directory changed during verification; review again.")
        registry.conn.execute(
            "INSERT INTO clone_directory_deletions VALUES (?, ?, ?, ?, ?, ?, ?)",
            (deletion_id, set_id, path.as_posix(), original_path.as_posix(),
             staging_path.as_posix(), manifest, digest),
        )
        registry.conn.executemany(
            "INSERT INTO clone_directory_deletion_targets VALUES (?, ?, ?, ?, 'pending')",
            [(uuid.uuid4().hex, deletion_id, item["drive_id"], item["relative_path"])
             for item in current],
        )
    return deletion_id


def directory_deletions(registry: CloneRegistry) -> list[sqlite3.Row]:
    _schema(registry)
    return registry.conn.execute(
        """SELECT d.*, s.name, SUM(t.status!='completed') AS pending,
                  EXISTS(SELECT 1 FROM clone_directory_deletion_cancellations c
                         WHERE c.deletion_id=d.id) AS cancelled
           FROM clone_directory_deletions d JOIN clone_sets s ON s.id=d.set_id
           JOIN clone_directory_deletion_targets t ON t.deletion_id=d.id
           GROUP BY d.id ORDER BY d.rowid"""
    ).fetchall()


def describe_directory_deletion(registry: CloneRegistry, deletion_id: str) -> sqlite3.Row:
    deletion = _deletion(registry, deletion_id)
    return registry.conn.execute(
        """SELECT d.*, s.name,
                  EXISTS(SELECT 1 FROM clone_directory_deletion_cancellations c
                         WHERE c.deletion_id=d.id) AS cancelled
           FROM clone_directory_deletions d JOIN clone_sets s ON s.id=d.set_id WHERE d.id=?""",
        (deletion["id"],),
    ).fetchone()


def directory_deletion_targets(registry: CloneRegistry, deletion_id: str) -> list[sqlite3.Row]:
    deletion = _deletion(registry, deletion_id)
    return registry.conn.execute(
        """SELECT t.*, m.drive_name, p.root FROM clone_directory_deletion_targets t
           LEFT JOIN members m ON m.set_id=? AND m.drive_id=t.drive_id AND m.relative_path=t.member_path
           LEFT JOIN mounts p ON p.drive_id=t.drive_id WHERE t.deletion_id=?
           ORDER BY m.drive_name, m.relative_path""",
        (deletion["set_id"], deletion["id"]),
    ).fetchall()


def _check_cancel_safe(registry: CloneRegistry, deletion: sqlite3.Row) -> int:
    _members(registry, deletion)
    targets = registry.conn.execute(
        "SELECT * FROM clone_directory_deletion_targets WHERE deletion_id=? AND status!='completed'",
        (deletion["id"],),
    ).fetchall()
    if any(target["status"] != "pending" for target in targets):
        raise CloneError("Only unstaged remaining directory deletions can be cancelled.")
    path, _, staged = _paths(deletion)
    for target in targets:
        member = clone_queue._member(registry, deletion["set_id"], target["drive_id"], target["member_path"])
        root = _member_path(member)
        root_info = root.stat()
        _check_registry_path(registry, root / staged, True)
        with clone_rename._parent(root, path.parts[:-1]) as parent_fd:
            if clone_rename._stat_at(parent_fd, staged.name) is not None:
                raise CloneError("A staging directory exists; inspect it before cancelling.")
            clone_rename._check_parent(root, path.parts[:-1], parent_fd)
            current_root = _member_path(member)
            current_info = current_root.stat()
            if current_root != root or (root_info.st_dev, root_info.st_ino) != (
                current_info.st_dev, current_info.st_ino
            ):
                raise CloneError("The drive changed during cancellation; review again.")
    return len(targets)


def export_directory_deletion(registry: CloneRegistry, deletion_id: str, path: Path) -> None:
    """Export one job definition and cancellation state, never local target completion."""
    _schema(registry)
    deletion = _deletion(registry, deletion_id)
    with registry.conn:
        registry.conn.execute("BEGIN")
        _members(registry, deletion)
        job = {
            key: deletion[key]
            for key in ("id", "set_id", "path", "original_path", "staging_path", "manifest", "digest")
        }
        job["cancelled"] = bool(registry.conn.execute(
            "SELECT 1 FROM clone_directory_deletion_cancellations WHERE deletion_id=?",
            (deletion["id"],),
        ).fetchone())
        job["targets"] = [dict(target) for target in registry.conn.execute(
            """SELECT id, drive_id, member_path FROM clone_directory_deletion_targets
               WHERE deletion_id=? ORDER BY id""", (deletion["id"],)
        )]
    with path.expanduser().open("x", encoding="utf-8") as stream:
        json.dump({"version": 1, "directory_deletion": job}, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def import_directory_deletion(registry: CloneRegistry, path: Path, *,
                              accept_cancellation: bool = False) -> str:
    """Import a reviewed directory job without trusting remote target completion."""
    _schema(registry)
    try:
        data = json.loads(path.expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CloneError(f"Cannot read directory deletion export {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(
        data.get("directory_deletion"), dict
    ):
        raise CloneError("Invalid or unsupported directory deletion export.")
    job = data["directory_deletion"]
    values = tuple(job.get(key) for key in (
        "id", "set_id", "path", "original_path", "staging_path", "manifest", "digest"
    ))
    deletion_id, set_id, relative, original, staged, manifest, digest = values
    if not isinstance(deletion_id, str) or not re.fullmatch(r"[0-9a-f]{32}", deletion_id):
        raise CloneError("Invalid directory deletion ID in export.")
    if not all(isinstance(value, str) and value for value in (set_id, relative, original, staged)):
        raise CloneError("Invalid set or path in directory deletion export.")
    _validate_manifest(manifest, digest)
    if type(job.get("cancelled")) is not bool:
        raise CloneError("Invalid cancellation state in directory deletion export.")
    cancelled = job["cancelled"]
    if cancelled and not accept_cancellation:
        raise CloneError(
            "This export contains a cancellation; review it and explicitly accept cancellation."
        )
    old, original_path, staging_path = (clone_directory._relative(value)
                                        for value in (relative, original, staged))
    expected_original = original_name(old.name)
    if (expected_original is None or old.as_posix() != relative or original_path.as_posix() != original
            or staging_path.as_posix() != staged or original_path != old.with_name(expected_original)
            or staging_path != old.with_name(f".dsync-delete-{deletion_id}")):
        raise CloneError("Invalid quarantine, original, or staging path in directory deletion export.")
    target_data = job.get("targets")
    if not isinstance(target_data, list) or len(target_data) < 2:
        raise CloneError("Invalid targets in directory deletion export.")
    entries = []
    for target in target_data:
        if not isinstance(target, dict):
            raise CloneError("Invalid target in directory deletion export.")
        target_id, drive_id, member_path = (
            target.get(key) for key in ("id", "drive_id", "member_path")
        )
        if not isinstance(target_id, str) or not re.fullmatch(r"[0-9a-f]{32}", target_id):
            raise CloneError("Invalid target ID in directory deletion export.")
        if not all(isinstance(value, str) and value for value in (drive_id, member_path)):
            raise CloneError("Invalid target member in directory deletion export.")
        if member_path != "." and clone_queue._relative(member_path).as_posix() != member_path:
            raise CloneError("Target member paths must be normalized.")
        entries.append((target_id, deletion_id, drive_id, member_path))
    try:
        with registry.conn:
            registry.conn.execute("BEGIN IMMEDIATE")
            set_row = registry.conn.execute(
                "SELECT name FROM clone_sets WHERE id=?", (set_id,)
            ).fetchone()
            if set_row is None:
                raise CloneError("Import the matching clone set before this directory deletion.")
            members = registry.members(set_row["name"])
            expected = {(member["drive_id"], member["relative_path"]) for member in members}
            actual = {(entry[2], entry[3]) for entry in entries}
            if len(expected) < 2 or expected != actual or len(actual) != len(entries):
                raise CloneError("Directory deletion targets do not match the local clone set.")
            existing = registry.conn.execute(
                "SELECT * FROM clone_directory_deletions WHERE id=?", (deletion_id,)
            ).fetchone()
            if existing:
                saved = registry.conn.execute(
                    """SELECT id, deletion_id, drive_id, member_path
                       FROM clone_directory_deletion_targets WHERE deletion_id=?""", (deletion_id,)
                ).fetchall()
                if tuple(existing) != values or {tuple(row) for row in saved} != set(entries):
                    raise CloneError("The directory deletion conflicts with local history.")
            else:
                if not cancelled:
                    clone_rename._check_other_sets(registry, set_id, members, old, staging_path)
                    clone_rename._check_other_sets(registry, set_id, members, old, original_path)
                    clone_rename._check_pending(registry, set_id, members, old, staging_path)
                    clone_rename._check_pending(registry, set_id, members, old, original_path)
                registry.conn.execute(
                    "INSERT INTO clone_directory_deletions VALUES (?, ?, ?, ?, ?, ?, ?)", values
                )
                registry.conn.executemany(
                    """INSERT INTO clone_directory_deletion_targets
                       VALUES (?, ?, ?, ?, 'pending')""", entries
                )
            locally_cancelled = registry.conn.execute(
                "SELECT 1 FROM clone_directory_deletion_cancellations WHERE deletion_id=?",
                (deletion_id,),
            ).fetchone()
            if locally_cancelled and not cancelled:
                raise CloneError(
                    "This directory deletion was cancelled locally; refusing a stale active export."
                )
            if cancelled and not locally_cancelled:
                deletion = registry.conn.execute(
                    "SELECT * FROM clone_directory_deletions WHERE id=?", (deletion_id,)
                ).fetchone()
                if not _check_cancel_safe(registry, deletion):
                    raise CloneError("This directory deletion has no remaining targets to cancel.")
                registry.conn.execute(
                    "INSERT INTO clone_directory_deletion_cancellations VALUES (?)", (deletion_id,)
                )
    except sqlite3.IntegrityError as exc:
        raise CloneError(f"Invalid or duplicate directory deletion in export: {exc}") from exc
    return deletion_id


def apply_directory_deletion(registry: CloneRegistry, deletion_id: str,
                             progress: Callable[[str], None] | None = None, *,
                             checkpoint: Callable[[], None] | None = None) -> int:
    if os.unlink not in os.supports_dir_fd or os.rmdir not in os.supports_dir_fd:
        raise CloneError("Safe clone-directory deletion requires directory-relative operations (Linux or WSL).")
    _schema(registry)
    deletion = _deletion(registry, deletion_id)
    if registry.conn.execute(
        "SELECT 1 FROM clone_directory_deletion_cancellations WHERE deletion_id=?", (deletion["id"],)
    ).fetchone():
        raise CloneError("This directory deletion was cancelled.")
    _members(registry, deletion)
    target_ids = [target["id"] for target in directory_deletion_targets(registry, deletion["id"])]
    for target_id in target_ids:
        if checkpoint:
            checkpoint()
        with registry.conn:
            registry.conn.execute("BEGIN IMMEDIATE")
            deletion = _deletion(registry, deletion["id"])
            members = _members(registry, deletion)
            _check_conflicts(registry, deletion, members)
            target = registry.conn.execute(
                "SELECT * FROM clone_directory_deletion_targets WHERE id=?", (target_id,)
            ).fetchone()
            if target["status"] == "completed":
                continue
            member = clone_queue._member(registry, deletion["set_id"], target["drive_id"], target["member_path"])
            try:
                root = _member_path(member)
            except CloneError as exc:
                if progress:
                    progress(f"Pending {member['drive_name']}: {exc}")
                continue
            path, original, staged = _paths(deletion)
            for item in (path, original, staged):
                _check_registry_path(registry, root / item, True)
            if target["status"] == "pending":
                try:
                    with clone_rename._parent(root, path.parts[:-1]) as parent_fd:
                        if clone_rename._stat_at(parent_fd, original.name) is not None:
                            raise CloneError("The original directory name exists; deletion was not attempted.")
                        if clone_rename._stat_at(parent_fd, staged.name) is None:
                            from .tui_local_delete import _check_mounts

                            _check_mounts(root / path)
                            clone_directory._validated_manifest(
                                root, path, deletion["manifest"], deletion["digest"], checkpoint
                            )
                            clone_rename._check_parent(root, path.parts[:-1], parent_fd)
                            rename_noreplace(parent_fd, path.name, staged.name)
                            os.fsync(parent_fd)
                        else:
                            clone_directory._validated_manifest(
                                root, staged, deletion["manifest"], deletion["digest"], checkpoint
                            )
                        registry.conn.execute(
                            "UPDATE clone_directory_deletion_targets SET status='staged' WHERE id=?", (target_id,)
                        )
                except FileNotFoundError:
                    if progress:
                        progress(f"Pending {member['drive_name']}: a required directory is missing.")
                    continue

        if progress:
            progress(f"Deleting staged directory on {member['drive_name']}: {staged}")
        from .tui_files import rename_anchor
        from .tui_local_delete import _delete_tree_contents

        with registry.conn:
            registry.conn.execute("BEGIN IMMEDIATE")
            deletion = _deletion(registry, deletion["id"])
            members = _members(registry, deletion)
            _check_conflicts(registry, deletion, members)
            target = registry.conn.execute(
                "SELECT * FROM clone_directory_deletion_targets WHERE id=?", (target_id,)
            ).fetchone()
            if target["status"] == "completed":
                continue
            if target["status"] != "staged":
                continue
            member = clone_queue._member(registry, deletion["set_id"], target["drive_id"], target["member_path"])
            try:
                root = _member_path(member)
            except CloneError as exc:
                if progress:
                    progress(f"Pending {member['drive_name']}: {exc}")
                continue
            path, original, staged = _paths(deletion)
            for item in (path, original, staged):
                _check_registry_path(registry, root / item, True)
            with clone_rename._parent(root, path.parts[:-1]) as parent_fd:
                if clone_rename._stat_at(parent_fd, original.name) is not None:
                    raise CloneError("The original directory name was recreated; inspect before continuing.")
                if clone_rename._stat_at(parent_fd, path.name) is not None:
                    raise CloneError("The quarantined directory name was recreated; inspect before continuing.")
                if clone_rename._stat_at(parent_fd, staged.name) is None:
                    raise CloneError("The staged directory is missing; inspect the target and reconcile manually.")
                anchor = rename_anchor(root / path.parent, staged.name)
                _delete_tree_contents(
                    parent_fd, staged.name, anchor, deletion["manifest"], checkpoint, allow_missing=True
                )
                os.fsync(parent_fd)
            registry.conn.execute(
                "UPDATE clone_directory_deletion_targets SET status='completed' WHERE id=?", (target_id,)
            )
        if progress:
            progress(f"Deleted matching quarantined directory on {member['drive_name']}.")
    return registry.conn.execute(
        """SELECT COUNT(*) FROM clone_directory_deletion_targets
           WHERE deletion_id=? AND status!='completed'""", (deletion["id"],)
    ).fetchone()[0]


def cancel_directory_deletion(registry: CloneRegistry, deletion_id: str) -> None:
    _schema(registry)
    deletion = _deletion(registry, deletion_id)
    with registry.conn:
        registry.conn.execute("BEGIN IMMEDIATE")
        _members(registry, deletion)
        if registry.conn.execute(
            "SELECT 1 FROM clone_directory_deletion_cancellations WHERE deletion_id=?", (deletion["id"],)
        ).fetchone():
            return
        if not _check_cancel_safe(registry, deletion):
            raise CloneError("This directory deletion has no remaining targets to cancel.")
        registry.conn.execute(
            "INSERT INTO clone_directory_deletion_cancellations VALUES (?)", (deletion["id"],)
        )


def reconcile_missing_directory_deletion(registry: CloneRegistry, deletion_id: str, target_id: str) -> None:
    _schema(registry)
    deletion = _deletion(registry, deletion_id)
    path, original, staged = _paths(deletion)
    with registry.conn:
        registry.conn.execute("BEGIN IMMEDIATE")
        members = _members(registry, deletion)
        _check_conflicts(registry, deletion, members)
        target = registry.conn.execute(
            "SELECT * FROM clone_directory_deletion_targets WHERE id=? AND deletion_id=?",
            (target_id, deletion["id"]),
        ).fetchone()
        if target is None or target["status"] == "completed":
            raise CloneError("Choose a pending or staged target to reconcile.")
        member = clone_queue._member(registry, deletion["set_id"], target["drive_id"], target["member_path"])
        root = _member_path(member)
        with clone_rename._parent(root, path.parts[:-1]) as parent_fd:
            if any(clone_rename._stat_at(parent_fd, item.name) is not None for item in (path, original, staged)):
                raise CloneError("The quarantined, original, or staging directory still exists; inspect all names.")
            registry.conn.execute(
                "UPDATE clone_directory_deletion_targets SET status='completed' WHERE id=?", (target_id,)
            )
