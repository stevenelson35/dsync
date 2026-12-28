"""Journaled, verified cross-filesystem moves of unrelated regular files."""

import os
import re
import sqlite3
import stat
import uuid
from pathlib import Path, PurePosixPath
from typing import Callable

from . import clone_copy, clone_queue, clone_rename
from .clones import CloneError, CloneRegistry
from .safe_fs import rename_noreplace
from .tui_files import DirectoryAnchor, RenameAnchor, _check_local_rename, directory_anchor
from .tui_local_copy import _validate


def _schema(registry: CloneRegistry) -> None:
    clone_copy._schema(registry)
    registry.conn.execute("""
        CREATE TABLE IF NOT EXISTS local_file_moves (
            id TEXT PRIMARY KEY, source_dir TEXT NOT NULL, destination_dir TEXT NOT NULL, name TEXT NOT NULL,
            source_dir_dev TEXT NOT NULL, source_dir_ino TEXT NOT NULL,
            destination_dir_dev TEXT NOT NULL, destination_dir_ino TEXT NOT NULL,
            file_dev TEXT NOT NULL, file_ino TEXT NOT NULL, mode INTEGER NOT NULL, size INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL, ctime_ns INTEGER NOT NULL, digest TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('allocating', 'copying', 'publishing', 'published', 'staged',
                                                   'completed', 'cancelled')),
            partial_dev TEXT, partial_ino TEXT, ready_dev TEXT, ready_ino TEXT
        )
    """)


def _move(registry: CloneRegistry, move_id: str) -> sqlite3.Row:
    _schema(registry)
    if not re.fullmatch(r"[0-9a-f]{4,32}", move_id):
        raise CloneError("Move ID must uniquely identify a move (at least four hexadecimal characters).")
    rows = registry.conn.execute("SELECT * FROM local_file_moves WHERE id LIKE ?", (move_id + "%",)).fetchall()
    if len(rows) != 1:
        raise CloneError("Move ID must uniquely identify a move (at least four hexadecimal characters).")
    return rows[0]


def moves(registry: CloneRegistry) -> list[sqlite3.Row]:
    _schema(registry)
    return registry.conn.execute("SELECT * FROM local_file_moves ORDER BY rowid").fetchall()


def describe_move(registry: CloneRegistry, move_id: str) -> sqlite3.Row:
    return _move(registry, move_id)


def _names(move_id: str) -> tuple[str, str, str]:
    return (f".dsync-move-{move_id}.source", f".dsync-move-{move_id}.ready",
            f".dsync-move-{move_id}.partial")


def _anchors(move: sqlite3.Row) -> tuple[DirectoryAnchor, DirectoryAnchor]:
    return (
        DirectoryAnchor(Path(move["source_dir"]), int(move["source_dir_dev"]), int(move["source_dir_ino"])),
        DirectoryAnchor(Path(move["destination_dir"]), int(move["destination_dir_dev"]),
                        int(move["destination_dir_ino"])),
    )


def _check_directories(move: sqlite3.Row) -> tuple[DirectoryAnchor, DirectoryAnchor]:
    source, destination = _anchors(move)
    if (source.root.resolve(strict=True) != source.root or destination.root.resolve(strict=True) != destination.root
            or directory_anchor(source.root) != source or directory_anchor(destination.root) != destination):
        raise CloneError("A move directory changed or was remounted; inspect both locations before continuing.")
    return source, destination


def _check_paths(registry: CloneRegistry, move: sqlite3.Row) -> None:
    source, destination = _anchors(move)
    staged, ready, partial = _names(move["id"])
    for path in (source.root / move["name"], source.root / staged, destination.root / move["name"],
                 destination.root / ready, destination.root / partial):
        _check_local_rename(registry, path, False, exclude_move=move["id"])


