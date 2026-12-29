"""Journaled deletion of explicitly quarantined clone files."""

import json
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Callable, Generator

from . import clone_queue, clone_rename
from .clone_compare import _fingerprint, _member_path
from .clone_quarantine import original_name
from .clones import CloneError, CloneRegistry, _check_registry_path


def _schema(registry: CloneRegistry) -> None:
    clone_rename._schema(registry)
    registry.conn.executescript("""
        CREATE TABLE IF NOT EXISTS clone_deletions (
            id TEXT PRIMARY KEY, set_id TEXT NOT NULL REFERENCES clone_sets(id),
            path TEXT NOT NULL, original_path TEXT NOT NULL, staging_path TEXT NOT NULL,
            size INTEGER NOT NULL, digest TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS clone_deletion_targets (
            id TEXT PRIMARY KEY, deletion_id TEXT NOT NULL REFERENCES clone_deletions(id),
            drive_id TEXT NOT NULL, member_path TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('pending', 'staged', 'completed')),
            UNIQUE(deletion_id, drive_id, member_path)
        );
        CREATE TABLE IF NOT EXISTS clone_deletion_cancellations (
            deletion_id TEXT PRIMARY KEY REFERENCES clone_deletions(id)
        );
    """)


def _deletion(registry: CloneRegistry, deletion_id: str) -> sqlite3.Row:
    _schema(registry)
    if not re.fullmatch(r"[0-9a-f]{4,32}", deletion_id):
        raise CloneError("Deletion ID must uniquely identify a deletion (at least four hexadecimal characters).")
    rows = registry.conn.execute("SELECT * FROM clone_deletions WHERE id LIKE ?", (deletion_id + "%",)).fetchall()
    if len(rows) != 1:
        raise CloneError("Deletion ID must uniquely identify a deletion (at least four hexadecimal characters).")
    return rows[0]


def _paths(deletion: sqlite3.Row) -> tuple[PurePosixPath, PurePosixPath, PurePosixPath]:
    return (clone_rename._relative(deletion["path"]), clone_rename._relative(deletion["original_path"]),
            clone_rename._relative(deletion["staging_path"]))


def _members(registry: CloneRegistry, deletion: sqlite3.Row) -> list[sqlite3.Row]:
    row = registry.conn.execute("SELECT name FROM clone_sets WHERE id=?", (deletion["set_id"],)).fetchone()
    if row is None:
        raise CloneError("The clone set for this deletion no longer exists.")
    members = registry.members(row["name"])
    keys = {(member["drive_id"], member["relative_path"]) for member in members}
    targets = registry.conn.execute(
        "SELECT drive_id, member_path FROM clone_deletion_targets WHERE deletion_id=?", (deletion["id"],)
    ).fetchall()
    if len(keys) < 2 or keys != {(target["drive_id"], target["member_path"]) for target in targets}:
        raise CloneError("Clone membership changed since the deletion was queued; review the job.")
    return members


def _check_conflicts(registry: CloneRegistry, deletion: sqlite3.Row, members: list[sqlite3.Row]) -> None:
    path, original, staged = _paths(deletion)
    clone_rename._check_other_sets(registry, deletion["set_id"], members, path, staged)
    clone_rename._check_other_sets(registry, deletion["set_id"], members, path, original)
    clone_rename._check_pending(registry, deletion["set_id"], members, path, staged,
                                exclude_deletion=deletion["id"])
    clone_rename._check_pending(registry, deletion["set_id"], members, path, original,
                                exclude_deletion=deletion["id"])


def _check_original_absent(fd: int, name: str) -> None:
    if clone_rename._stat_at(fd, name) is not None:
        raise CloneError("The original name exists; reconcile it before deleting the staged copy.")


def _original_path(path: PurePosixPath, ordinary: bool) -> PurePosixPath:
    original = original_name(path.name)
    if ordinary:
        if original is not None:
            raise CloneError("A quarantined file cannot be queued as an ordinary deletion.")
        return path
    if original is None:
        raise CloneError("Only a quarantined regular file can be queued for clone deletion.")
    return clone_rename._new_path(path, original)


