"""Confirmed local moves outside clone sets."""

import os
import sqlite3
import stat
import sys
import threading
import time
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Static
from textual.worker import get_current_worker

from . import clone_copy, clone_queue, local_moves
from .clones import CloneError, CloneRegistry
from .safe_fs import rename_noreplace
from .tui_files import DirectoryAnchor, RenameAnchor, _check_local_rename, directory_anchor, rename_anchor


def _validate(registry: CloneRegistry, source: RenameAnchor, destination: DirectoryAnchor, *,
              allow_cross_file: bool = False) -> None:
    if (source.directory.root.resolve(strict=True) != source.directory.root
            or destination.root.resolve(strict=True) != destination.root):
        raise CloneError("Move directories must be canonical paths without symlink aliases.")
    if rename_anchor(source.directory.root, source.name) != source:
        raise CloneError("The selected entry changed since preview.")
    if directory_anchor(destination.root) != destination:
        raise CloneError("The destination directory changed since preview.")
    if (source.directory.device, source.directory.inode) == (destination.device, destination.inode):
        raise CloneError("The source and destination directories are the same.")
    if source.directory.device != destination.device and (not allow_cross_file or not stat.S_ISREG(source.mode)):
        raise CloneError("Local moves across filesystems currently support one regular file at a time.")
    source_path = source.directory.root / source.name
    target_path = destination.root / source.name
    is_directory = stat.S_ISDIR(source.mode)
    if is_directory and destination.root.is_relative_to(source_path):
        raise CloneError("A directory cannot be moved inside itself.")
    _check_local_rename(registry, source_path, is_directory)
    _check_local_rename(registry, target_path, is_directory)
    try:
        target_path.lstat()
    except FileNotFoundError:
        pass
    else:
        raise CloneError("Destination already exists; nothing will be overwritten.")


def move_local(registry_path: Path, source: RenameAnchor, destination: DirectoryAnchor) -> Path:
    """Atomically move an unrelated file or directory without replacing a destination."""
    if (sys.platform != "linux" or not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY")
            or os.open not in os.supports_dir_fd or os.stat not in os.supports_dir_fd):
        raise CloneError("Safe local moves require Linux or WSL.")
    moved = False
    source_fd = destination_fd = -1
    try:
        registry = CloneRegistry(registry_path)
        try:
            with clone_queue.job_lock(registry):
                clone_copy._schema(registry)
                with registry.conn:
                    registry.conn.execute("BEGIN IMMEDIATE")
                    _validate(registry, source, destination)
                    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                    source_fd = os.open(source.directory.root, flags)
                    destination_fd = os.open(destination.root, flags)
                    source_dir = os.fstat(source_fd)
                    destination_dir = os.fstat(destination_fd)
                    if (source_dir.st_dev, source_dir.st_ino) != (source.directory.device, source.directory.inode):
                        raise CloneError("The source directory changed since preview.")
                    if (destination_dir.st_dev, destination_dir.st_ino) != (
                        destination.device, destination.inode
                    ):
                        raise CloneError("The destination directory changed since preview.")
                    info = os.stat(source.name, dir_fd=source_fd, follow_symlinks=False)
                    current = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                    expected = (source.device, source.inode, source.mode, source.size, source.mtime_ns, source.ctime_ns)
                    if current != expected:
                        raise CloneError("The selected entry changed since preview.")
                    rename_noreplace(source_fd, source.name, source.name, destination_fd=destination_fd)
                    moved = True
                    result = os.stat(source.name, dir_fd=destination_fd, follow_symlinks=False)
                    if (result.st_dev, result.st_ino) != (source.device, source.inode):
                        raise CloneError("The moved entry changed during the operation.")
                    os.fsync(source_fd)
                    os.fsync(destination_fd)
                    if (directory_anchor(source.directory.root) != source.directory
                            or directory_anchor(destination.root) != destination):
                        raise CloneError("A directory changed during the operation.")
        finally:
            registry.close()
        return destination.root / source.name
    except (OSError, sqlite3.Error, CloneError, RuntimeError) as exc:
        outcome = "The move may have completed; check both paths." if moved else "No move was performed."
        raise CloneError(f"Cannot move: {exc} {outcome}") from exc
    finally:
        if source_fd >= 0:
            os.close(source_fd)
        if destination_fd >= 0:
            os.close(destination_fd)


class LocalMoveStopped(Exception):
    pass


class LocalMovePaused(Exception):
    pass


class LocalMoveScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    LocalMoveScreen { align: center middle; }
    LocalMoveScreen #local-move-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    LocalMoveScreen #local-move-details-scroll { height: 1fr; }
    LocalMoveScreen #local-move-status { height: auto; max-height: 6; overflow-y: auto; }
    LocalMoveScreen #local-move-actions { height: auto; }
    LocalMoveScreen #local-move-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, source: RenameAnchor, destination: DirectoryAnchor):
        super().__init__()
        self.registry_path, self.source, self.destination = registry_path, source, destination
        self.valid = False
        self.running = False
        self.started = False
        self.move_id: str | None = None
        self.pause_requested = threading.Event()

    def compose(self) -> ComposeResult:
        with Vertical(id="local-move-dialog"):
            yield Static("Review local move")
            with VerticalScroll(id="local-move-details-scroll"):
                yield Static(
                    "This moves one regular file across filesystems by copying and verifying it before "
                    "removing the source. It is journaled and does not overwrite existing destinations. "
                    "Ordinary permission bits and modification time are preserved; other metadata may not be."
                    if self.source.directory.device != self.destination.device else
                    "This moves one file or directory outside clone sets on the same filesystem. "
                    "It creates no clone job and never overwrites an existing destination.",
                    id="local-move-warning",
                )
                yield Static("Loading preview...", id="local-move-details")
            yield Static("", id="local-move-status")
            with Horizontal(id="local-move-actions"):
                yield Button("Move", id="local-move-confirm", variant="warning", compact=True, disabled=True)
                yield Button("Pause", id="local-move-pause", compact=True, disabled=True)
                yield Button("Cancel", id="local-move-cancel", compact=True)

    def on_mount(self) -> None:
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                clone_copy._schema(registry)
                _validate(registry, self.source, self.destination, allow_cross_file=True)
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            self.query_one("#local-move-details", Static).update(Text(str(exc)))
            return
        self.valid = True
        self.query_one("#local-move-details", Static).update(Text(
            f"From: {self.source.directory.root / self.source.name}\n"
            f"To: {self.destination.root / self.source.name}"
        ))
        self.query_one("#local-move-confirm", Button).disabled = False

    @on(Button.Pressed, "#local-move-confirm")
    def confirm(self) -> None:
        if not self.valid or self.running:
            return
        self.started = self.running = True
        self.query_one("#local-move-confirm", Button).disabled = True
        self.query_one("#local-move-cancel", Button).disabled = True
        self.query_one("#local-move-pause", Button).disabled = (
            self.source.directory.device == self.destination.device
        )
        self.query_one("#local-move-status", Static).update("Moving...")
        self._move()

    @work(thread=True, exclusive=True, group="local-move", exit_on_error=False)
    def _move(self) -> None:
        worker = get_current_worker()
        last_report = time.monotonic()

        def checkpoint() -> None:
            if worker.is_cancelled:
                raise LocalMoveStopped()
            if self.pause_requested.is_set():
                raise LocalMovePaused()

        def progress(message: str) -> None:
            nonlocal last_report
            checkpoint()
            now = time.monotonic()
            if not message.startswith("Copying or verifying:") or now - last_report >= 1:
                self.app.call_from_thread(self._status, message)
                last_report = now

        try:
            checkpoint()
            if self.source.directory.device == self.destination.device:
                move_local(self.registry_path, self.source, self.destination)
            else:
                registry = CloneRegistry(self.registry_path)
                try:
                    with clone_queue.job_lock(registry):
                        self.move_id = local_moves.start_move(registry, self.source, self.destination, checkpoint)
                        progress(f"Journaled move {self.move_id}; copying and verifying...")
                        local_moves.finish_move(registry, self.move_id, progress=progress, checkpoint=checkpoint)
                finally:
                    registry.close()
        except LocalMoveStopped:
            return
        except LocalMovePaused:
            if not worker.is_cancelled:
                message = (f"Move {self.move_id} paused; review it under Local moves to resume."
                           if self.move_id else "Stopped before a move job was recorded; no files were moved.")
                self.app.call_from_thread(self._failed, message)
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                recovery = (f" Move {self.move_id} is journaled; review it with "
                            f"`dsync local-move-list` before resuming." if self.move_id else "")
                self.app.call_from_thread(self._failed, str(exc) + recovery)
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, True)

    def _status(self, message: str) -> None:
        self.query_one("#local-move-status", Static).update(Text(message))

    def _failed(self, message: str) -> None:
        self.running = self.valid = False
        self.query_one("#local-move-pause", Button).disabled = True
        self.query_one("#local-move-cancel", Button).disabled = False
        self.query_one("#local-move-status", Static).update(Text(message))

    @on(Button.Pressed, "#local-move-pause")
    def pause(self) -> None:
        if self.running and self.source.directory.device != self.destination.device:
            self.pause_requested.set()
            self.query_one("#local-move-pause", Button).disabled = True
            self.query_one("#local-move-status", Static).update("Pause requested; stopping at a safe checkpoint...")

    @on(Button.Pressed, "#local-move-cancel")
    def action_cancel(self) -> None:
        if not self.running:
            self.dismiss(False)
