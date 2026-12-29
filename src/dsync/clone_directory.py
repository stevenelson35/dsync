"""Journaled rename and move of an identical directory across clone members."""

import errno
import hashlib
import json
import os
import re
import sqlite3
import stat
import uuid
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable

from . import clone_queue, clone_rename
from .clone_compare import _entries, _fingerprint, _member_path
from .clones import CloneError, CloneRegistry, _check_registry_path
from .safe_fs import rename_noreplace


def _schema(registry: CloneRegistry) -> None:
    clone_rename._schema(registry)
    registry.conn.executescript("""
        CREATE TABLE IF NOT EXISTS clone_directory_renames (
            id TEXT PRIMARY KEY, set_id TEXT NOT NULL REFERENCES clone_sets(id),
            source_drive TEXT NOT NULL, source_member TEXT NOT NULL,
            old_path TEXT NOT NULL, new_path TEXT NOT NULL, manifest TEXT NOT NULL, digest TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('local_pending', 'queued'))
        );
        CREATE TABLE IF NOT EXISTS clone_directory_rename_targets (
            id TEXT PRIMARY KEY, rename_id TEXT NOT NULL REFERENCES clone_directory_renames(id),
            drive_id TEXT NOT NULL, member_path TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('pending', 'completed')),
            UNIQUE(rename_id, drive_id, member_path)
        );
    """)


def _relative(value: str) -> PurePosixPath:
    path = clone_rename._relative(value)
    if not path.parts:
        raise CloneError("A clone directory operation must select a subdirectory, not its member root.")
    return path


def _destination(path: PurePosixPath, value: str) -> PurePosixPath:
    result = _relative(value)
    if result == path:
        raise CloneError("The new directory path must differ from the current path.")
    if path in result.parents:
        raise CloneError("A directory cannot be moved inside itself.")
    return result


def _manifest(root: Path, relative: PurePosixPath, progress: Callable[[], None] | None = None
              ) -> tuple[str, str, os.stat_result]:
    directory = root / relative
    info = directory.stat(follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode):
        raise CloneError(f"Not a regular directory: {relative}")
    try:
        (directory / ".dsync").lstat()
    except FileNotFoundError:
        pass
    else:
        raise CloneError("Clone directory operations cannot include dsync metadata.")
    lines = []
    directories = {".": _fingerprint(info)}
    for item, entry, entry_info in _entries(directory):
        if any(part.casefold() == ".dsync" for part in PurePosixPath(item).parts):
            raise CloneError("Clone directory operations cannot include dsync metadata.")
        if stat.S_ISDIR(entry_info.st_mode):
            directories[item] = _fingerprint(entry_info)
            record = ("dir", item)
        else:
            parts = PurePosixPath(item).parts
            with clone_rename._parent(directory, parts[:-1]) as fd:
                file_info, file_digest = clone_rename._hash_at(fd, parts[-1], progress)
            if _fingerprint(file_info) != _fingerprint(entry_info):
                raise CloneError(f"File changed during directory verification: {entry}")
            record = ("file", item, entry_info.st_size, file_digest)
        line = json.dumps(record, separators=(",", ":"))
        lines.append(line)
        if progress:
            progress()
    lines.sort()
    normalized = "\n".join(lines) + "\n"
    digest = hashlib.sha256(normalized.encode()).hexdigest()
    for item, expected in directories.items():
        path = directory if item == "." else directory / item
        try:
            current = path.stat(follow_symlinks=False)
        except OSError as exc:
            raise CloneError(f"Directory changed during verification: {path}") from exc
        if _fingerprint(current) != expected:
            raise CloneError(f"Directory changed during verification: {path}")
    after = directory.stat(follow_symlinks=False)
    if _fingerprint(after) != _fingerprint(info):
        raise CloneError(f"Directory changed during verification: {directory}")
    return normalized, digest, info


def _validated_manifest(root: Path, path: PurePosixPath, manifest: str, digest: str,
                        progress: Callable[[], None] | None = None) -> os.stat_result:
    actual_manifest, actual_digest, info = _manifest(root, path, progress)
    if actual_manifest != manifest or actual_digest != digest:
        raise CloneError(f"Directory tree differs from the queued operation: {root / path}")
    return info