@contextmanager
def _unlink_outcome(deletion_id: str, target_id: str) -> Generator[list[bool], None, None]:
    attempted = [False]
    try:
        yield attempted
    except (CloneError, OSError, sqlite3.Error) as exc:
        if attempted[0]:
            raise CloneError(
                f"Deletion may have completed for job {deletion_id}, target {target_id}; "
                f"inspect the source and staged names before continuing: {exc}"
            ) from exc
        raise


def inspect_deletion(registry: CloneRegistry, set_name: str, member_number: int,
                     relative_path: str, *, ordinary: bool = False
                     ) -> tuple[sqlite3.Row, Path, os.stat_result]:
    """Validate a deletion preview without recording a job or modifying files."""
    _schema(registry)
    path = clone_rename._relative(relative_path)
    original_path = _original_path(path, ordinary)
    staging_path = clone_rename._new_path(path, f".dsync-delete-{uuid.uuid4().hex}")
    member, root, info, _ = clone_rename._inspect_change(
        registry, set_name, member_number, path, staging_path
    )
    members = registry.members(set_name)
    set_id = registry.get_set(set_name)["id"]
    clone_rename._check_other_sets(registry, set_id, members, path, original_path)
    clone_rename._check_pending(registry, set_id, members, path, original_path)
    _check_registry_path(registry, root / original_path, False)
    with clone_rename._parent(root, path.parts[:-1]) as fd:
        if not ordinary:
            _check_original_absent(fd, original_path.name)
        clone_rename._check_parent(root, path.parts[:-1], fd)
    return member, root, info


def queue_deletion(registry: CloneRegistry, set_name: str, member_number: int, relative_path: str,
                   progress: Callable[[], None] | None = None, *,
                   expected_member: tuple[str, str] | None = None,
                   expected_stat: os.stat_result | None = None,
                   expected_digest: str | None = None,
                   expected_members: tuple[tuple[str, str, str | None], ...] | None = None,
                   ordinary: bool = False) -> str:
    """Journal deletion for all members; do not delete or rename any files."""
    _schema(registry)
    path = clone_rename._relative(relative_path)
    original_path = _original_path(path, ordinary)
    deletion_id = uuid.uuid4().hex
    staging_path = clone_rename._new_path(path, f".dsync-delete-{deletion_id}")
    member, root, inspected, _ = clone_rename._inspect_change(
        registry, set_name, member_number, path, staging_path
    )
    members = registry.members(set_name)
    member_key = (member["drive_id"], member["relative_path"])
    snapshot = tuple((item["drive_id"], item["relative_path"], item["root"]) for item in members)
    if expected_member is not None and member_key != expected_member:
        raise CloneError("Clone membership changed since preview; review again.")
    if expected_members is not None and snapshot != expected_members:
        raise CloneError("Clone membership or mappings changed since preview; review again.")
    if expected_stat is not None and _fingerprint(inspected) != _fingerprint(expected_stat):
        raise CloneError("The selected file changed since preview; review again.")
    if expected_digest is not None and not re.fullmatch(r"[0-9a-f]{64}", expected_digest):
        raise CloneError("Invalid expected file digest.")
    set_id = registry.get_set(set_name)["id"]
    clone_rename._check_other_sets(registry, set_id, members, path, original_path)
    clone_rename._check_pending(registry, set_id, members, path, original_path)
    _check_registry_path(registry, root / original_path, False)
    root_info = root.stat()
    with clone_rename._parent(root, path.parts[:-1]) as fd:
        if not ordinary:
            _check_original_absent(fd, original_path.name)
        info, digest = clone_rename._hash_at(fd, path.name, progress)
        if _fingerprint(info) != _fingerprint(inspected):
            raise CloneError("The selected file changed during verification; review again.")
        if expected_digest is not None and digest != expected_digest:
            raise CloneError("The selected file contents changed since preview; review again.")
        if clone_rename._stat_at(fd, staging_path.name) is not None:
            raise CloneError("The staging name already exists; nothing was overwritten.")
        clone_rename._check_parent(root, path.parts[:-1], fd)
    current_root = _member_path(member)
    current_info = current_root.stat()
    if current_root != root or (root_info.st_dev, root_info.st_ino) != (current_info.st_dev, current_info.st_ino):
        raise CloneError("The source drive changed during verification.")
    with registry.conn:
        registry.conn.execute("BEGIN IMMEDIATE")
        current = registry.members(set_name)
        if tuple((item["drive_id"], item["relative_path"], item["root"]) for item in current) != snapshot:
            raise CloneError("Clone membership or mappings changed during verification; review again.")
        clone_rename._check_other_sets(registry, set_id, current, path, staging_path)
        clone_rename._check_other_sets(registry, set_id, current, path, original_path)
        clone_rename._check_pending(registry, set_id, current, path, staging_path)
        clone_rename._check_pending(registry, set_id, current, path, original_path)
        registry.conn.execute(
            "INSERT INTO clone_deletions VALUES (?, ?, ?, ?, ?, ?, ?)",
            (deletion_id, set_id, path.as_posix(), original_path.as_posix(), staging_path.as_posix(),
             info.st_size, digest),
        )
        registry.conn.executemany(
            "INSERT INTO clone_deletion_targets VALUES (?, ?, ?, ?, 'pending')",
            [(uuid.uuid4().hex, deletion_id, item["drive_id"], item["relative_path"]) for item in current],
        )
    return deletion_id


