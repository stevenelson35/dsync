"""Confirmed permanent deletion outside clone sets."""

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
from textual.widgets import Button, Input, Static
from textual.worker import get_current_worker

from . import clone_copy, clone_queue, clone_rename
from .clone_compare import _fingerprint
from .clones import CloneError, CloneRegistry
from .safe_fs import rename_noreplace
from .tui_files import RenameAnchor, _check_local_rename, directory_anchor, directory_parts, rename_anchor


def _validate(registry: CloneRegistry, anchor: RenameAnchor, staging_name: str) -> None:
    if len(directory_parts(staging_name)) != 1 or staging_name == anchor.name:
        raise CloneError("The staging name must be a different single entry name.")
    if anchor.directory.root.resolve(strict=True) != anchor.directory.root:
        raise CloneError("The directory must be a canonical path without symlink aliases.")
    if rename_anchor(anchor.directory.root, anchor.name) != anchor:
        raise CloneError("The selected entry changed since preview.")
    is_directory = stat.S_ISDIR(anchor.mode)
    if not (is_directory or stat.S_ISREG(anchor.mode)):
        raise CloneError("Only regular files and empty directories can be deleted.")
    _check_local_rename(registry, anchor.directory.root / anchor.name, is_directory)
    _check_local_rename(registry, anchor.directory.root / staging_name, is_directory)
    if len(os.fsencode(staging_name)) > os.pathconf(anchor.directory.root, "PC_NAME_MAX"):
        raise CloneError("The filename is too long to stage safely for deletion.")
    try:
        (anchor.directory.root / staging_name).lstat()
    except FileNotFoundError:
        pass
    else:
        raise CloneError("The staging name already exists; nothing will be overwritten.")


def _empty_directory(parent_fd: int, name: str, expected: RenameAnchor) -> None:
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    try:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != (expected.device, expected.inode):
            raise CloneError("The selected directory changed during deletion.")
        with os.scandir(fd) as entries:
            if next(entries, None) is not None:
                raise CloneError("Only empty directories can be deleted.")
    finally:
        os.close(fd)