def inspect_tree_propagation(registry: CloneRegistry, set_name: str, member_number: int, relative_path: str,
                             progress: Callable[[], None] | None = None
                             ) -> tuple[sqlite3.Row, Path, str, str, os.stat_result]:
    """Verify an existing clone tree before queueing its directories and files."""
    _schema(registry)
    relative = _relative(relative_path)
    members = registry.members(set_name)
    if len(members) < 2 or not 1 <= member_number <= len(members):
        raise CloneError("Choose a valid member in a clone set with at least two members.")
    set_id = registry.get_set(set_name)["id"]
    clone_rename._check_other_sets(registry, set_id, members, relative, relative)
    clone_rename._check_pending(registry, set_id, members, relative, relative)
    member = members[member_number - 1]
    root = _member_path(member)
    _check_registry_path(registry, root / relative, True)
    root_info = root.stat()
    with clone_rename._parent(root, relative.parts[:-1]) as parent_fd:
        before = clone_rename._stat_at(parent_fd, relative.name)
        if before is None or not stat.S_ISDIR(before.st_mode):
            raise CloneError(f"Not a directory: {relative}")
        manifest, digest, info = _manifest(root, relative, progress)
        if _fingerprint(info) != _fingerprint(before):
            raise CloneError("The selected directory changed during verification.")
        clone_rename._check_parent(root, relative.parts[:-1], parent_fd)
    current_root = _member_path(member)
    current_root_info = current_root.stat()
    if current_root != root or (root_info.st_dev, root_info.st_ino) != (
        current_root_info.st_dev, current_root_info.st_ino
    ):
        raise CloneError("The source drive changed during directory verification.")

    return member, root, manifest, digest, info


def _tree_directories(relative: PurePosixPath, directory_names: Iterable[str]) -> tuple[PurePosixPath, ...]:
    paths = {
        PurePosixPath(*relative.parts[:depth])
        for depth in range(1, len(relative.parts) + 1)
    }
    paths.update(relative / name for name in directory_names)
    return tuple(sorted(paths, key=lambda path: (len(path.parts), path.as_posix())))


def queue_tree_propagation(registry: CloneRegistry, set_name: str, member_number: int, relative_path: str,
                           progress: Callable[[], None] | None = None, *,
                           expected_manifest: str, expected_digest: str,
                           expected_member: tuple[str, str],
                           expected_members: tuple[tuple[str, str, str | None], ...]) -> list[str]:
    """Atomically queue reviewed tree directories and files without modifying targets."""
    relative = _relative(relative_path)
    member, root, manifest, digest, _ = inspect_tree_propagation(
        registry, set_name, member_number, relative_path, progress
    )
    if (member["drive_id"], member["relative_path"]) != expected_member:
        raise CloneError("Clone membership changed since preview; review again.")
    if (manifest, digest) != (expected_manifest, expected_digest):
        raise CloneError("The directory tree changed since preview; review again.")

    records = [json.loads(line) for line in manifest.splitlines() if line]
    empty_digest = hashlib.sha256(b"").hexdigest()
    directory_paths = _tree_directories(
        relative, (record[1] for record in records if record[0] == "dir")
    )
    directory_jobs = [
        (uuid.uuid4().hex, path, 0, empty_digest) for path in directory_paths
    ]
    file_jobs = [(uuid.uuid4().hex, relative / record[1], record[2], record[3])
                 for record in records if record[0] == "file"]
    set_id = registry.get_set(set_name)["id"]
    root_info = root.stat()
    with registry.conn:
        registry.conn.execute("BEGIN IMMEDIATE")
        members = registry.members(set_name)
        if tuple((m["drive_id"], m["relative_path"], m["root"]) for m in members) != expected_members:
            raise CloneError("Clone membership or mappings changed since preview; review again.")
        if _member_path(member) != root:
            raise CloneError("The source drive changed since preview; review again.")
        for path in directory_paths:
            clone_rename._check_other_sets(registry, set_id, members, path, path)
        clone_rename._check_pending(registry, set_id, members, relative, relative)
        with clone_rename._parent(root, relative.parts[:-1]) as parent_fd:
            before = clone_rename._stat_at(parent_fd, relative.name)
            verified = _validated_manifest(root, relative, manifest, digest, progress)
            if before is None or _fingerprint(before) != _fingerprint(verified):
                raise CloneError("The directory changed during final verification.")
            clone_rename._check_parent(root, relative.parts[:-1], parent_fd)
            current_root = _member_path(member)
            current_root_info = current_root.stat()
            if current_root != root or (root_info.st_dev, root_info.st_ino) != (
                current_root_info.st_dev, current_root_info.st_ino
            ):
                raise CloneError("The source drive changed during final verification.")
        for job_id, path, size, file_digest in directory_jobs:
            if progress:
                progress()
            clone_queue._insert_job(
                registry, job_id, set_id, member["drive_id"], member["relative_path"],
                path.as_posix(), size, file_digest, kind="directory",
            )
        for job_id, path, size, file_digest in file_jobs:
            if progress:
                progress()
            clone_queue._insert_job(registry, job_id, set_id, member["drive_id"], member["relative_path"],
                                    path.as_posix(), size, file_digest)
        if progress:
            progress()
    return [job_id for job_id, _, _, _ in (*directory_jobs, *file_jobs)]