def deletions(registry: CloneRegistry) -> list[sqlite3.Row]:
    _schema(registry)
    return registry.conn.execute(
        """SELECT d.*, s.name, COUNT(t.id) AS targets, SUM(t.status!='completed') AS pending,
                  EXISTS(SELECT 1 FROM clone_deletion_cancellations c WHERE c.deletion_id=d.id) AS cancelled
           FROM clone_deletions d JOIN clone_sets s ON s.id=d.set_id
           JOIN clone_deletion_targets t ON t.deletion_id=d.id GROUP BY d.id ORDER BY d.rowid"""
    ).fetchall()


def describe_deletion(registry: CloneRegistry, deletion_id: str) -> sqlite3.Row:
    deletion = _deletion(registry, deletion_id)
    return registry.conn.execute(
        """SELECT d.*, s.name,
                  EXISTS(SELECT 1 FROM clone_deletion_cancellations c WHERE c.deletion_id=d.id) AS cancelled
           FROM clone_deletions d JOIN clone_sets s ON s.id=d.set_id WHERE d.id=?""",
        (deletion["id"],),
    ).fetchone()


def targets(registry: CloneRegistry, deletion_id: str) -> list[sqlite3.Row]:
    deletion = _deletion(registry, deletion_id)
    return registry.conn.execute(
        """SELECT t.*, m.drive_name, p.root FROM clone_deletion_targets t
           LEFT JOIN members m ON m.set_id=? AND m.drive_id=t.drive_id AND m.relative_path=t.member_path
           LEFT JOIN mounts p ON p.drive_id=t.drive_id WHERE t.deletion_id=?
           ORDER BY m.drive_name, m.relative_path""", (deletion["set_id"], deletion["id"])
    ).fetchall()


def _check_cancel_safe(registry: CloneRegistry, deletion: sqlite3.Row) -> int:
    _members(registry, deletion)
    rows = registry.conn.execute(
        "SELECT * FROM clone_deletion_targets WHERE deletion_id=? AND status!='completed'", (deletion["id"],)
    ).fetchall()
    if any(row["status"] != "pending" for row in rows):
        raise CloneError("A target is staged; resolve it before cancelling the deletion.")
    path, _, staged = _paths(deletion)
    for target in rows:
        member = clone_queue._member(registry, deletion["set_id"], target["drive_id"], target["member_path"])
        root = _member_path(member)
        root_info = root.stat()
        with clone_rename._parent(root, path.parts[:-1]) as fd:
            if clone_rename._stat_at(fd, staged.name) is not None:
                raise CloneError("A staging file exists; resolve it before cancelling the deletion.")
            clone_rename._check_parent(root, path.parts[:-1], fd)
            current_root = _member_path(member)
            current_info = current_root.stat()
            if current_root != root or (root_info.st_dev, root_info.st_ino) != (
                current_info.st_dev, current_info.st_ino
            ):
                raise CloneError("The drive changed during cancellation; review again.")
    return len(rows)


