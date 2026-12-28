"""Confirmed, verified copies outside clone sets."""

import hashlib
import os
import sqlite3
import stat
import time
import uuid
from contextlib import nullcontext
from pathlib import Path, PurePosixPath
from typing import Callable

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Static
from textual.worker import get_current_worker

from . import clone_copy, clone_directory, clone_queue, clone_rename
from .clone_compare import _entries, _fingerprint
from .clones import CloneError, CloneRegistry
from .safe_fs import rename_noreplace
from .tui_files import DirectoryAnchor, RenameAnchor, _check_local_rename, directory_anchor, rename_anchor


def _open_subdirectory(root_fd: int, parts: tuple[str, ...]) -> int:
    fd = os.dup(root_fd)
    try:
        for part in parts:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except OSError:
        os.close(fd)
        raise


def _validate(registry: CloneRegistry, source: RenameAnchor, destination: DirectoryAnchor) -> None:
    if not stat.S_ISREG(source.mode):
        raise CloneError("Local copying supports regular files only.")
    if (source.directory.root.resolve(strict=True) != source.directory.root
            or destination.root.resolve(strict=True) != destination.root):
        raise CloneError("Copy directories must be canonical paths without symlink aliases.")
    if rename_anchor(source.directory.root, source.name) != source:
        raise CloneError("The selected file changed since preview.")
    if directory_anchor(destination.root) != destination:
        raise CloneError("The destination directory changed since preview.")
    _check_local_rename(registry, source.directory.root / source.name, False)
    _check_local_rename(registry, destination.root / source.name, False)
    try:
        (destination.root / source.name).lstat()
    except FileNotFoundError:
        pass
    else:
        raise CloneError("Destination already exists; nothing will be overwritten.")


def _validate_directory(registry: CloneRegistry, source: RenameAnchor, destination: DirectoryAnchor) -> None:
    if not stat.S_ISDIR(source.mode):
        raise CloneError("Local directory copying requires a directory.")
    if (source.directory.root.resolve(strict=True) != source.directory.root
            or destination.root.resolve(strict=True) != destination.root):
        raise CloneError("Copy directories must be canonical paths without symlink aliases.")
    if rename_anchor(source.directory.root, source.name) != source:
        raise CloneError("The selected directory changed since preview.")
    if directory_anchor(destination.root) != destination:
        raise CloneError("The destination directory changed since preview.")
    source_path = source.directory.root / source.name
    if source_path == destination.root or source_path in destination.root.parents:
        raise CloneError("A directory cannot be copied into itself.")
    _check_local_rename(registry, source_path, True)
    _check_local_rename(registry, destination.root / source.name, True)
    if os.path.lexists(destination.root / source.name):
        raise CloneError("Destination already exists; nothing will be overwritten.")
    clone_directory._manifest(source.directory.root, PurePosixPath(source.name))


def _validate_directory_to_clone(registry: CloneRegistry, source: RenameAnchor,
                                 destination: DirectoryAnchor) -> None:
    if not stat.S_ISDIR(source.mode):
        raise CloneError("Copying a directory into a clone requires a directory.")
    if (source.directory.root.resolve(strict=True) != source.directory.root
            or destination.root.resolve(strict=True) != destination.root):
        raise CloneError("Copy directories must be canonical paths without symlink aliases.")
    if rename_anchor(source.directory.root, source.name) != source:
        raise CloneError("The selected directory changed since preview.")
    if directory_anchor(destination.root) != destination:
        raise CloneError("The destination directory changed since preview.")
    source_path = source.directory.root / source.name
    if source_path == destination.root or source_path in destination.root.parents:
        raise CloneError("A directory cannot be copied into itself.")
    _check_local_rename(registry, source_path, True)
    if os.path.lexists(destination.root / source.name):
        raise CloneError("Destination already exists; nothing will be overwritten.")
    clone_directory._manifest(source.directory.root, PurePosixPath(source.name))