def _source_matches(move: sqlite3.Row, info: os.stat_result, *, renamed: bool = False) -> bool:
    return (stat.S_ISREG(info.st_mode) and str(info.st_dev) == move["file_dev"]
            and str(info.st_ino) == move["file_ino"] and info.st_mode == move["mode"]
            and info.st_size == move["size"] and info.st_mtime_ns == move["mtime_ns"]
            and (renamed or info.st_ctime_ns == move["ctime_ns"]))


def _verify_source(move: sqlite3.Row, fd: int, name: str, *, renamed: bool = False,
                   checkpoint: Callable[[], None] | None = None) -> os.stat_result:
    info, digest = clone_rename._hash_at(fd, name, checkpoint)
    if not _source_matches(move, info, renamed=renamed) or digest != move["digest"]:
        raise CloneError(f"The move source changed; it was not deleted: {name}")
    return info


def _verify_destination(move: sqlite3.Row, fd: int, name: str,
                        checkpoint: Callable[[], None] | None = None) -> os.stat_result:
    info, digest = clone_rename._hash_at(fd, name, checkpoint)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != move["size"]
            or str(info.st_dev) != move["ready_dev"] or str(info.st_ino) != move["ready_ino"]
            or stat.S_IMODE(info.st_mode) != (stat.S_IMODE(move["mode"]) & 0o777)
            or info.st_mtime_ns != move["mtime_ns"]
            or digest != move["digest"]):
        raise CloneError(f"The move destination changed; the source was retained: {name}")
    return info