def delete_local(registry_path: Path, anchor: RenameAnchor, staging_name: str,
                 progress: Callable[[], None] | None = None) -> None:
    """Stage and permanently delete one verified non-clone file or empty directory."""
    if (not clone_queue._SAFE_DIRECTORY_OPERATIONS or os.unlink not in os.supports_dir_fd
            or os.rmdir not in os.supports_dir_fd):
        raise CloneError("Safe local deletion requires directory-relative file operations (Linux or WSL).")
    staged = attempted = False
    fd = -1
    try:
        registry = CloneRegistry(registry_path)
        try:
            with clone_queue.job_lock(registry):
                clone_copy._schema(registry)
                with registry.conn:
                    registry.conn.execute("BEGIN IMMEDIATE")
                    _validate(registry, anchor, staging_name)
                    fd = os.open(anchor.directory.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    parent = os.fstat(fd)
                    if (parent.st_dev, parent.st_ino) != (anchor.directory.device, anchor.directory.inode):
                        raise CloneError("The containing directory changed since preview.")
                    is_directory = stat.S_ISDIR(anchor.mode)
                    before = os.stat(anchor.name, dir_fd=fd, follow_symlinks=False)
                    actual = (before.st_dev, before.st_ino, before.st_mode, before.st_size,
                              before.st_mtime_ns, before.st_ctime_ns)
                    expected = (anchor.device, anchor.inode, anchor.mode, anchor.size,
                                anchor.mtime_ns, anchor.ctime_ns)
                    if actual != expected:
                        raise CloneError("The selected entry changed since preview.")
                    digest = None
                    if is_directory:
                        _empty_directory(fd, anchor.name, anchor)
                    else:
                        verified, digest = clone_rename._hash_at(fd, anchor.name, progress)
                        if _fingerprint(verified) != _fingerprint(before):
                            raise CloneError("The selected file changed during verification.")
                    if directory_anchor(anchor.directory.root) != anchor.directory:
                        raise CloneError("The containing directory changed during verification.")
                    current = os.stat(anchor.name, dir_fd=fd, follow_symlinks=False)
                    if _fingerprint(current) != _fingerprint(before):
                        raise CloneError("The selected entry changed before staging.")
                    rename_noreplace(fd, anchor.name, staging_name)
                    staged = True
                    os.fsync(fd)
                    current = os.stat(staging_name, dir_fd=fd, follow_symlinks=False)
                    if (current.st_dev, current.st_ino) != (anchor.device, anchor.inode):
                        raise CloneError("The staged entry changed during deletion.")
                    if is_directory:
                        _empty_directory(fd, staging_name, anchor)
                    else:
                        verified, actual_digest = clone_rename._hash_at(fd, staging_name, progress)
                        if ((verified.st_dev, verified.st_ino) != (anchor.device, anchor.inode)
                                or verified.st_size != anchor.size or actual_digest != digest):
                            raise CloneError("The staged file changed; it was not deleted.")
                        current = os.stat(staging_name, dir_fd=fd, follow_symlinks=False)
                        if _fingerprint(current) != _fingerprint(verified):
                            raise CloneError("The staged file changed before deletion.")
                    if directory_anchor(anchor.directory.root) != anchor.directory:
                        raise CloneError("The containing directory changed during deletion.")
                    attempted = True
                    if is_directory:
                        os.rmdir(staging_name, dir_fd=fd)
                    else:
                        os.unlink(staging_name, dir_fd=fd)
                    os.fsync(fd)
                    if directory_anchor(anchor.directory.root) != anchor.directory:
                        raise CloneError("The containing directory changed during deletion.")
        finally:
            registry.close()
    except (OSError, sqlite3.Error, CloneError, RuntimeError) as exc:
        if attempted:
            outcome = "Deletion may have completed; check the staged path."
        elif staged:
            outcome = "No deletion was attempted; the entry may be under the staged name."
        else:
            outcome = "No entry was staged or deleted."
        raise CloneError(
            f"Cannot delete: {exc} {outcome} Original: {anchor.directory.root / anchor.name}; "
            f"staged: {anchor.directory.root / staging_name}"
        ) from exc
    finally:
        if fd >= 0:
            os.close(fd)


class LocalDeleteScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    LocalDeleteScreen { align: center middle; }
    LocalDeleteScreen #local-delete-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $error; padding: 1 2;
    }
    LocalDeleteScreen #local-delete-details-scroll { height: 1fr; }
    LocalDeleteScreen #local-delete-status { height: auto; max-height: 5; overflow-y: auto; }
    LocalDeleteScreen #local-delete-actions { height: auto; }
    LocalDeleteScreen #local-delete-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, anchor: RenameAnchor):
        super().__init__()
        self.registry_path, self.anchor = registry_path, anchor
        self.staging_name = f".dsync-local-delete-{uuid.uuid4().hex}--{anchor.name}"
        self.valid = False
        self.running = False
        self.started = False

    def compose(self) -> ComposeResult:
        with Vertical(id="local-delete-dialog"):
            yield Static("Permanently delete local entry")
            with VerticalScroll(id="local-delete-details-scroll"):
                yield Static(
                    "IRREVERSIBLE: This deletes only the selected local file or empty directory. "
                    "There is no recycle bin or undo; no clone job is created.",
                    id="local-delete-warning",
                )
                yield Static("Loading preview...", id="local-delete-details")
            yield Static("Type DELETE to confirm:")
            yield Input(placeholder="DELETE", id="local-delete-confirmation")
            yield Static("", id="local-delete-status")
            with Horizontal(id="local-delete-actions"):
                yield Button("Permanently delete", id="local-delete-confirm",
                             variant="error", compact=True, disabled=True)
                yield Button("Cancel", id="local-delete-cancel", compact=True)

    def on_mount(self) -> None:
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                clone_copy._schema(registry)
                _validate(registry, self.anchor, self.staging_name)
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            self.query_one("#local-delete-details", Static).update(Text(str(exc)))
            return
        self.valid = True
        self.query_one("#local-delete-details", Static).update(Text(
            f"Selected: {self.anchor.directory.root / self.anchor.name}\n"
            f"Temporary staging name: {self.anchor.directory.root / self.staging_name}\n"
            "If interrupted, check both names before retrying."
        ))

    @on(Input.Changed, "#local-delete-confirmation")
    def confirmation_changed(self) -> None:
        self.query_one("#local-delete-confirm", Button).disabled = (
            self.running or not self.valid or self.query_one("#local-delete-confirmation", Input).value != "DELETE"
        )

    @on(Button.Pressed, "#local-delete-confirm")
    def confirm(self) -> None:
        if (self.running or not self.valid
                or self.query_one("#local-delete-confirmation", Input).value != "DELETE"):
            return
        self.started = self.running = True
        for selector in ("#local-delete-confirmation", "#local-delete-confirm", "#local-delete-cancel"):
            self.query_one(selector).disabled = True
        self.query_one("#local-delete-status", Static).update("Verifying before deletion...")
        self.app.run_worker(self._delete, thread=True, exclusive=True, group="local-delete", exit_on_error=False)

    def _delete(self) -> None:
        worker = get_current_worker()
        last_report = time.monotonic()

        def progress() -> None:
            nonlocal last_report
            now = time.monotonic()
            if now - last_report >= 5:
                self.app.call_from_thread(self._status, "Still verifying the file...")
                last_report = now

        try:
            delete_local(self.registry_path, self.anchor, self.staging_name, progress)
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._failed, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, True)

    def _status(self, message: str) -> None:
        self.query_one("#local-delete-status", Static).update(Text(message))

    def _failed(self, message: str) -> None:
        self.running = self.valid = False
        self.query_one("#local-delete-cancel", Button).disabled = False
        self._status(message)

    @on(Button.Pressed, "#local-delete-cancel")
    def action_cancel(self) -> None:
        if not self.running:
            self.dismiss(False)