def _members(registry: CloneRegistry, rename: sqlite3.Row) -> list[sqlite3.Row]:
    name = registry.conn.execute("SELECT name FROM clone_sets WHERE id=?", (rename["set_id"],)).fetchone()
    if name is None:
        raise CloneError("The clone set for this directory operation no longer exists.")
    members = registry.members(name["name"])
    keys = {(member["drive_id"], member["relative_path"]) for member in members}
    targets = registry.conn.execute(
        "SELECT drive_id, member_path FROM clone_directory_rename_targets WHERE rename_id=?", (rename["id"],)
    ).fetchall()
    source = (rename["source_drive"], rename["source_member"])
    if len(keys) < 2 or source not in keys or keys - {source} != {
        (target["drive_id"], target["member_path"]) for target in targets
    }:
        raise CloneError("Clone membership changed since the directory operation was queued; review it.")
    return members


def _check_paths(registry: CloneRegistry, rename: sqlite3.Row, members: list[sqlite3.Row],
                 *, exclude: str | None = None) -> None:
    old, new = _relative(rename["old_path"]), _relative(rename["new_path"])
    clone_rename._check_other_sets(registry, rename["set_id"], members, old, new)
    clone_rename._check_pending(
        registry, rename["set_id"], members, old, new, exclude_directory=exclude
    )


def inspect_directory_change(registry: CloneRegistry, set_name: str, member_number: int,
                             old_value: str, new_value: str) -> tuple[sqlite3.Row, Path, os.stat_result]:
    _schema(registry)
    old = _relative(old_value)
    new = _destination(old, new_value)
    set_id = registry.get_set(set_name)["id"]
    members = registry.members(set_name)
    if len(members) < 2 or member_number < 1 or member_number > len(members):
        raise CloneError("Choose a valid member in a clone set with at least two members.")
    clone_rename._check_other_sets(registry, set_id, members, old, new)
    clone_rename._check_pending(registry, set_id, members, old, new)
    member = members[member_number - 1]
    root = _member_path(member)
    for path in (old, new):
        _check_registry_path(registry, root / path, True)
    try:
        root_info = root.stat()
        with clone_rename._parent(root, old.parts[:-1]) as old_fd:
            with clone_rename._parent(root, new.parts[:-1]) as new_fd:
                old_info = clone_rename._stat_at(old_fd, old.name)
                if old_info is None or not stat.S_ISDIR(old_info.st_mode):
                    raise CloneError(f"Not a directory: {old}")
                if clone_rename._stat_at(new_fd, new.name) is not None:
                    raise CloneError(f"Destination already exists; nothing was overwritten: {new}")
                clone_rename._check_parent(root, old.parts[:-1], old_fd)
                clone_rename._check_parent(root, new.parts[:-1], new_fd)
        if (_member_path(member) != root or
                _fingerprint(root.stat()) != _fingerprint(root_info)):
            raise CloneError("Source drive changed while inspecting the directory.")
        return member, root, old_info
    except OSError as exc:
        raise CloneError(f"Cannot inspect clone directory: {exc}") from exc