def copy_directory_local(registry_path: Path, source: RenameAnchor, destination: DirectoryAnchor,
                         progress: Callable[[int, int], None] | None = None, *,
                         allow_clone_destination: bool = False,
                         registry: CloneRegistry | None = None) -> Path:
    """Copy a verified local directory tree without following links or replacing a destination."""
    if not clone_queue._SAFE_DIRECTORY_OPERATIONS:
        raise CloneError("Safe local directory copying requires directory-relative operations (Linux or WSL).")
    partial_name = f".dsync-local-copy-{uuid.uuid4().hex}.partial"
    partial_created = published = False
    source_dir = destination_dir = source_root_dir = partial_dir = -1
    owned_registry = registry is None
    try:
        if registry is None:
            registry = CloneRegistry(registry_path)
        lock = clone_queue.job_lock(registry) if owned_registry else nullcontext()
        try:
            with lock:
                clone_copy._schema(registry)
                with registry.conn:
                    registry.conn.execute("BEGIN IMMEDIATE")
                    if allow_clone_destination:
                        _validate_directory_to_clone(registry, source, destination)
                    else:
                        _validate_directory(registry, source, destination)
                    if not allow_clone_destination:
                        _check_local_rename(registry, destination.root / partial_name, True)
                    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                    source_dir = os.open(source.directory.root, flags)
                    destination_dir = os.open(destination.root, flags)
                    for fd, anchor, label in (
                        (source_dir, source.directory, "source"),
                        (destination_dir, destination, "destination"),
                    ):
                        info = os.fstat(fd)
                        if (info.st_dev, info.st_ino) != (anchor.device, anchor.inode):
                            raise CloneError(f"The {label} directory changed since preview.")
                    relative = PurePosixPath(source.name)
                    manifest, digest, source_info = clone_directory._manifest(source.directory.root, relative)
                    expected_source = (
                        source.device, source.inode, source.mode, source.size, source.mtime_ns, source.ctime_ns
                    )
                    actual_source = (
                        source_info.st_dev, source_info.st_ino, source_info.st_mode, source_info.st_size,
                        source_info.st_mtime_ns, source_info.st_ctime_ns,
                    )
                    if actual_source != expected_source:
                        raise CloneError("The selected directory changed during verification.")
                    source_path = source.directory.root / source.name
                    entries = list(_entries(source_path))
                    source_root_dir = os.open(source.name, flags, dir_fd=source_dir)
                    if _fingerprint(os.fstat(source_root_dir)) != _fingerprint(source_info):
                        raise CloneError("The selected directory changed during verification.")
                    try:
                        os.mkdir(partial_name, 0o700, dir_fd=destination_dir)
                    except FileExistsError as exc:
                        raise CloneError("A partial destination already exists; inspect it before retrying.") from exc
                    partial_created = True
                    partial_dir = os.open(partial_name, flags, dir_fd=destination_dir)

                    directories = sorted(
                        (entry for entry in entries if stat.S_ISDIR(entry[2].st_mode)),
                        key=lambda entry: (len(PurePosixPath(entry[0]).parts), entry[0]),
                    )
                    for name, _, info in directories:
                        parts = PurePosixPath(name).parts
                        source_entry = _open_subdirectory(source_root_dir, parts)
                        try:
                            current = os.fstat(source_entry)
                            if not stat.S_ISDIR(current.st_mode) or _fingerprint(current) != _fingerprint(info):
                                raise CloneError(f"The source directory changed during copying: {name}")
                        finally:
                            os.close(source_entry)
                        parent_fd = _open_subdirectory(partial_dir, parts[:-1])
                        try:
                            os.mkdir(parts[-1], stat.S_IMODE(info.st_mode) & 0o777, dir_fd=parent_fd)
                            os.fsync(parent_fd)
                        finally:
                            os.close(parent_fd)

                    completed = 0
                    for name, _, expected_info in entries:
                        if stat.S_ISDIR(expected_info.st_mode):
                            completed += 1
                            if progress:
                                progress(completed, len(entries))
                            continue
                        parts = PurePosixPath(name).parts
                        source_parent = _open_subdirectory(source_root_dir, parts[:-1])
                        try:
                            target_parent = _open_subdirectory(partial_dir, parts[:-1])
                            try:
                                source_fd = os.open(
                                    parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=source_parent
                                )
                                with os.fdopen(source_fd, "rb") as src:
                                    before = os.fstat(src.fileno())
                                    if not stat.S_ISREG(before.st_mode) or _fingerprint(before) != _fingerprint(
                                        expected_info
                                    ):
                                        raise CloneError(f"The source file changed during copying: {name}")
                                    target_fd = os.open(
                                        parts[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                        stat.S_IMODE(expected_info.st_mode) & 0o777, dir_fd=target_parent,
                                    )
                                    with os.fdopen(target_fd, "wb") as dst:
                                        copied = 0
                                        while block := src.read(1024 * 1024):
                                            dst.write(block)
                                            copied += len(block)
                                        after = os.fstat(src.fileno())
                                        current = os.stat(parts[-1], dir_fd=source_parent, follow_symlinks=False)
                                        if (_fingerprint(after) != _fingerprint(before)
                                                or _fingerprint(current) != _fingerprint(before)
                                                or copied != expected_info.st_size):
                                            raise CloneError(f"The source file changed during copying: {name}")
                                        os.fsync(dst.fileno())
                                    os.fsync(target_parent)
                            finally:
                                os.close(target_parent)
                        finally:
                            os.close(source_parent)
                        completed += 1
                        if progress:
                            progress(completed, len(entries))

                    current_source = clone_directory._validated_manifest(
                        source.directory.root, relative, manifest, digest
                    )
                    if _fingerprint(current_source) != _fingerprint(source_info):
                        raise CloneError("The source directory changed during copying.")
                    target_manifest, target_digest, _ = clone_directory._manifest(
                        destination.root, PurePosixPath(partial_name)
                    )
                    if (target_manifest, target_digest) != (manifest, digest):
                        raise CloneError("The copied directory tree did not match the source.")
                    if (directory_anchor(source.directory.root) != source.directory
                            or directory_anchor(destination.root) != destination):
                        raise CloneError("A directory changed during copying.")
                    os.fsync(partial_dir)
                    partial_info = os.stat(partial_name, dir_fd=destination_dir, follow_symlinks=False)
                    if (partial_info.st_dev, partial_info.st_ino) != (
                        os.fstat(partial_dir).st_dev, os.fstat(partial_dir).st_ino
                    ):
                        raise CloneError("The partial destination changed before publishing.")
                    os.close(partial_dir)
                    partial_dir = -1
                    rename_noreplace(destination_dir, partial_name, source.name)
                    published = True
                    final_info = os.stat(source.name, dir_fd=destination_dir, follow_symlinks=False)
                    if (final_info.st_dev, final_info.st_ino) != (partial_info.st_dev, partial_info.st_ino):
                        raise CloneError("The destination changed while publishing.")
                    os.fsync(destination_dir)
        finally:
            if owned_registry:
                registry.close()
        return destination.root / source.name
    except (OSError, sqlite3.Error, CloneError, RuntimeError) as exc:
        if partial_created:
            outcome = (
                f"The source was retained. A partial or completed directory may remain; check "
                f"{destination.root / partial_name} and {destination.root / source.name}."
            )
        else:
            outcome = "The source was retained; no partial copy was created."
        if published:
            outcome = f"The directory may have been published; check {destination.root / source.name}."
        raise CloneError(f"Cannot copy directory: {exc} {outcome}") from exc
    finally:
        for fd in (source_dir, destination_dir, source_root_dir, partial_dir):
            if fd >= 0:
                os.close(fd)


def copy_local(registry_path: Path, source: RenameAnchor, destination: DirectoryAnchor,
               progress: Callable[[int, int], None] | None = None) -> Path:
    """Copy one non-clone file or directory tree without replacing a destination."""
    if stat.S_ISDIR(source.mode):
        return copy_directory_local(registry_path, source, destination, progress)
    if not clone_queue._SAFE_DIRECTORY_OPERATIONS:
        raise CloneError("Safe local copying requires directory-relative file operations (Linux or WSL).")
    partial_name = f".dsync-local-copy-{uuid.uuid4().hex}.partial"
    partial_created = False
    source_dir = destination_dir = -1
    try:
        registry = CloneRegistry(registry_path)
        try:
            with clone_queue.job_lock(registry):
                clone_copy._schema(registry)
                with registry.conn:
                    registry.conn.execute("BEGIN IMMEDIATE")
                    _validate(registry, source, destination)
                    _check_local_rename(registry, destination.root / partial_name, False)
                    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                    source_dir = os.open(source.directory.root, flags)
                    destination_dir = os.open(destination.root, flags)
                    source_info = os.fstat(source_dir)
                    destination_info = os.fstat(destination_dir)
                    if (source_info.st_dev, source_info.st_ino) != (
                        source.directory.device, source.directory.inode
                    ):
                        raise CloneError("The source directory changed since preview.")
                    if (destination_info.st_dev, destination_info.st_ino) != (
                        destination.device, destination.inode
                    ):
                        raise CloneError("The destination directory changed since preview.")
                    source_fd = os.open(source.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                        dir_fd=source_dir)
                    with os.fdopen(source_fd, "rb") as src:
                        before = os.fstat(src.fileno())
                        expected = (source.device, source.inode, source.mode, source.size,
                                    source.mtime_ns, source.ctime_ns)
                        actual = (before.st_dev, before.st_ino, before.st_mode, before.st_size,
                                  before.st_mtime_ns, before.st_ctime_ns)
                        if actual != expected or not stat.S_ISREG(before.st_mode):
                            raise CloneError("The selected file changed since preview.")
                        partial_fd = os.open(partial_name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                             stat.S_IMODE(source.mode) & 0o777, dir_fd=destination_dir)
                        partial_created = True
                        with os.fdopen(partial_fd, "w+b") as dst:
                            digest = hashlib.sha256()
                            copied = 0
                            while block := src.read(1024 * 1024):
                                dst.write(block)
                                digest.update(block)
                                copied += len(block)
                                if progress:
                                    progress(copied, source.size)

                            def check_source() -> None:
                                current = os.stat(source.name, dir_fd=source_dir, follow_symlinks=False)
                                if (_fingerprint(os.fstat(src.fileno())) != _fingerprint(before)
                                        or _fingerprint(current) != _fingerprint(before) or copied != source.size):
                                    raise CloneError("The source changed during copying.")

                            def verify_progress(done: int, total: int) -> None:
                                check_source()
                                if progress:
                                    progress(done, total)

                            check_source()
                            if (directory_anchor(source.directory.root) != source.directory
                                    or directory_anchor(destination.root) != destination):
                                raise CloneError("A directory changed during copying.")
                            clone_queue._publish_partial(dst, destination_dir, source.name, destination_dir,
                                                         partial_name, source.size, digest.hexdigest(), verify_progress)
                            check_source()
                            if (directory_anchor(source.directory.root) != source.directory
                                    or directory_anchor(destination.root) != destination):
                                raise CloneError("A directory changed during publishing.")
        finally:
            registry.close()
        return destination.root / source.name
    except (OSError, sqlite3.Error, CloneError, RuntimeError) as exc:
        if partial_created:
            outcome = (f"The source was retained. A partial or completed destination may remain; check "
                       f"{destination.root / partial_name} and {destination.root / source.name}.")
        else:
            outcome = "The source was retained; no partial copy was created."
        raise CloneError(f"Cannot copy: {exc} {outcome}") from exc
    finally:
        if source_dir >= 0:
            os.close(source_dir)
        if destination_dir >= 0:
            os.close(destination_dir)


class LocalCopyScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    LocalCopyScreen { align: center middle; }
    LocalCopyScreen #local-copy-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    LocalCopyScreen #local-copy-details-scroll { height: 1fr; }
    LocalCopyScreen #local-copy-status { height: auto; max-height: 6; overflow-y: auto; }
    LocalCopyScreen #local-copy-actions { height: auto; }
    LocalCopyScreen #local-copy-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, source: RenameAnchor, destination: DirectoryAnchor):
        super().__init__()
        self.registry_path, self.source, self.destination = registry_path, source, destination
        self.valid = False
        self.running = False
        self.started = False

    def compose(self) -> ComposeResult:
        with Vertical(id="local-copy-dialog"):
            yield Static("Review local copy")
            with VerticalScroll(id="local-copy-details-scroll"):
                yield Static(
                    "Copies one file or directory tree outside clone sets. The source remains in place, "
                    "no clone job is created, and an existing destination is never overwritten.",
                    id="local-copy-warning",
                )
                yield Static("Loading preview...", id="local-copy-details")
            yield Static("", id="local-copy-status")
            with Horizontal(id="local-copy-actions"):
                yield Button("Copy", id="local-copy-confirm", variant="warning", compact=True, disabled=True)
                yield Button("Cancel", id="local-copy-cancel", compact=True)

    def on_mount(self) -> None:
        self._prepare()

    @work(thread=True, exclusive=True, group="local-copy-preview", exit_on_error=False)
    def _prepare(self) -> None:
        worker = get_current_worker()
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                clone_copy._schema(registry)
                if stat.S_ISDIR(self.source.mode):
                    _validate_directory(registry, self.source, self.destination)
                else:
                    _validate(registry, self.source, self.destination)
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._preview_error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._ready)

    def _preview_error(self, message: str) -> None:
        self.query_one("#local-copy-details", Static).update(Text(message))

    def _ready(self) -> None:
        self.valid = True
        details = (
            f"From: {self.source.directory.root / self.source.name}\n"
            f"To: {self.destination.root / self.source.name}\n"
        )
        if stat.S_ISDIR(self.source.mode):
            details += "The tree was checked for readable directories and regular files."
        else:
            details += f"Size: {self.source.size:,} bytes"
        self.query_one("#local-copy-details", Static).update(Text(details))
        self.query_one("#local-copy-confirm", Button).disabled = False

    @on(Button.Pressed, "#local-copy-confirm")
    def confirm(self) -> None:
        if not self.valid or self.running:
            return
        self.started = self.running = True
        self.query_one("#local-copy-confirm", Button).disabled = True
        self.query_one("#local-copy-cancel", Button).disabled = True
        self.query_one("#local-copy-status", Static).update("Copying and verifying...")
        self.app.run_worker(self._copy, thread=True, exclusive=True, group="local-copy", exit_on_error=False)

    def _copy(self) -> None:
        worker = get_current_worker()
        last_report = 0.0

        def progress(done: int, total: int) -> None:
            nonlocal last_report
            now = time.monotonic()
            if now - last_report >= 1:
                unit = "entries" if stat.S_ISDIR(self.source.mode) else "bytes"
                self.app.call_from_thread(self._status, f"Copying or verifying: {done:,} / {total:,} {unit}")
                last_report = now

        try:
            copy_local(self.registry_path, self.source, self.destination, progress)
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._failed, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, True)

    def _status(self, message: str) -> None:
        self.query_one("#local-copy-status", Static).update(Text(message))

    def _failed(self, message: str) -> None:
        self.running = self.valid = False
        self.query_one("#local-copy-cancel", Button).disabled = False
        self._status(message)

    @on(Button.Pressed, "#local-copy-cancel")
    def action_cancel(self) -> None:
        if not self.running:
            self.dismiss(False)
