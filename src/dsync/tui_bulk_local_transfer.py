"""Review and transfer marked non-clone entries without overwriting."""

import sqlite3
import time
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Static
from textual.worker import get_current_worker

from . import clone_copy, clone_queue
from .clones import CloneError, CloneRegistry
from .tui_files import DirectoryAnchor, RenameAnchor
from .tui_local_copy import _validate as _validate_copy, copy_local
from .tui_local_move import _validate as _validate_move, move_local


def _validate_batch(registry_path: Path, sources: tuple[RenameAnchor, ...], destination: DirectoryAnchor,
                    *, copying: bool = False) -> None:
    if not sources or len({(source.directory, source.name) for source in sources}) != len(sources):
        raise CloneError("Choose distinct entries to copy." if copying else "Choose distinct entries to move.")
    if any(source.directory != sources[0].directory for source in sources):
        raise CloneError("Marked entries must come from the same directory.")
    registry = CloneRegistry(registry_path)
    try:
        with clone_queue.job_lock(registry):
            clone_copy._schema(registry)
            for source in sources:
                try:
                    (_validate_copy if copying else _validate_move)(registry, source, destination)
                except (CloneError, OSError) as exc:
                    raise CloneError(f"{source.directory.root / source.name}: {exc}") from exc
    finally:
        registry.close()