def start_move(registry: CloneRegistry, source: RenameAnchor, destination: DirectoryAnchor,
               checkpoint: Callable[[], None] | None = None) -> str:
    """Verify and record a move without changing either file."""
    if not clone_queue._SAFE_DIRECTORY_OPERATIONS:
        raise CloneError("Safe cross-filesystem moves require directory-relative operations (Linux or WSL).")
    _schema(registry)
    if source.directory.device == destination.device:
        raise CloneError("This journal is for moves across different filesystems.")
    _validate(registry, source, destination)
    move_id = uuid.uuid4().hex
    staged, ready, partial = _names(move_id)
    for path in (source.directory.root / staged, destination.root / ready, destination.root / partial):
        _check_local_rename(registry, path, False)
        if os.path.lexists(path):
            raise CloneError(f"A move staging name already exists: {path}")
    with clone_rename._parent(source.directory.root, ()) as fd:
        info, digest = clone_rename._hash_at(fd, source.name, checkpoint)
        if (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (
            source.device, source.inode, source.mode, source.size, source.mtime_ns, source.ctime_ns
        ):
            raise CloneError("The move source changed during verification.")
        clone_rename._check_parent(source.directory.root, (), fd)
    with registry.conn:
        registry.conn.execute("BEGIN IMMEDIATE")
        _validate(registry, source, destination)
        for path in (source.directory.root / staged, destination.root / ready, destination.root / partial):
            _check_local_rename(registry, path, False)
            if os.path.lexists(path):
                raise CloneError(f"A move staging name already exists: {path}")
        registry.conn.execute(
            """INSERT INTO local_file_moves VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                                                    'allocating', NULL, NULL, NULL, NULL)""",
            (move_id, str(source.directory.root), str(destination.root), source.name,
             str(source.directory.device), str(source.directory.inode), str(destination.device),
             str(destination.inode), str(source.device), str(source.inode), source.mode, source.size,
             source.mtime_ns, source.ctime_ns, digest),
        )
    return move_id


def finish_move(registry: CloneRegistry, move_id: str,
                progress: Callable[[str], None] | None = None, *,
                checkpoint: Callable[[], None] | None = None) -> None:
    """Resume a move; unlink the source only after a verified durable destination exists."""
    if not clone_queue._SAFE_DIRECTORY_OPERATIONS:
        raise CloneError("Safe cross-filesystem moves require directory-relative operations (Linux or WSL).")
    move = _move(registry, move_id)
    if move["status"] == "completed":
        return
    if move["status"] == "cancelled":
        raise CloneError("This move was cancelled.")
    staged, ready, partial = _names(move["id"])
    source_dir, destination_dir = _check_directories(move)

    def report(message: str) -> None:
        if checkpoint:
            checkpoint()
        if progress:
            progress(message)

    def bytes_progress(done: int, total: int) -> None:
        if checkpoint:
            checkpoint()
        if progress:
            progress(f"Copying or verifying: {done:,} / {total:,} bytes")

    report("Checking the move journal.")
    if move["status"] == "allocating":
        report("Creating an exclusive partial destination.")
        with registry.conn:
            registry.conn.execute("BEGIN IMMEDIATE")
            _check_paths(registry, move)
            _check_directories(move)
            with clone_rename._parent(source_dir.root, ()) as src_fd, \
                    clone_rename._parent(destination_dir.root, ()) as dst_fd:
                _verify_source(move, src_fd, move["name"], checkpoint=checkpoint)
                if clone_rename._stat_at(dst_fd, move["name"]) is not None:
                    raise CloneError("The destination exists; the source was retained.")
                if clone_rename._stat_at(dst_fd, ready) is not None:
                    raise CloneError("The staged destination exists; the source was retained.")
                try:
                    partial_fd = os.open(partial, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                         0o600, dir_fd=dst_fd)
                except FileExistsError as exc:
                    raise CloneError(
                        "A partial destination already exists; inspect it or cancel the move without deleting it."
                    ) from exc
                try:
                    partial_info = os.fstat(partial_fd)
                    os.fsync(partial_fd)
                finally:
                    os.close(partial_fd)
                os.fsync(dst_fd)
                clone_rename._check_parent(destination_dir.root, (), dst_fd)
                _check_directories(move)
                registry.conn.execute(
                    "UPDATE local_file_moves SET status='copying', partial_dev=?, partial_ino=? WHERE id=?",
                    (str(partial_info.st_dev), str(partial_info.st_ino), move["id"]),
                )
        move = registry.conn.execute("SELECT * FROM local_file_moves WHERE id=?", (move["id"],)).fetchone()
    if move["status"] == "copying":
        with registry.conn:
            registry.conn.execute("BEGIN IMMEDIATE")
            _check_paths(registry, move)
            _check_directories(move)
            with clone_rename._parent(source_dir.root, ()) as src_fd, \
                    clone_rename._parent(destination_dir.root, ()) as dst_fd:
                _verify_source(move, src_fd, move["name"], checkpoint=checkpoint)
                if clone_rename._stat_at(dst_fd, move["name"]) is not None:
                    raise CloneError("The destination exists; the source was retained.")
                report("Copying and verifying the destination.")
                clone_queue._copy_verified(
                    source_dir.root / move["name"], dst_fd, ready, dst_fd, partial,
                    move["size"], move["digest"], bytes_progress,
                    expected_partial=(int(move["partial_dev"]), int(move["partial_ino"])),
                )
                _verify_source(move, src_fd, move["name"], checkpoint=checkpoint)
                ready_info, digest = clone_rename._hash_at(dst_fd, ready, checkpoint)
                if (ready_info.st_nlink != 1 or ready_info.st_size != move["size"] or digest != move["digest"]):
                    raise CloneError("The staged destination changed; the source was retained.")
                ready_fd = os.open(ready, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dst_fd)
                try:
                    current = os.fstat(ready_fd)
                    if (current.st_dev, current.st_ino) != (ready_info.st_dev, ready_info.st_ino):
                        raise CloneError("The staged destination changed; the source was retained.")
                    os.fchmod(ready_fd, stat.S_IMODE(move["mode"]) & 0o777)
                    os.utime(ready_fd, ns=(ready_info.st_atime_ns, move["mtime_ns"]))
                    os.fsync(ready_fd)
                finally:
                    os.close(ready_fd)
                clone_rename._check_parent(source_dir.root, (), src_fd)
                clone_rename._check_parent(destination_dir.root, (), dst_fd)
                _check_directories(move)
                registry.conn.execute(
                    "UPDATE local_file_moves SET status='publishing', ready_dev=?, ready_ino=? WHERE id=?",
                    (str(ready_info.st_dev), str(ready_info.st_ino), move["id"]),
                )
        move = registry.conn.execute("SELECT * FROM local_file_moves WHERE id=?", (move["id"],)).fetchone()
    if move["status"] == "publishing":
        report("Publishing the verified destination without overwriting.")
        with registry.conn:
            registry.conn.execute("BEGIN IMMEDIATE")
            _check_paths(registry, move)
            _check_directories(move)
            with clone_rename._parent(source_dir.root, ()) as src_fd, \
                    clone_rename._parent(destination_dir.root, ()) as dst_fd:
                _verify_source(move, src_fd, move["name"], checkpoint=checkpoint)
                ready_info = clone_rename._stat_at(dst_fd, ready)
                final_info = clone_rename._stat_at(dst_fd, move["name"])
                if ready_info is not None and final_info is not None:
                    raise CloneError("Both staged and final destinations exist; the source was retained.")
                if ready_info is not None:
                    _verify_destination(move, dst_fd, ready, checkpoint)
                    rename_noreplace(dst_fd, ready, move["name"])
                elif final_info is None:
                    raise CloneError("The staged destination is missing; the source was retained.")
                _verify_destination(move, dst_fd, move["name"], checkpoint)
                os.fsync(dst_fd)
                clone_rename._check_parent(destination_dir.root, (), dst_fd)
                _check_directories(move)
                registry.conn.execute("UPDATE local_file_moves SET status='published' WHERE id=?", (move["id"],))
        move = registry.conn.execute("SELECT * FROM local_file_moves WHERE id=?", (move["id"],)).fetchone()
    if move["status"] == "published":
        report("Verifying the destination and staging the source.")
        with registry.conn:
            registry.conn.execute("BEGIN IMMEDIATE")
            _check_paths(registry, move)
            _check_directories(move)
            with clone_rename._parent(source_dir.root, ()) as src_fd, \
                    clone_rename._parent(destination_dir.root, ()) as dst_fd:
                _verify_destination(move, dst_fd, move["name"], checkpoint)
                source_info = clone_rename._stat_at(src_fd, move["name"])
                stage_info = clone_rename._stat_at(src_fd, staged)
                if source_info is not None and stage_info is not None:
                    raise CloneError("Both source names exist; no source was deleted.")
                if source_info is None and stage_info is None:
                    raise CloneError("The source and its staging name are missing; inspect both locations.")
                _verify_source(move, src_fd, move["name"] if source_info is not None else staged,
                               renamed=source_info is None, checkpoint=checkpoint)
                if not clone_rename._rename_one(
                    source_dir.root, PurePosixPath(move["name"]), PurePosixPath(staged),
                    move["size"], move["digest"], progress=checkpoint,
                ):
                    raise CloneError("The source disappeared; inspect both locations.")
                _verify_source(move, src_fd, staged, renamed=True, checkpoint=checkpoint)
                _verify_destination(move, dst_fd, move["name"], checkpoint)
                _check_directories(move)
                registry.conn.execute("UPDATE local_file_moves SET status='staged' WHERE id=?", (move["id"],))
        move = registry.conn.execute("SELECT * FROM local_file_moves WHERE id=?", (move["id"],)).fetchone()
    if move["status"] == "staged":
        report("Verifying both copies before removing the staged source.")
        attempted = False
        try:
            with registry.conn:
                registry.conn.execute("BEGIN IMMEDIATE")
                _check_paths(registry, move)
                _check_directories(move)
                with clone_rename._parent(source_dir.root, ()) as src_fd, \
                        clone_rename._parent(destination_dir.root, ()) as dst_fd:
                    if clone_rename._stat_at(src_fd, move["name"]) is not None:
                        raise CloneError("The original source name was recreated; no source was deleted.")
                    if clone_rename._stat_at(src_fd, staged) is None:
                        raise CloneError("The staged source is missing; inspect and reconcile the uncertain outcome.")
                    destination_info = _verify_destination(move, dst_fd, move["name"], checkpoint)
                    source_info = _verify_source(move, src_fd, staged, renamed=True, checkpoint=checkpoint)
                    clone_rename._check_parent(source_dir.root, (), src_fd)
                    clone_rename._check_parent(destination_dir.root, (), dst_fd)
                    _check_directories(move)
                    if clone_rename._stat_at(src_fd, move["name"]) is not None:
                        raise CloneError("The original source name was recreated; no source was deleted.")
                    current_source = clone_rename._stat_at(src_fd, staged)
                    current_destination = clone_rename._stat_at(dst_fd, move["name"])
                    if (current_source is None or current_destination is None
                            or clone_rename._fingerprint(current_source) != clone_rename._fingerprint(source_info)
                            or clone_rename._fingerprint(current_destination) != clone_rename._fingerprint(destination_info)):
                        raise CloneError("A move file changed; the staged source was retained.")
                    attempted = True
                    os.unlink(staged, dir_fd=src_fd)
                    os.fsync(src_fd)
                    clone_rename._check_parent(source_dir.root, (), src_fd)
                    _check_directories(move)
                registry.conn.execute("UPDATE local_file_moves SET status='completed' WHERE id=?", (move["id"],))
        except (CloneError, OSError, sqlite3.Error) as exc:
            if attempted:
                raise CloneError(
                    f"The source unlink may have completed for move {move['id']}; inspect both source names "
                    f"and the destination before reconciling: {exc}"
                ) from exc
            raise
def cancel_move(registry: CloneRegistry, move_id: str) -> None:
    """Cancel only while the original source is verified and not staged."""
    move = _move(registry, move_id)
    if move["status"] == "cancelled":
        return
    if move["status"] in ("staged", "completed"):
        raise CloneError("The source may have been staged or removed; review and resolve the move instead.")
    source, _ = _check_directories(move)
    staged, _, _ = _names(move["id"])
    with registry.conn:
        registry.conn.execute("BEGIN IMMEDIATE")
        _check_paths(registry, move)
        _check_directories(move)
        with clone_rename._parent(source.root, ()) as fd:
            if clone_rename._stat_at(fd, staged) is not None:
                raise CloneError("A staged source exists; review and resolve it before cancelling.")
            _verify_source(move, fd, move["name"])
            clone_rename._check_parent(source.root, (), fd)
            _check_directories(move)
        registry.conn.execute("UPDATE local_file_moves SET status='cancelled' WHERE id=?", (move["id"],))


def reconcile_move(registry: CloneRegistry, move_id: str) -> None:
    """Record an inspected missing staged source as resolved without deleting anything."""
    move = _move(registry, move_id)
    if move["status"] != "staged":
        raise CloneError("Only a staged move can be reconciled.")
    source, destination = _check_directories(move)
    staged, _, _ = _names(move["id"])
    with registry.conn:
        registry.conn.execute("BEGIN IMMEDIATE")
        _check_paths(registry, move)
        _check_directories(move)
        with clone_rename._parent(source.root, ()) as src_fd, \
                clone_rename._parent(destination.root, ()) as dst_fd:
            if (clone_rename._stat_at(src_fd, move["name"]) is not None
                    or clone_rename._stat_at(src_fd, staged) is not None):
                raise CloneError("A source name exists; it cannot be marked resolved.")
            _verify_destination(move, dst_fd, move["name"])
            os.fsync(src_fd)
            os.fsync(dst_fd)
            clone_rename._check_parent(source.root, (), src_fd)
            clone_rename._check_parent(destination.root, (), dst_fd)
            _check_directories(move)
        registry.conn.execute("UPDATE local_file_moves SET status='completed' WHERE id=?", (move["id"],))