def start_directory_move(registry: CloneRegistry, set_name: str, member_number: int, old_value: str,
                        new_value: str, progress: Callable[[], None] | None = None, *,
                        expected_member: tuple[str, str] | None = None,
                        expected_members: tuple[tuple[str, str, str | None], ...] | None = None,
                        expected_stat: os.stat_result | None = None) -> str:
    """Hash the complete selected directory and queue matching trees without changing files."""
    _schema(registry)
    old = _relative(old_value)
    new = _destination(old, new_value)
    member, root, info = inspect_directory_change(registry, set_name, member_number, old.as_posix(), new.as_posix())
    members = registry.members(set_name)
    snapshot = tuple((m["drive_id"], m["relative_path"], m["root"]) for m in members)
    key = (member["drive_id"], member["relative_path"])
    if expected_member is not None and key != expected_member:
        raise CloneError("Clone membership changed since preview; review again.")
    if expected_members is not None and snapshot != expected_members:
        raise CloneError("Clone membership or mappings changed since preview; review again.")
    if expected_stat is not None and _fingerprint(info) != _fingerprint(expected_stat):
        raise CloneError("The selected directory changed since preview; review again.")
    manifest, digest, info = _manifest(root, old, progress)
    rename_id = uuid.uuid4().hex
    set_id = registry.get_set(set_name)["id"]
    with registry.conn:
        registry.conn.execute("BEGIN IMMEDIATE")
        current = registry.members(set_name)
        if tuple((m["drive_id"], m["relative_path"], m["root"]) for m in current) != snapshot:
            raise CloneError("Clone membership or mappings changed during verification; review again.")
        clone_rename._check_other_sets(registry, set_id, current, old, new)
        clone_rename._check_pending(registry, set_id, current, old, new)
        registry.conn.execute(
            """INSERT INTO clone_directory_renames
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'local_pending')""",
            (rename_id, set_id, member["drive_id"], member["relative_path"],
             old.as_posix(), new.as_posix(), manifest, digest),
        )
        registry.conn.executemany(
            "INSERT INTO clone_directory_rename_targets VALUES (?, ?, ?, ?, 'pending')",
            [(uuid.uuid4().hex, rename_id, m["drive_id"], m["relative_path"])
             for m in current if (m["drive_id"], m["relative_path"]) != key],
        )
    return rename_id


def _open_subdirectory(root_fd: int, parts: tuple[str, ...]) -> int:
    fd = os.dup(root_fd)
    try:
        for part in parts:
            child_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child_fd
        return fd
    except OSError:
        os.close(fd)
        raise


