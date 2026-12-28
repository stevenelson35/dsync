"""Preview and queue permanent clone-directory deletion from the browser."""

import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Static
from textual.worker import get_current_worker

from . import clone_directory_delete, clone_queue
from .clone_compare import _fingerprint
from .clones import CloneError, CloneRegistry
from .tui_clone_directory import _source_member
from .tui_files import RenameAnchor


@dataclass(frozen=True)
class DirectoryDeletionPreview:
    member_number: int
    member_key: tuple[str, str]
    members: tuple[tuple[str, str, str | None], ...]
    path: str
    manifest: str
    digest: str
    info: os.stat_result = field(compare=False)
    description: str = ""


def _preview(registry: CloneRegistry, set_name: str, anchor: RenameAnchor,
             checkpoint: Callable[[], None] | None = None) -> DirectoryDeletionPreview:
    number, member, path = _source_member(registry, set_name, anchor)
    members = registry.members(set_name)
    selected, root, info, manifest, digest = clone_directory_delete.inspect_directory_deletion(
        registry, set_name, number, path, checkpoint
    )
    key = (member["drive_id"], member["relative_path"])
    if key != (selected["drive_id"], selected["relative_path"]) or root / path != anchor.directory.root / anchor.name:
        raise CloneError("Clone membership or mappings changed; review again.")
    expected = (anchor.device, anchor.inode, anchor.mode, anchor.size, anchor.mtime_ns, anchor.ctime_ns)
    actual = (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if expected != actual:
        raise CloneError("The selected directory changed since it was selected.")
    snapshot = tuple((item["drive_id"], item["relative_path"], item["root"]) for item in members)
    if snapshot != tuple((item["drive_id"], item["relative_path"], item["root"])
                         for item in registry.members(set_name)):
        raise CloneError("Clone membership or mappings changed during verification; review again.")
    records = [json.loads(line) for line in manifest.splitlines() if line]
    files = [record for record in records if record[0] == "file"]
    size = sum(record[2] for record in files)
    file_label = "file" if len(files) == 1 else "files"
    targets = [
        f"  {item['drive_name']} [{item['drive_id'][:8]}]: "
        f"{item['root'] or '(not mapped)'} / {item['relative_path']}"
        for item in members
    ]
    description = (
        f"Clone set: {set_name}\nSelected: {root / path}\n"
        f"{len(files):,} {file_label}; {size:,} file bytes; tree SHA-256 {digest}\n\n"
        "The quarantined tree will be queued on all members without changing files. "
        "Applying the job from Deletions permanently removes only exact matching trees and "
        "requires separate confirmation.\n\nMembers:\n" + "\n".join(targets)
    )
    return DirectoryDeletionPreview(number, key, snapshot, path, manifest, digest, info, description)


class DirectoryDeletionCancelled(Exception):
    pass


class DirectoryDeletionPaused(Exception):
    pass


class CloneDirectoryDeleteScreen(ModalScreen[str | None]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    CloneDirectoryDeleteScreen { align: center middle; }
    CloneDirectoryDeleteScreen #directory-delete-dialog {
        width: 90%; max-width: 100; height: 85%; max-height: 32;
        background: $surface; border: solid $error; padding: 1 2;
    }
    CloneDirectoryDeleteScreen #directory-delete-details { height: 1fr; }
    CloneDirectoryDeleteScreen #directory-delete-status { height: auto; max-height: 5; overflow-y: auto; }
    CloneDirectoryDeleteScreen #directory-delete-actions { height: auto; }
    CloneDirectoryDeleteScreen #directory-delete-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, set_name: str, anchor: RenameAnchor):
        super().__init__()
        self.registry_path, self.set_name, self.anchor = registry_path, set_name, anchor
        self.preview: DirectoryDeletionPreview | None = None
        self.running = False
        self.pause_requested = threading.Event()

    def compose(self) -> ComposeResult:
        with Vertical(id="directory-delete-dialog"):
            yield Static("Queue permanent clone-directory deletion")
            with VerticalScroll(id="directory-delete-details"):
                yield Static("Verifying the selected tree...", id="directory-delete-preview")
            yield Static("Type QUEUE to record the job. No files are deleted while queueing.")
            yield Input(placeholder="Type QUEUE", id="directory-delete-confirmation")
            yield Static("", id="directory-delete-status")
            with Horizontal(id="directory-delete-actions"):
                yield Button("Queue deletion", id="directory-delete-confirm", variant="error",
                             compact=True, disabled=True)
                yield Button("Pause", id="directory-delete-pause", compact=True, disabled=True)
                yield Button("Cancel", id="directory-delete-cancel", compact=True)

    def on_mount(self) -> None:
        self._prepare()

    @work(thread=True, exclusive=True, group="directory-delete-preview", exit_on_error=False)
    def _prepare(self) -> None:
        worker = get_current_worker()

        def checkpoint() -> None:
            if worker.is_cancelled:
                raise DirectoryDeletionCancelled()

        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    preview = _preview(registry, self.set_name, self.anchor, checkpoint)
            finally:
                registry.close()
        except DirectoryDeletionCancelled:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._failed, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._ready, preview)

    def _ready(self, preview: DirectoryDeletionPreview) -> None:
        self.preview = preview
        self.query_one("#directory-delete-preview", Static).update(Text(preview.description))
        self._update_confirmation()

    @on(Input.Changed, "#directory-delete-confirmation")
    def confirmation_changed(self) -> None:
        self._update_confirmation()

    def _update_confirmation(self) -> None:
        self.query_one("#directory-delete-confirm", Button).disabled = (
            self.running or self.preview is None
            or self.query_one("#directory-delete-confirmation", Input).value != "QUEUE"
        )

    @on(Button.Pressed, "#directory-delete-confirm")
    def confirm(self) -> None:
        if self.running or self.preview is None or self.query_one(
            "#directory-delete-confirmation", Input
        ).value != "QUEUE":
            return
        self.running = True
        self.query_one("#directory-delete-confirm", Button).disabled = True
        self.query_one("#directory-delete-cancel", Button).disabled = True
        self.query_one("#directory-delete-pause", Button).disabled = False
        self.query_one("#directory-delete-status", Static).update("Rechecking the tree before queueing...")
        self._queue(self.preview)

    @work(thread=True, exclusive=True, group="directory-delete-queue", exit_on_error=False)
    def _queue(self, preview: DirectoryDeletionPreview) -> None:
        worker = get_current_worker()
        last_report = time.monotonic()

        def checkpoint() -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise DirectoryDeletionCancelled()
            if self.pause_requested.is_set():
                raise DirectoryDeletionPaused()
            now = time.monotonic()
            if now - last_report >= 5:
                self.app.call_from_thread(
                    self._status, "Still verifying the tree; no files have been changed..."
                )
                last_report = now

        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    fresh = _preview(registry, self.set_name, self.anchor, checkpoint)
                    if fresh != preview or _fingerprint(fresh.info) != _fingerprint(preview.info):
                        raise CloneError("The tree or clone members changed; review again.")
                    deletion_id = clone_directory_delete.queue_directory_deletion(
                        registry, self.set_name, preview.member_number, preview.path, checkpoint,
                        expected_member=preview.member_key, expected_stat=preview.info,
                        expected_manifest=preview.manifest, expected_digest=preview.digest,
                        expected_members=preview.members,
                    )
            finally:
                registry.close()
        except DirectoryDeletionCancelled:
            return
        except DirectoryDeletionPaused:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._failed, "Paused; no deletion job was queued.")
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._failed, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, deletion_id)

    def _status(self, message: str) -> None:
        self.query_one("#directory-delete-status", Static).update(Text(message))

    def _failed(self, message: str) -> None:
        self.running = False
        self.preview = None
        self.query_one("#directory-delete-confirm", Button).disabled = True
        self.query_one("#directory-delete-pause", Button).disabled = True
        self.query_one("#directory-delete-cancel", Button).disabled = False
        self._status(message)

    @on(Button.Pressed, "#directory-delete-pause")
    def pause(self) -> None:
        if self.running and not self.query_one("#directory-delete-pause", Button).disabled:
            self.pause_requested.set()
            self.query_one("#directory-delete-pause", Button).disabled = True
            self._status("Pause requested; stopping at a safe checkpoint...")

    @on(Button.Pressed, "#directory-delete-cancel")
    def action_cancel(self) -> None:
        if not self.running:
            self.dismiss(None)