class BulkLocalTransferScreen(ModalScreen[bool]):
    operation = "move"
    clone_mode = False
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    BulkLocalMoveScreen, BulkLocalCopyScreen { align: center middle; }
    BulkLocalMoveScreen .bulk-local-dialog, BulkLocalCopyScreen .bulk-local-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    BulkLocalMoveScreen .bulk-local-details-scroll, BulkLocalCopyScreen .bulk-local-details-scroll { height: 1fr; }
    BulkLocalMoveScreen .bulk-local-status, BulkLocalCopyScreen .bulk-local-status {
        height: auto; max-height: 6; overflow-y: auto;
    }
    BulkLocalMoveScreen .bulk-local-actions, BulkLocalCopyScreen .bulk-local-actions { height: auto; }
    BulkLocalMoveScreen .bulk-local-actions Button, BulkLocalCopyScreen .bulk-local-actions Button {
        min-width: 1; margin-right: 1;
    }
    """

    def __init__(self, registry_path: Path, sources: tuple[RenameAnchor, ...], destination: DirectoryAnchor):
        super().__init__()
        self.registry_path, self.sources, self.destination = registry_path, sources, destination
        self.completed: list[str] = []
        self.valid = False
        self.running = False
        self.started = False

    @property
    def prefix(self) -> str:
        return f"bulk-local-{self.operation}"

    def compose(self) -> ComposeResult:
        copying = self.operation == "copy"
        with Vertical(id=f"{self.prefix}-dialog", classes="bulk-local-dialog"):
            yield Static(Text(f"Review {len(self.sources):,} marked "
                              f"{'clone' if self.clone_mode else 'local'} {self.operation}(s)"))
            with VerticalScroll(id=f"{self.prefix}-details-scroll", classes="bulk-local-details-scroll"):
                yield Static((
                    "Only the displayed regular files will be moved within one clone member on the same filesystem. "
                    "Each source move is journaled; other members require separate confirmation under Renames. "
                    if self.clone_mode else
                    "Only the displayed regular files will be copied, outside clone sets. Sources remain in place. "
                    "A failed copy may leave a partial or completed destination. "
                    if copying else
                    "Only the displayed entries will be moved, outside clone sets and on the same filesystem. "
                ) + (
                    "Existing destinations are never overwritten. The batch stops at the first error; "
                    + ("earlier completed operations remain; interrupted source jobs can be resumed under Renames."
                       if self.clone_mode else
                       "earlier completed operations remain. The batch is not resumable and creates no clone job.")
                ))
                details = Text()
                for source in self.sources:
                    details.append(f"From: {source.directory.root / source.name}\n"
                                   f"To:   {self.destination.root / source.name}\n\n")
                yield Static(details, id=f"{self.prefix}-details")
            yield Static("Checking all marked entries...", id=f"{self.prefix}-status", classes="bulk-local-status")
            with Horizontal(id=f"{self.prefix}-actions", classes="bulk-local-actions"):
                yield Button(f"{self.operation.capitalize()} marked", id=f"{self.prefix}-confirm", variant="warning",
                             compact=True, disabled=True)
                yield Button("Cancel", id=f"{self.prefix}-cancel", compact=True)

    def on_mount(self) -> None:
        self._prepare()

    @work(thread=True, exclusive=True, group="bulk-local-transfer-preview", exit_on_error=False)
    def _prepare(self) -> None:
        worker = get_current_worker()
        try:
            _validate_batch(self.registry_path, self.sources, self.destination, copying=self.operation == "copy")
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._preview_error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._ready)

    def _ready(self) -> None:
        self.valid = True
        self.query_one(f"#{self.prefix}-status", Static).update(
            f"Ready to {self.operation}; confirmation is required."
        )
        self.query_one(f"#{self.prefix}-confirm", Button).disabled = False

    def _preview_error(self, message: str) -> None:
        operations = "copies" if self.operation == "copy" else "moves"
        self.query_one(f"#{self.prefix}-status", Static).update(Text(f"Cannot prepare {operations}: {message}"))

    @on(Button.Pressed, ".bulk-local-actions Button")
    def pressed(self, event: Button.Pressed) -> None:
        if event.button.id == f"{self.prefix}-cancel":
            self.action_cancel()
        elif event.button.id == f"{self.prefix}-confirm":
            self.confirm()

    def confirm(self) -> None:
        if not self.valid or self.running:
            return
        self.started = self.running = True
        self.query_one(f"#{self.prefix}-confirm", Button).disabled = True
        self.query_one(f"#{self.prefix}-cancel", Button).disabled = True
        self.query_one(f"#{self.prefix}-status", Static).update("Rechecking all marked entries...")
        self.app.run_worker(self._transfer, thread=True, exclusive=True, group=self.prefix, exit_on_error=False)

    def _transfer(self) -> None:
        worker = get_current_worker()
        current: RenameAnchor | None = None
        copying = self.operation == "copy"
        verb = "Copied" if copying else "Moved"
        last_report = 0.0

        def progress(done: int, total: int) -> None:
            nonlocal last_report
            now = time.monotonic()
            if now - last_report >= 1:
                self.app.call_from_thread(
                    self._status, f"Copying or verifying {len(self.completed) + 1}/{len(self.sources)}: "
                    f"{done:,} / {total:,} bytes"
                )
                last_report = now

        try:
            _validate_batch(self.registry_path, self.sources, self.destination, copying=copying)
            for current in self.sources:
                if worker.is_cancelled:
                    return
                self.app.call_from_thread(
                    self._status, f"{'Copying' if copying else 'Moving'} "
                    f"{len(self.completed) + 1}/{len(self.sources)}: {current.name}"
                )
                if copying:
                    copy_local(self.registry_path, current, self.destination, progress)
                else:
                    move_local(self.registry_path, current, self.destination)
                self.completed.append(current.name)
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                location = f" at {current.name}" if current is not None else (
                    " before copying any entries" if copying else " before moving any entries"
                )
                self.app.call_from_thread(
                    self._failed, f"{verb} {len(self.completed)}/{len(self.sources)}; stopped{location}: {exc}"
                )
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, True)

    def _status(self, message: str) -> None:
        self.query_one(f"#{self.prefix}-status", Static).update(Text(message))

    def _failed(self, message: str) -> None:
        self.running = self.valid = False
        self.query_one(f"#{self.prefix}-cancel", Button).disabled = False
        self._status(message)

    def action_cancel(self) -> None:
        if not self.running:
            self.dismiss(False)


class BulkLocalMoveScreen(BulkLocalTransferScreen):
    pass


class BulkLocalCopyScreen(BulkLocalTransferScreen):
    operation = "copy"
