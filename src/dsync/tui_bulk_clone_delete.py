"""Review and queue deletion of marked quarantined clone files."""

import sqlite3
import time
import uuid
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Static
from textual.worker import get_current_worker

from . import clone_delete, clone_queue
from .clone_compare import _fingerprint
from .clone_quarantine import original_name
from .clones import CloneError, CloneRegistry
from .tui_clone_rename import CloneRenamePreview, _preview
from .tui_files import RenameAnchor


class QueueStopped(Exception):
    pass


def _preview_all(registry: CloneRegistry, set_name: str, entries: tuple[tuple[RenameAnchor, str], ...]
                 ) -> tuple[tuple[RenameAnchor, CloneRenamePreview], ...]:
    if not entries or len({(source.directory, source.name) for source, _ in entries}) != len(entries):
        raise CloneError("Choose distinct quarantined clone files.")
    if any(source.directory != entries[0][0].directory for source, _ in entries):
        raise CloneError("Marked entries must come from the same directory.")
    originals = [original_name(source.name) for source, _ in entries]
    if any(name is None for name in originals):
        raise CloneError("Only quarantined regular files can be queued for clone deletion.")
    if len(set(originals)) != len(originals):
        raise CloneError("Marked quarantined files refer to the same original name; review them separately.")
    previews = []
    for source, stage in entries:
        try:
            preview = _preview(registry, set_name, source, stage)
            member, root, info = clone_delete.inspect_deletion(registry, set_name, preview.member_number, preview.path)
            if ((member["drive_id"], member["relative_path"]) != preview.member_key
                    or root / preview.path != source.directory.root / source.name
                    or _fingerprint(info) != _fingerprint(preview.info)):
                raise CloneError("The selection or clone member changed; review again.")
        except (CloneError, OSError) as exc:
            raise CloneError(f"{source.directory.root / source.name}: {exc}") from exc
        previews.append((source, preview))
    first = previews[0][1]
    if any(preview.member_key != first.member_key or preview.members != first.members for _, preview in previews):
        raise CloneError("All marked files must be in the same clone member with unchanged mappings.")
    return tuple(previews)


def _same_previews(left: tuple[tuple[RenameAnchor, CloneRenamePreview], ...],
                   right: tuple[tuple[RenameAnchor, CloneRenamePreview], ...]) -> bool:
    return len(left) == len(right) and all(
        old_source == new_source and old_preview == new_preview
        and _fingerprint(old_preview.info) == _fingerprint(new_preview.info)
        for (old_source, old_preview), (new_source, new_preview) in zip(left, right)
    )


class BulkCloneDeleteScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    BulkCloneDeleteScreen { align: center middle; }
    BulkCloneDeleteScreen #bulk-clone-delete-dialog {
        width: 90%; max-width: 100; height: 85%; max-height: 32;
        background: $surface; border: solid $warning; padding: 1 2;
    }
    BulkCloneDeleteScreen #bulk-clone-delete-scroll { height: 1fr; }
    BulkCloneDeleteScreen #bulk-clone-delete-status { height: auto; max-height: 5; overflow-y: auto; }
    BulkCloneDeleteScreen #bulk-clone-delete-actions { height: auto; }
    BulkCloneDeleteScreen #bulk-clone-delete-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, set_name: str, sources: tuple[RenameAnchor, ...]):
        super().__init__()
        self.registry_path, self.set_name = registry_path, set_name
        self.entries = tuple((source, f".dsync-delete-preview-{uuid.uuid4().hex}") for source in sources)
        self.previews: tuple[tuple[RenameAnchor, CloneRenamePreview], ...] = ()
        self.completed: list[str] = []
        self.valid = False
        self.running = False
        self.started = False

    def compose(self) -> ComposeResult:
        with Vertical(id="bulk-clone-delete-dialog"):
            yield Static(Text(f"Queue {len(self.entries):,} quarantined clone file(s)"))
            with VerticalScroll(id="bulk-clone-delete-scroll"):
                yield Static(
                    "Queueing changes no files. Each job includes all clone members; applying permanently deletes "
                    "matching quarantined copies and requires separate confirmation under Deletions. "
                    "The queue stops at the first error; earlier jobs remain."
                )
                yield Static("Loading preview...", id="bulk-clone-delete-details")
            yield Input(placeholder="Type QUEUE", id="bulk-clone-delete-confirmation")
            yield Static("Checking marked files...", id="bulk-clone-delete-status")
            with Horizontal(id="bulk-clone-delete-actions"):
                yield Button("Queue marked", id="bulk-clone-delete-confirm", variant="warning",
                             compact=True, disabled=True)
                yield Button("Cancel", id="bulk-clone-delete-cancel", compact=True)

    def on_mount(self) -> None:
        self._prepare()

    @work(thread=True, exclusive=True, group="bulk-clone-delete-preview", exit_on_error=False)
    def _prepare(self) -> None:
        worker = get_current_worker()
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    previews = _preview_all(registry, self.set_name, self.entries)
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._failed, f"Cannot prepare jobs: {exc}")
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._ready, previews)

    def _ready(self, previews: tuple[tuple[RenameAnchor, CloneRenamePreview], ...]) -> None:
        self.previews = previews
        self.valid = True
        details = Text()
        for source, _ in previews:
            details.append(f"Selected: {source.directory.root / source.name}\n")
        details.append("\nMembers included:\n")
        for drive_id, member_path, root in previews[0][1].members:
            details.append(f"  [{drive_id[:8]}] {root or '(not mapped)'} / {member_path}\n")
        self.query_one("#bulk-clone-delete-details", Static).update(details)
        self._status("Ready to queue; no files will be deleted.")
        self.confirmation_changed()

    @on(Input.Changed, "#bulk-clone-delete-confirmation")
    def confirmation_changed(self) -> None:
        self.query_one("#bulk-clone-delete-confirm", Button).disabled = (
            self.running or not self.valid
            or self.query_one("#bulk-clone-delete-confirmation", Input).value != "QUEUE"
        )

    @on(Button.Pressed, "#bulk-clone-delete-confirm")
    def confirm(self) -> None:
        if (self.running or not self.valid
                or self.query_one("#bulk-clone-delete-confirmation", Input).value != "QUEUE"):
            return
        self.started = self.running = True
        for selector in ("#bulk-clone-delete-confirmation", "#bulk-clone-delete-confirm", "#bulk-clone-delete-cancel"):
            self.query_one(selector).disabled = True
        self._status("Rechecking marked files...")
        self._queue()

    @work(thread=True, exclusive=True, group="bulk-clone-delete", exit_on_error=False)
    def _queue(self) -> None:
        worker = get_current_worker()
        current: RenameAnchor | None = None
        last_report = time.monotonic()

        def checkpoint() -> None:
            nonlocal last_report
            if worker.is_cancelled:
                raise QueueStopped()
            now = time.monotonic()
            if now - last_report >= 5:
                self.app.call_from_thread(self._status, "Still verifying the current file...")
                last_report = now

        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    if not _same_previews(self.previews, _preview_all(registry, self.set_name, self.entries)):
                        raise CloneError("The selection or clone members changed; review again.")
                    for current, preview in self.previews:
                        checkpoint()
                        self.app.call_from_thread(
                            self._status, f"Queueing {len(self.completed) + 1}/{len(self.entries)}: {current.name}"
                        )
                        clone_delete.queue_deletion(
                            registry, self.set_name, preview.member_number, preview.path, checkpoint,
                            expected_member=preview.member_key, expected_stat=preview.info,
                            expected_members=preview.members,
                        )
                        self.completed.append(current.name)
            finally:
                registry.close()
        except QueueStopped:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                location = f" at {current.name}" if current is not None else " before queueing any files"
                self.app.call_from_thread(
                    self._failed, f"Queued {len(self.completed)}/{len(self.entries)}; stopped{location}: {exc}"
                )
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, True)

    def _status(self, message: str) -> None:
        self.query_one("#bulk-clone-delete-status", Static).update(Text(message))

    def _failed(self, message: str) -> None:
        self.running = self.valid = False
        self.query_one("#bulk-clone-delete-cancel", Button).disabled = False
        self._status(message)

    @on(Button.Pressed, "#bulk-clone-delete-cancel")
    def action_cancel(self) -> None:
        if not self.running:
            self.dismiss(False)
