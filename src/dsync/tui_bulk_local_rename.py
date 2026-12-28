"""Review and rename marked non-clone entries without overwriting."""

import os
import sqlite3
import stat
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
from .tui_files import RenameAnchor, _check_local_rename, directory_parts, rename_anchor, rename_local


def _validate_batch(registry_path: Path, sources: tuple[RenameAnchor, ...],
                    prefix: str, suffix: str) -> tuple[tuple[RenameAnchor, str], ...]:
    if not sources or len({(source.directory, source.name) for source in sources}) != len(sources):
        raise CloneError("Choose distinct entries to rename.")
    if any(source.directory != sources[0].directory for source in sources):
        raise CloneError("Marked entries must come from the same directory.")
    if not prefix and not suffix:
        raise CloneError("Enter a prefix or suffix.")
    entries = tuple((source, f"{prefix}{source.name}{suffix}") for source in sources)
    if len({name for _, name in entries}) != len(entries):
        raise CloneError("The proposed names are not distinct.")
    registry = CloneRegistry(registry_path)
    try:
        with clone_queue.job_lock(registry):
            clone_copy._schema(registry)
            for source, name in entries:
                try:
                    if len(directory_parts(name)) != 1 or name == source.name:
                        raise CloneError("Enter a valid new name different from the current name.")
                    if rename_anchor(source.directory.root, source.name) != source:
                        raise CloneError("The selected entry changed since preview.")
                    is_directory = stat.S_ISDIR(source.mode)
                    _check_local_rename(registry, source.directory.root / source.name, is_directory)
                    _check_local_rename(registry, source.directory.root / name, is_directory)
                    if os.path.lexists(source.directory.root / name):
                        raise CloneError("Destination already exists; nothing will be overwritten.")
                except (CloneError, OSError) as exc:
                    raise CloneError(f"{source.directory.root / source.name}: {exc}") from exc
    finally:
        registry.close()
    return entries