def _copy_directory(root: Path, source: PurePosixPath, destination_fd: int,
                    partial_relative: PurePosixPath,
                    manifest: str, digest: str, progress: Callable[[], None] | None) -> None:
    partial_name = partial_relative.name
    records = [json.loads(line) for line in manifest.splitlines() if line]
    expected_files = {record[1]: (record[2], record[3]) for record in records if record[0] == "file"}
    directories = sorted(
        (PurePosixPath(record[1]) for record in records if record[0] == "dir"),
        key=lambda item: (len(item.parts), item.as_posix()),
    )
    source_fd = partial_fd = -1
    try:
        os.mkdir(partial_name, 0o700, dir_fd=destination_fd)
        partial_fd = os.open(partial_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=destination_fd)
        with clone_rename._parent(root, source.parts[:-1]) as source_parent_fd:
            source_fd = os.open(
                source.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=source_parent_fd
            )
        # Directory creation and file copying stay rooted in opened directory descriptors.
        for relative in directories:
            parent_fd = _open_subdirectory(partial_fd, relative.parts[:-1])
            try:
                os.mkdir(relative.name, 0o700, dir_fd=parent_fd)
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
        for relative, (size, file_digest) in sorted(expected_files.items()):
            parts = PurePosixPath(relative).parts
            src_parent = _open_subdirectory(source_fd, parts[:-1])
            dst_parent = _open_subdirectory(partial_fd, parts[:-1])
            try:
                source_file = os.open(
                    parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=src_parent
                )
                target_file = -1
                try:
                    before = os.fstat(source_file)
                    if not stat.S_ISREG(before.st_mode) or before.st_size != size:
                        raise CloneError(f"Source file changed while copying: {relative}")
                    target_file = os.open(
                        parts[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        0o600, dir_fd=dst_parent,
                    )
                    hasher = hashlib.sha256()
                    copied = 0
                    while block := os.read(source_file, 1024 * 1024):
                        hasher.update(block)
                        copied += len(block)
                        view = memoryview(block)
                        while view:
                            written = os.write(target_file, view)
                            view = view[written:]
                        if progress:
                            progress()
                    after = os.fstat(source_file)
                    current = clone_rename._stat_at(src_parent, parts[-1])
                    if (copied != size or hasher.hexdigest() != file_digest or current is None
                            or _fingerprint(before) != _fingerprint(after)
                            or _fingerprint(before) != _fingerprint(current)):
                        raise CloneError(f"Source file changed while copying: {relative}")
                    os.fsync(target_file)
                    os.fsync(dst_parent)
                finally:
                    if target_file >= 0:
                        os.close(target_file)
                    os.close(source_file)
            finally:
                os.close(src_parent)
                os.close(dst_parent)
            if progress:
                progress()
        copied_manifest, copied_digest, _ = _manifest(root, partial_relative, progress)
        if copied_manifest != manifest or copied_digest != digest:
            raise CloneError("The copied directory tree differs from the queued operation.")
        os.fsync(partial_fd)
        current_source = _validated_manifest(root, source, manifest, digest, progress)
        source_info = os.fstat(source_fd)
        if _fingerprint(current_source) != _fingerprint(source_info):
            raise CloneError("The source directory changed while copying.")
    except OSError as exc:
        raise CloneError(f"Cannot copy directory tree to the destination filesystem: {exc}") from exc
    finally:
        if source_fd >= 0:
            os.close(source_fd)
        if partial_fd >= 0:
            os.close(partial_fd)


def _delete_staged_directory(root: Path, parent_fd: int, parent_relative: PurePosixPath,
                             staged_name: str, manifest: str,
                             progress: Callable[[], None] | None) -> None:
    from .tui_files import rename_anchor
    from .tui_local_delete import _delete_tree_contents

    parent_path = root / parent_relative
    anchor = rename_anchor(parent_path, staged_name)
    _delete_tree_contents(parent_fd, staged_name, anchor, manifest, progress, allow_missing=True)


def _rename_member(registry: CloneRegistry, root: Path, old: PurePosixPath, new: PurePosixPath,
                   manifest: str, digest: str, progress: Callable[[], None] | None = None, *,
                   rename_id: str) -> bool:
    root_info = root.stat()
    renamed = False
    parents_opened = False
    try:
        with clone_rename._parent(root, old.parts[:-1]) as old_fd, \
                clone_rename._parent(root, new.parts[:-1]) as new_fd:
            parents_opened = True
            staged_name = f".dsync-move-{rename_id}.source"
            partial_name = f".dsync-move-{rename_id}.partial"
            old_info = clone_rename._stat_at(old_fd, old.name)
            new_info = clone_rename._stat_at(new_fd, new.name)
            staged_info = clone_rename._stat_at(old_fd, staged_name)
            if old_info is not None and staged_info is not None:
                raise CloneError(f"Both directory names exist; nothing was overwritten: {old} and {new}")
            clone_rename._check_parent(root, old.parts[:-1], old_fd)
            clone_rename._check_parent(root, new.parts[:-1], new_fd)
            if new_info is None:
                if staged_info is not None:
                    if old_info is None:
                        rename_noreplace(old_fd, staged_name, old.name)
                        os.fsync(old_fd)
                    raise CloneError("The destination is missing; the staged source was restored if possible.")
                if old_info is None:
                    return False
                source_info = _validated_manifest(root, old, manifest, digest, progress)
                if _fingerprint(source_info) != _fingerprint(old_info):
                    raise CloneError("The source directory changed before copying.")
                if old_info.st_dev == os.fstat(new_fd).st_dev:
                    try:
                        rename_noreplace(old_fd, old.name, new.name, destination_fd=new_fd)
                    except OSError as exc:
                        if exc.errno != errno.EXDEV:
                            raise
                    else:
                        os.fsync(old_fd)
                        if old.parts[:-1] != new.parts[:-1]:
                            os.fsync(new_fd)
                        _validated_manifest(root, new, manifest, digest, progress)
                        return True
                partial_path = root / new.parent / partial_name
                _check_registry_path(registry, partial_path, True)
                if clone_rename._stat_at(new_fd, partial_name) is not None:
                    raise CloneError(
                        f"An interrupted partial directory exists; inspect it before retrying: {partial_path}"
                    )
                _copy_directory(root, old, new_fd, new.parent / partial_name, manifest, digest, progress)
                rename_noreplace(new_fd, partial_name, new.name)
                os.fsync(new_fd)
                new_info = clone_rename._stat_at(new_fd, new.name)
                renamed = True
            else:
                _validated_manifest(root, new, manifest, digest, progress)
            if old_info is not None:
                _validated_manifest(root, old, manifest, digest, progress)
                stage_path = root / old.parent / staged_name
                _check_registry_path(registry, stage_path, True)
                rename_noreplace(old_fd, old.name, staged_name)
                os.fsync(old_fd)
                staged_info = clone_rename._stat_at(old_fd, staged_name)
            if staged_info is not None:
                _delete_staged_directory(root, old_fd, old.parent, staged_name, manifest, progress)
            current_root = root.stat()
            if (current_root.st_dev, current_root.st_ino) != (root_info.st_dev, root_info.st_ino):
                raise CloneError("Drive changed during directory move.")
            _validated_manifest(root, new, manifest, digest, progress)
            clone_rename._check_parent(root, old.parts[:-1], old_fd)
            clone_rename._check_parent(root, new.parts[:-1], new_fd)
            return True
    except FileNotFoundError as exc:
        if renamed:
            raise CloneError(
                f"Directory move may have completed; inspect both names {old} and {new}."
            ) from exc
        if parents_opened:
            raise CloneError(f"Directory contents changed during the move: {exc}") from exc
        return False


def finish_directory_move(registry: CloneRegistry, rename_id: str,
                          progress: Callable[[], None] | None = None) -> None:
    rename = _rename(registry, rename_id)
    with registry.conn:
        registry.conn.execute("BEGIN IMMEDIATE")
        rename = registry.conn.execute("SELECT * FROM clone_directory_renames WHERE id=?", (rename["id"],)).fetchone()
        if rename["status"] == "queued":
            return
        member = clone_queue._member(registry, rename["set_id"], rename["source_drive"], rename["source_member"])
        root = _member_path(member)
        members = _members(registry, rename)
        old, new = _relative(rename["old_path"]), _relative(rename["new_path"])
        _check_paths(registry, rename, members, exclude=rename["id"])
        for path in (old, new):
            _check_registry_path(registry, root / path, True)
        if not _rename_member(
            registry, root, old, new, rename["manifest"], rename["digest"], progress,
            rename_id=rename["id"],
        ):
            raise CloneError("The original directory or a required parent is missing.")
        if _member_path(member) != root:
            raise CloneError("The source drive changed; review both directory names.")
        registry.conn.execute("UPDATE clone_directory_renames SET status='queued' WHERE id=?", (rename["id"],))


def _rename(registry: CloneRegistry, rename_id: str) -> sqlite3.Row:
    _schema(registry)
    if not re.fullmatch(r"[0-9a-f]{4,32}", rename_id):
        raise CloneError("Directory operation ID must uniquely identify a job (at least four hexadecimal characters).")
    rows = registry.conn.execute(
        "SELECT * FROM clone_directory_renames WHERE id LIKE ?", (rename_id + "%",)
    ).fetchall()
    if len(rows) != 1:
        raise CloneError("Directory operation ID must uniquely identify a job (at least four hexadecimal characters).")
    return rows[0]


def directory_renames(registry: CloneRegistry) -> list[sqlite3.Row]:
    _schema(registry)
    return registry.conn.execute(
        """SELECT r.*, s.name, SUM(t.status='pending') AS pending FROM clone_directory_renames r
           JOIN clone_sets s ON s.id=r.set_id LEFT JOIN clone_directory_rename_targets t ON t.rename_id=r.id
           GROUP BY r.id ORDER BY r.rowid"""
    ).fetchall()


def describe_directory_rename(registry: CloneRegistry, rename_id: str) -> sqlite3.Row:
    rename = _rename(registry, rename_id)
    return registry.conn.execute(
        """SELECT r.*, s.name FROM clone_directory_renames r JOIN clone_sets s ON s.id=r.set_id WHERE r.id=?""",
        (rename["id"],),
    ).fetchone()


def validate_directory_move(registry: CloneRegistry, rename_id: str) -> None:
    rename = _rename(registry, rename_id)
    if (rename["status"] == "queued" and registry.conn.execute(
        """SELECT 1 FROM clone_directory_rename_targets
           WHERE rename_id=? AND status='pending' LIMIT 1""", (rename["id"],)
    ).fetchone() is None):
        return
    members = _members(registry, rename)
    _check_paths(registry, rename, members, exclude=rename["id"])


def directory_targets(registry: CloneRegistry, rename_id: str) -> list[sqlite3.Row]:
    rename = _rename(registry, rename_id)
    return registry.conn.execute(
        """SELECT t.*, m.drive_name, p.root FROM clone_directory_rename_targets t
           LEFT JOIN members m ON m.set_id=? AND m.drive_id=t.drive_id AND m.relative_path=t.member_path
           LEFT JOIN mounts p ON p.drive_id=t.drive_id WHERE t.rename_id=? ORDER BY m.drive_name""",
        (rename["set_id"], rename["id"]),
    ).fetchall()


def apply_directory_move(registry: CloneRegistry, rename_id: str,
                         progress: Callable[[str], None] | None = None, *,
                         heartbeat: Callable[[], None] | None = None) -> int:
    rename = _rename(registry, rename_id)
    if rename["status"] != "queued":
        raise CloneError("Finish the selected directory move before applying target jobs.")
    members = _members(registry, rename)
    _check_paths(registry, rename, members, exclude=rename["id"])
    targets = [row["id"] for row in directory_targets(registry, rename["id"])]
    old, new = _relative(rename["old_path"]), _relative(rename["new_path"])
    for target_id in targets:
        with registry.conn:
            registry.conn.execute("BEGIN IMMEDIATE")
            rename = registry.conn.execute(
                "SELECT * FROM clone_directory_renames WHERE id=?", (rename["id"],)
            ).fetchone()
            members = _members(registry, rename)
            _check_paths(registry, rename, members, exclude=rename["id"])
            target = registry.conn.execute(
                "SELECT * FROM clone_directory_rename_targets WHERE id=?", (target_id,)
            ).fetchone()
            if target["status"] == "completed":
                continue
            member = clone_queue._member(registry, rename["set_id"], target["drive_id"], target["member_path"])
            try:
                root = _member_path(member)
            except CloneError as exc:
                if progress:
                    progress(f"Pending {member['drive_name']}: {exc}")
                continue
            for path in (old, new):
                _check_registry_path(registry, root / path, True)
            if not _rename_member(
                registry, root, old, new, rename["manifest"], rename["digest"], heartbeat,
                rename_id=rename["id"],
            ):
                if progress:
                    progress(f"Pending {member['drive_name']}: directory or parent is missing.")
                continue
            if _member_path(member) != root:
                raise CloneError("Drive changed during directory move; review both names.")
            registry.conn.execute(
                "UPDATE clone_directory_rename_targets SET status='completed' WHERE id=?", (target_id,)
            )
        if progress:
            progress(f"Moved {member['drive_name']}:{old} -> {new}")
    return registry.conn.execute(
        "SELECT COUNT(*) FROM clone_directory_rename_targets WHERE rename_id=? AND status='pending'",
        (rename["id"],),
    ).fetchone()[0]


def cancel_directory_move(registry: CloneRegistry, rename_id: str) -> None:
    rename = _rename(registry, rename_id)
    members = _members(registry, rename)
    if rename["status"] != "local_pending":
        raise CloneError("Only a move whose source rename is pending can be cancelled.")
    source = clone_queue._member(registry, rename["set_id"], rename["source_drive"], rename["source_member"])
    root = _member_path(source)
    old, new = _relative(rename["old_path"]), _relative(rename["new_path"])
    staged_name = f".dsync-move-{rename['id']}.source"
    partial_name = f".dsync-move-{rename['id']}.partial"
    with registry.conn:
        registry.conn.execute("BEGIN IMMEDIATE")
        _check_paths(registry, rename, members, exclude=rename["id"])
        with clone_rename._parent(root, old.parts[:-1]) as source_parent_fd, \
                clone_rename._parent(root, new.parts[:-1]) as destination_parent_fd:
            if (clone_rename._stat_at(source_parent_fd, staged_name) is not None
                    or clone_rename._stat_at(destination_parent_fd, partial_name) is not None):
                raise CloneError(
                    "The move has staged source or partial destination data; inspect it and resume the move "
                    "before cancelling."
                )
        if not _rename_member(
            registry, root, new, old, rename["manifest"], rename["digest"], rename_id=rename["id"]
        ):
            raise CloneError("Cannot cancel: inspect both source directory names.")
        registry.conn.execute(
            "DELETE FROM clone_directory_rename_targets WHERE rename_id=?", (rename["id"],)
        )
        registry.conn.execute("DELETE FROM clone_directory_renames WHERE id=?", (rename["id"],))
