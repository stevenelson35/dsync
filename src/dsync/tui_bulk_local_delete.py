"""Confirmed permanent deletion of marked entries outside clone sets."""

import os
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

from . import clone_copy, clone_queue
from .clones import CloneError, CloneRegistry
from .tui_files import RenameAnchor
from .tui_local_delete import _validate, delete_local


def _validate_batch(registry_path: Path, entries: tuple[tuple[RenameAnchor, str], ...]
                    ) -> tuple[tuple[str, str] | None, ...]:
    if not entries or len({(anchor.directory, anchor.name) for anchor, _ in entries}) != len(entries):
        raise CloneError("Choose distinct entries to delete.")
    if any(anchor.directory != entries[0][0].directory for anchor, _ in entries):
        raise CloneError("Marked entries must come from the same directory.")
    if len({stage for _, stage in entries}) != len(entries):
        raise CloneError("Staging names must be distinct.")
    if (not clone_queue._SAFE_DIRECTORY_OPERATIONS or os.unlink not in os.supports_dir_fd
            or os.rmdir not in os.supports_dir_fd):
        raise CloneError("Safe local deletion requires directory-relative file operations (Linux or WSL).")
    registry = CloneRegistry(registry_path)
    try:
        with clone_queue.job_lock(registry):
            clone_copy._schema(registry)
            previews = []
            for anchor, stage in entries:
                try:
                    previews.append(_validate(registry, anchor, stage))
                except (CloneError, OSError, RuntimeError) as exc:
                    raise CloneError(f"{anchor.directory.root / anchor.name}: {exc}") from exc
            return tuple(previews)
    finally:
        registry.close()


class BulkLocalDeleteScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    BulkLocalDeleteScreen { align: center middle; }
    BulkLocalDeleteScreen #bulk-local-delete-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $error; padding: 1 2;
    }
    BulkLocalDeleteScreen #bulk-local-delete-details-scroll { height: 1fr; }
    BulkLocalDeleteScreen #bulk-local-delete-status { height: auto; max-height: 5; overflow-y: auto; }
    BulkLocalDeleteScreen #bulk-local-delete-actions { height: auto; }
    BulkLocalDeleteScreen #bulk-local-delete-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, sources: tuple[RenameAnchor, ...]):
        super().__init__()
        self.registry_path = registry_path
        self.entries = tuple((source, f".dsync-local-delete-{uuid.uuid4().hex}--{source.name}") for source in sources)
        self.completed: list[str] = []
        self.valid = False
        self.running = False
        self.started = False
        self.previews: tuple[tuple[str, str] | None, ...] = ()

    def compose(self) -> ComposeResult:
        with Vertical(id="bulk-local-delete-dialog"):
            yield Static(Text(f"Permanently delete {len(self.entries):,} marked local entry/entries"))
            with VerticalScroll(id="bulk-local-delete-details-scroll"):
                yield Static(
                    "IRREVERSIBLE: These local files and directory trees are permanently deleted. "
                    "There is no recycle bin, undo, clone job, or batch resume. "
                    "The batch stops at the first error; earlier deletions remain. "
                    "After interruption or failure, inspect each original and staging path; a staged tree "
                    "may be only partly deleted."
                )
                details = Text()
                for anchor, stage in self.entries:
                    details.append(f"Selected: {anchor.directory.root / anchor.name}\n"
                                   f"Staging:  {anchor.directory.root / stage}\n\n")
                yield Static(details, id="bulk-local-delete-details")
            yield Static("Type DELETE to confirm:")
            yield Input(placeholder="DELETE", id="bulk-local-delete-confirmation")
            yield Static("Checking all marked entries...", id="bulk-local-delete-status")
            with Horizontal(id="bulk-local-delete-actions"):
                yield Button("Permanently delete", id="bulk-local-delete-confirm",
                             variant="error", compact=True, disabled=True)
                yield Button("Cancel", id="bulk-local-delete-cancel", compact=True)

    def on_mount(self) -> None:
        self._prepare()

    @work(thread=True, exclusive=True, group="bulk-local-delete-preview", exit_on_error=False)
    def _prepare(self) -> None:
        worker = get_current_worker()
        try:
            previews = _validate_batch(self.registry_path, self.entries)
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._preview_error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._ready, previews)

    def _ready(self, previews: tuple[tuple[str, str] | None, ...]) -> None:
        self.valid = True
        self.previews = previews
        self._status("Ready to delete; confirmation is required.")
        self.confirmation_changed()

    def _preview_error(self, message: str) -> None:
        self._status(f"Cannot prepare deletions: {message}")

    @on(Input.Changed, "#bulk-local-delete-confirmation")
    def confirmation_changed(self) -> None:
        self.query_one("#bulk-local-delete-confirm", Button).disabled = (
            self.running or not self.valid
            or self.query_one("#bulk-local-delete-confirmation", Input).value != "DELETE"
        )

    @on(Button.Pressed, "#bulk-local-delete-confirm")
    def confirm(self) -> None:
        if (self.running or not self.valid
                or self.query_one("#bulk-local-delete-confirmation", Input).value != "DELETE"):
            return
        self.started = self.running = True
        for selector in ("#bulk-local-delete-confirmation", "#bulk-local-delete-confirm", "#bulk-local-delete-cancel"):
            self.query_one(selector).disabled = True
        self._status("Rechecking all marked entries...")
        self.app.run_worker(self._delete, thread=True, exclusive=True, group="bulk-local-delete", exit_on_error=False)

    def _delete(self) -> None:
        worker = get_current_worker()
        current: RenameAnchor | None = None
        last_report = time.monotonic()

        def progress() -> None:
            nonlocal last_report
            now = time.monotonic()
            if now - last_report >= 5:
                self.app.call_from_thread(
                    self._status, f"Still verifying entry {len(self.completed) + 1}/{len(self.entries)}..."
                )
                last_report = now

        try:
            if _validate_batch(self.registry_path, self.entries) != self.previews:
                raise CloneError("A selected directory tree changed since preview; review the batch again.")
            for (current, stage), preview in zip(self.entries, self.previews):
                if worker.is_cancelled:
                    return
                self.app.call_from_thread(
                    self._status, f"Deleting {len(self.completed) + 1}/{len(self.entries)}: {current.name}"
                )
                if preview is None:
                    delete_local(self.registry_path, current, stage, progress)
                else:
                    delete_local(
                        self.registry_path, current, stage, progress, expected_manifest=preview
                    )
                self.completed.append(current.name)
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                location = f" at {current.name}" if current is not None else " before deleting any entries"
                self.app.call_from_thread(
                    self._failed, f"Deleted {len(self.completed)}/{len(self.entries)}; stopped{location}: {exc}"
                )
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, True)

    def _status(self, message: str) -> None:
        self.query_one("#bulk-local-delete-status", Static).update(Text(message))

    def _failed(self, message: str) -> None:
        self.running = self.valid = False
        self.query_one("#bulk-local-delete-cancel", Button).disabled = False
        self._status(message)

    @on(Button.Pressed, "#bulk-local-delete-cancel")
    def action_cancel(self) -> None:
        if not self.running:
            self.dismiss(False)