def cancel_deletion(registry: CloneRegistry, deletion_id: str) -> None:
    """Cancel remaining targets only after verifying no staged files are left behind."""
    deletion = _deletion(registry, deletion_id)
    with registry.conn:
        registry.conn.execute("BEGIN IMMEDIATE")
        deletion = registry.conn.execute("SELECT * FROM clone_deletions WHERE id=?", (deletion["id"],)).fetchone()
        if registry.conn.execute(
            "SELECT 1 FROM clone_deletion_cancellations WHERE deletion_id=?", (deletion["id"],)
        ).fetchone():
            return
        if not _check_cancel_safe(registry, deletion):
            raise CloneError("This deletion has no remaining targets to cancel.")
        registry.conn.execute(
            "INSERT INTO clone_deletion_cancellations (deletion_id) VALUES (?)", (deletion["id"],)
        )


def export_deletion(registry: CloneRegistry, deletion_id: str, path: Path) -> None:
    """Export one definition and cancellation state, never local target completion."""
    deletion = _deletion(registry, deletion_id)
    with registry.conn:
        registry.conn.execute("BEGIN")
        _members(registry, deletion)
        job = {key: deletion[key] for key in ("id", "set_id", "path", "original_path", "staging_path",
                                               "size", "digest")}
        job["kind"] = ("ordinary" if deletion["path"] == deletion["original_path"] else "quarantined")
        job["cancelled"] = bool(registry.conn.execute(
            "SELECT 1 FROM clone_deletion_cancellations WHERE deletion_id=?", (deletion["id"],)
        ).fetchone())
        job["targets"] = [dict(target) for target in registry.conn.execute(
            """SELECT id, drive_id, member_path FROM clone_deletion_targets
               WHERE deletion_id=? ORDER BY id""", (deletion["id"],)
        )]
    with path.expanduser().open("x", encoding="utf-8") as stream:
        json.dump({"version": 2, "deletion": job}, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def import_deletion(registry: CloneRegistry, path: Path, *, accept_cancellation: bool = False) -> str:
    """Import one reviewed definition without trusting remote target completion."""
    _schema(registry)
    try:
        data = json.loads(path.expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CloneError(f"Cannot read deletion export {path}: {exc}") from exc
    if (not isinstance(data, dict) or data.get("version") not in (1, 2)
            or not isinstance(data.get("deletion"), dict)):
        raise CloneError("Invalid or unsupported deletion export.")
    job = data["deletion"]
    values = tuple(job.get(key) for key in ("id", "set_id", "path", "original_path", "staging_path",
                                            "size", "digest"))
    deletion_id, set_id, relative, original, staged, size, digest = values
    kind = job.get("kind", "quarantined") if data["version"] == 2 else "quarantined"
    if not isinstance(deletion_id, str) or not re.fullmatch(r"[0-9a-f]{32}", deletion_id):
        raise CloneError("Invalid deletion ID in export.")
    if not all(isinstance(value, str) and value for value in (set_id, relative, original, staged)):
        raise CloneError("Invalid set or path in deletion export.")
    if type(size) is not int or size < 0 or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise CloneError("Invalid size or digest in deletion export.")
    if type(job.get("cancelled")) is not bool:
        raise CloneError("Invalid cancellation state in deletion export.")
    if not isinstance(kind, str) or kind not in ("ordinary", "quarantined"):
        raise CloneError("Invalid deletion type in export.")
    cancelled = job["cancelled"]
    if cancelled and not accept_cancellation:
        raise CloneError("This export contains a cancellation; review it and explicitly accept cancellation.")
    old, original_path, staging_path = (clone_rename._relative(value) for value in (relative, original, staged))
    expected_original = original_name(old.name)
    ordinary = kind == "ordinary"
    valid_original = original_path == old if ordinary else (
        expected_original is not None and original_path == old.with_name(expected_original)
    )
    if (ordinary and expected_original is not None) or (
            old.as_posix() != relative or original_path.as_posix() != original or staging_path.as_posix() != staged
            or not valid_original or staging_path != old.with_name(f".dsync-delete-{deletion_id}")):
        raise CloneError("Invalid quarantine, original, or staging path in deletion export.")
    target_data = job.get("targets")
    if not isinstance(target_data, list) or len(target_data) < 2:
        raise CloneError("Invalid targets in deletion export.")
    entries = []
    for target in target_data:
        if not isinstance(target, dict):
            raise CloneError("Invalid target in deletion export.")
        target_id, drive_id, member_path = (target.get(key) for key in ("id", "drive_id", "member_path"))
        if not isinstance(target_id, str) or not re.fullmatch(r"[0-9a-f]{32}", target_id):
            raise CloneError("Invalid target ID in deletion export.")
        if not all(isinstance(value, str) and value for value in (drive_id, member_path)):
            raise CloneError("Invalid target member in deletion export.")
        entries.append((target_id, deletion_id, drive_id, member_path))
    try:
        with registry.conn:
            registry.conn.execute("BEGIN IMMEDIATE")
            set_row = registry.conn.execute("SELECT name FROM clone_sets WHERE id=?", (set_id,)).fetchone()
            if set_row is None:
                raise CloneError("Import the matching clone set before this deletion.")
            members = registry.members(set_row["name"])
            expected = {(member["drive_id"], member["relative_path"]) for member in members}
            actual = {(entry[2], entry[3]) for entry in entries}
            if len(expected) < 2 or expected != actual or len(actual) != len(entries):
                raise CloneError("Deletion targets do not match the local clone set.")
            existing = registry.conn.execute("SELECT * FROM clone_deletions WHERE id=?", (deletion_id,)).fetchone()
            if existing:
                saved = registry.conn.execute(
                    "SELECT id, deletion_id, drive_id, member_path FROM clone_deletion_targets WHERE deletion_id=?",
                    (deletion_id,),
                ).fetchall()
                if tuple(existing) != values or {tuple(row) for row in saved} != set(entries):
                    raise CloneError("The deletion conflicts with local history.")
            else:
                if not cancelled:
                    clone_rename._check_other_sets(registry, set_id, members, old, staging_path)
                    clone_rename._check_other_sets(registry, set_id, members, old, original_path)
                    clone_rename._check_pending(registry, set_id, members, old, staging_path)
                    clone_rename._check_pending(registry, set_id, members, old, original_path)
                registry.conn.execute("INSERT INTO clone_deletions VALUES (?, ?, ?, ?, ?, ?, ?)", values)
                registry.conn.executemany(
                    "INSERT INTO clone_deletion_targets VALUES (?, ?, ?, ?, 'pending')", entries
                )
            locally_cancelled = registry.conn.execute(
                "SELECT 1 FROM clone_deletion_cancellations WHERE deletion_id=?", (deletion_id,)
            ).fetchone()
            if locally_cancelled and not cancelled:
                raise CloneError("This deletion was cancelled locally; refusing a stale active export.")
            if cancelled and not locally_cancelled:
                deletion = registry.conn.execute(
                    "SELECT * FROM clone_deletions WHERE id=?", (deletion_id,)
                ).fetchone()
                _check_cancel_safe(registry, deletion)
                registry.conn.execute("INSERT INTO clone_deletion_cancellations VALUES (?)", (deletion_id,))
    except sqlite3.IntegrityError as exc:
        raise CloneError(f"Invalid or duplicate deletion in export: {exc}") from exc
    return deletion_id


def reconcile_missing(registry: CloneRegistry, deletion_id: str, target_id: str) -> None:
    """Record an inspected missing target as resolved without deleting anything."""
    deletion = _deletion(registry, deletion_id)
    if not re.fullmatch(r"[0-9a-f]{4,32}", target_id):
        raise CloneError("Target ID must uniquely identify a target (at least four hexadecimal characters).")
    with registry.conn:
        registry.conn.execute("BEGIN IMMEDIATE")
        deletion = registry.conn.execute("SELECT * FROM clone_deletions WHERE id=?", (deletion["id"],)).fetchone()
        if registry.conn.execute(
            "SELECT 1 FROM clone_deletion_cancellations WHERE deletion_id=?", (deletion["id"],)
        ).fetchone():
            raise CloneError("This deletion was cancelled.")
        members = _members(registry, deletion)
        _check_conflicts(registry, deletion, members)
        rows = registry.conn.execute(
            "SELECT * FROM clone_deletion_targets WHERE deletion_id=? AND id LIKE ?",
            (deletion["id"], target_id + "%"),
        ).fetchall()
        if len(rows) != 1 or rows[0]["status"] not in ("pending", "staged"):
            raise CloneError("Target must uniquely identify a pending or staged deletion requiring reconciliation.")
        target = rows[0]
        member = clone_queue._member(registry, deletion["set_id"], target["drive_id"], target["member_path"])
        root = _member_path(member)
        root_info = root.stat()
        paths = _paths(deletion)
        for path in paths:
            _check_registry_path(registry, root / path, False)
        with clone_rename._parent(root, paths[0].parts[:-1]) as fd:
            if any(clone_rename._stat_at(fd, path.name) is not None for path in paths):
                raise CloneError("A deletion name still exists; reconciliation cannot mark the target complete.")
            os.fsync(fd)
            clone_rename._check_parent(root, paths[0].parts[:-1], fd)
            current_root = _member_path(member)
            current_info = current_root.stat()
            if current_root != root or (root_info.st_dev, root_info.st_ino) != (
                current_info.st_dev, current_info.st_ino
            ):
                raise CloneError("The drive changed during reconciliation; review again.")
            registry.conn.execute("UPDATE clone_deletion_targets SET status='completed' WHERE id=?", (target["id"],))


def apply_deletion(registry: CloneRegistry, deletion_id: str,
                   progress: Callable[[str], None] | None = None, *,
                   checkpoint: Callable[[], None] | None = None) -> int:
    """Delete verified ordinary or quarantined copies; unavailable members remain pending."""
    if os.unlink not in os.supports_dir_fd:
        raise CloneError("Safe deletion requires directory-relative unlink support.")
    deletion = _deletion(registry, deletion_id)
    if registry.conn.execute(
        "SELECT 1 FROM clone_deletion_cancellations WHERE deletion_id=?", (deletion["id"],)
    ).fetchone():
        raise CloneError("This deletion was cancelled.")
    _members(registry, deletion)
    target_ids = [row["id"] for row in targets(registry, deletion["id"])]
    for target_id in target_ids:
        if progress:
            progress(f"Checking target {target_id}.")
        with registry.conn:
            registry.conn.execute("BEGIN IMMEDIATE")
            deletion = registry.conn.execute("SELECT * FROM clone_deletions WHERE id=?", (deletion["id"],)).fetchone()
            members = _members(registry, deletion)
            _check_conflicts(registry, deletion, members)
            target = registry.conn.execute("SELECT * FROM clone_deletion_targets WHERE id=?", (target_id,)).fetchone()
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
            for entry in (path, original, staged):
                _check_registry_path(registry, root / entry, False)
            if target["status"] == "pending":
                try:
                    with clone_rename._parent(root, path.parts[:-1]) as fd:
                        if original != path:
                            _check_original_absent(fd, original.name)
                except FileNotFoundError:
                    if progress:
                        progress(f"Pending {member['drive_name']}: a required directory is missing.")
                    continue
                if progress:
                    progress(f"Verifying and staging {member['drive_name']}:{path}")
                if not clone_rename._rename_one(
                    root, path, staged, deletion["size"], deletion["digest"], progress=checkpoint
                ):
                    if progress:
                        progress(f"Pending {member['drive_name']}: file is missing or changed.")
                    continue
                if _member_path(member) != root:
                    raise CloneError("A drive changed during staging; review both names before retrying.")
                registry.conn.execute("UPDATE clone_deletion_targets SET status='staged' WHERE id=?", (target_id,))
        if progress:
            progress(f"Checking staged target {target_id}.")
        with _unlink_outcome(deletion["id"], target_id) as attempted, registry.conn:
            registry.conn.execute("BEGIN IMMEDIATE")
            deletion = registry.conn.execute("SELECT * FROM clone_deletions WHERE id=?", (deletion["id"],)).fetchone()
            members = _members(registry, deletion)
            _check_conflicts(registry, deletion, members)
            target = registry.conn.execute("SELECT * FROM clone_deletion_targets WHERE id=?", (target_id,)).fetchone()
            if target["status"] != "staged":
                continue
            member = clone_queue._member(registry, deletion["set_id"], target["drive_id"], target["member_path"])
            try:
                root = _member_path(member)
            except CloneError as exc:
                if progress:
                    progress(f"Pending {member['drive_name']}: {exc}")
                continue
            root_info = root.stat()
            path, original, staged = _paths(deletion)
            for entry in (path, original, staged):
                _check_registry_path(registry, root / entry, False)
            with clone_rename._parent(root, path.parts[:-1]) as fd:
                _check_original_absent(fd, original.name)
                if clone_rename._stat_at(fd, path.name) is not None:
                    raise CloneError("The deletion path was recreated; review both names before continuing.")
                staged_info = clone_rename._stat_at(fd, staged.name)
                if staged_info is None:
                    raise CloneError(
                        f"The staged file is missing on {member['drive_name']}; deletion may have completed "
                        "or the file may have been moved. Inspect all names and reconcile this target."
                    )
                if staged_info is not None:
                    verified, digest = clone_rename._hash_at(fd, staged.name, progress=checkpoint)
                    if verified.st_size != deletion["size"] or digest != deletion["digest"]:
                        raise CloneError("The staged file differs from the queued deletion; it was not deleted.")
                    clone_rename._check_parent(root, path.parts[:-1], fd)
                    current_root = _member_path(member)
                    current_info = current_root.stat()
                    if current_root != root or (root_info.st_dev, root_info.st_ino) != (
                        current_info.st_dev, current_info.st_ino
                    ):
                        raise CloneError("The drive changed before deletion; the staged file was not deleted.")
                    _check_original_absent(fd, original.name)
                    if clone_rename._stat_at(fd, path.name) is not None:
                        raise CloneError("The deletion path was recreated; the staged file was not deleted.")
                    current = clone_rename._stat_at(fd, staged.name)
                    if current is None or _fingerprint(current) != _fingerprint(verified):
                        raise CloneError("The staged file changed before deletion.")
                    attempted[0] = True
                    os.unlink(staged.name, dir_fd=fd)
                os.fsync(fd)
                clone_rename._check_parent(root, path.parts[:-1], fd)
            current_root = _member_path(member)
            current_info = current_root.stat()
            if current_root != root or (root_info.st_dev, root_info.st_ino) != (current_info.st_dev, current_info.st_ino):
                raise CloneError("The drive changed during deletion; review both names before retrying.")
            registry.conn.execute("UPDATE clone_deletion_targets SET status='completed' WHERE id=?", (target_id,))
        if progress:
            progress(f"Deleted {member['drive_name']}:{path}")
    return registry.conn.execute(
        "SELECT COUNT(*) FROM clone_deletion_targets WHERE deletion_id=? AND status!='completed'", (deletion["id"],)
    ).fetchone()[0]
