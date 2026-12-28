"""Confirmed, verified file copies outside clone sets."""

import hashlib
import os
import sqlite3
import stat
import time
import uuid
from pathlib import Path
from typing import Callable

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Static
from textual.worker import get_current_worker

from . import clone_copy, clone_queue
from .clone_compare import _fingerprint
from .clones import CloneError, CloneRegistry
from .tui_files import DirectoryAnchor, RenameAnchor, _check_local_rename, directory_anchor, rename_anchor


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


def copy_local(registry_path: Path, source: RenameAnchor, destination: DirectoryAnchor,
               progress: Callable[[int, int], None] | None = None) -> Path:
    """Copy one non-clone file, verify it, and publish without replacing a destination."""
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
                    "Copies one regular file outside clone sets. The source remains in place, "
                    "no clone job is created, and an existing destination is never overwritten.",
                    id="local-copy-warning",
                )
                yield Static("Loading preview...", id="local-copy-details")
            yield Static("", id="local-copy-status")
            with Horizontal(id="local-copy-actions"):
                yield Button("Copy", id="local-copy-confirm", variant="warning", compact=True, disabled=True)
                yield Button("Cancel", id="local-copy-cancel", compact=True)

    def on_mount(self) -> None:
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                clone_copy._schema(registry)
                _validate(registry, self.source, self.destination)
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            self.query_one("#local-copy-details", Static).update(Text(str(exc)))
            return
        self.valid = True
        self.query_one("#local-copy-details", Static).update(Text(
            f"From: {self.source.directory.root / self.source.name}\n"
            f"To: {self.destination.root / self.source.name}\nSize: {self.source.size:,} bytes"
        ))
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
                self.app.call_from_thread(self._status, f"Copying or verifying: {done:,} / {total:,} bytes")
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