class BulkLocalRenameScreen(ModalScreen[bool]):
    clone_mode = False
    clone_directory_mode = False
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    BulkLocalRenameScreen { align: center middle; }
    BulkLocalRenameScreen #bulk-local-rename-dialog {
        width: 90%; max-width: 100; height: 85%; max-height: 32;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    BulkLocalRenameScreen #bulk-local-rename-details-scroll { height: 1fr; }
    BulkLocalRenameScreen #bulk-local-rename-status { height: auto; max-height: 5; overflow-y: auto; }
    BulkLocalRenameScreen #bulk-local-rename-actions { height: auto; }
    BulkLocalRenameScreen #bulk-local-rename-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, sources: tuple[RenameAnchor, ...]):
        super().__init__()
        self.registry_path, self.sources = registry_path, sources
        self.entries: tuple[tuple[RenameAnchor, str], ...] | None = None
        self.completed: list[str] = []
        self.running = False
        self.started = False

    def compose(self) -> ComposeResult:
        with Vertical(id="bulk-local-rename-dialog"):
            label = "clone directories" if self.clone_directory_mode else "clone files" if self.clone_mode else "local entries"
            yield Static(Text(f"Rename {len(self.sources):,} marked {label}"))
            yield Input(placeholder="Prefix (optional)", id="bulk-rename-prefix")
            yield Input(placeholder="Suffix, after the complete name (optional)", id="bulk-rename-suffix")
            with VerticalScroll(id="bulk-local-rename-details-scroll"):
                yield Static(
                    "Preview exact names before confirming. Only directories in one clone member are supported. "
                    "Each source rename is journaled; other members require separate confirmation under "
                    "Directory moves. The batch stops at the first error and does not undo earlier renames."
                    if self.clone_directory_mode else
                    "Preview exact names before confirming. Only regular files in one clone member are supported. "
                    "Each source rename is journaled; other members require separate confirmation under Renames. "
                    "The batch stops at the first error and does not undo earlier renames."
                    if self.clone_mode else
                    "Preview exact names before confirming. Files and directories outside clone sets only; "
                    "existing destinations are never overwritten. The batch stops at the first error; "
                    "earlier renames remain. It is not journaled or resumable."
                )
                yield Static("", id="bulk-local-rename-details")
            yield Static("Enter a prefix or suffix, then preview.", id="bulk-local-rename-status")
            with Horizontal(id="bulk-local-rename-actions"):
                yield Button("Preview", id="bulk-local-rename-preview", compact=True)
                yield Button("Rename marked", id="bulk-local-rename-confirm", variant="warning",
                             compact=True, disabled=True)
                yield Button("Cancel", id="bulk-local-rename-cancel", compact=True)

    @on(Input.Changed)
    def changed(self) -> None:
        self.entries = None
        self.query_one("#bulk-local-rename-confirm", Button).disabled = True

    @on(Button.Pressed, "#bulk-local-rename-preview")
    def preview(self) -> None:
        if self.running:
            return
        self.entries = None
        self.query_one("#bulk-local-rename-confirm", Button).disabled = True
        prefix = self.query_one("#bulk-rename-prefix", Input).value
        suffix = self.query_one("#bulk-rename-suffix", Input).value
        self.query_one("#bulk-local-rename-status", Static).update("Checking marked entries...")
        self._prepare(prefix, suffix)

    @work(thread=True, exclusive=True, group="bulk-local-rename-preview", exit_on_error=False)
    def _prepare(self, prefix: str, suffix: str) -> None:
        worker = get_current_worker()
        try:
            entries = _validate_batch(self.registry_path, self.sources, prefix, suffix)
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._preview_error, prefix, suffix, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._ready, prefix, suffix, entries)

    def _matches_input(self, prefix: str, suffix: str) -> bool:
        return (self.query_one("#bulk-rename-prefix", Input).value == prefix
                and self.query_one("#bulk-rename-suffix", Input).value == suffix)

    def _ready(self, prefix: str, suffix: str, entries: tuple[tuple[RenameAnchor, str], ...]) -> None:
        if self.running or not self._matches_input(prefix, suffix):
            return
        self.entries = entries
        details = Text()
        for source, name in entries:
            details.append(f"From: {source.directory.root / source.name}\nTo:   {source.directory.root / name}\n\n")
        self.query_one("#bulk-local-rename-details", Static).update(details)
        self.query_one("#bulk-local-rename-status", Static).update("Ready to rename; confirmation is required.")
        self.query_one("#bulk-local-rename-confirm", Button).disabled = False

    def _preview_error(self, prefix: str, suffix: str, message: str) -> None:
        if self._matches_input(prefix, suffix):
            self.query_one("#bulk-local-rename-status", Static).update(Text(f"Cannot prepare renames: {message}"))

    @on(Button.Pressed, "#bulk-local-rename-confirm")
    def confirm(self) -> None:
        if self.entries is None or self.running:
            return
        self.running = self.started = True
        for selector in ("#bulk-rename-prefix", "#bulk-rename-suffix", "#bulk-local-rename-preview",
                         "#bulk-local-rename-confirm", "#bulk-local-rename-cancel"):
            self.query_one(selector).disabled = True
        self.query_one("#bulk-local-rename-status", Static).update("Rechecking marked entries...")
        self._rename(self.entries, self.query_one("#bulk-rename-prefix", Input).value,
                     self.query_one("#bulk-rename-suffix", Input).value)

    @work(thread=True, exclusive=True, group="bulk-local-rename", exit_on_error=False)
    def _rename(self, entries: tuple[tuple[RenameAnchor, str], ...], prefix: str, suffix: str) -> None:
        worker = get_current_worker()
        current: RenameAnchor | None = None
        try:
            if _validate_batch(self.registry_path, self.sources, prefix, suffix) != entries:
                raise CloneError("The preview changed; review it again.")
            for current, name in entries:
                if worker.is_cancelled:
                    return
                self.app.call_from_thread(
                    self._status, f"Renaming {len(self.completed) + 1}/{len(entries)}: {current.name}"
                )
                rename_local(self.registry_path, current, name)
                self.completed.append(current.name)
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                location = f" at {current.name}" if current is not None else " before renaming any entries"
                self.app.call_from_thread(
                    self._failed, f"Renamed {len(self.completed)}/{len(entries)}; stopped{location}: {exc}"
                )
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, True)

    def _status(self, message: str) -> None:
        self.query_one("#bulk-local-rename-status", Static).update(Text(message))

    def _failed(self, message: str) -> None:
        self.running = False
        self.entries = None
        self.query_one("#bulk-local-rename-cancel", Button).disabled = False
        self._status(message)

    @on(Button.Pressed, "#bulk-local-rename-cancel")
    def action_cancel(self) -> None:
        if not self.running:
            self.dismiss(False)
