"""Review and move marked non-clone entries without overwriting."""

import sqlite3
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
from .tui_local_move import _validate, move_local


def _validate_batch(registry_path: Path, sources: tuple[RenameAnchor, ...], destination: DirectoryAnchor) -> None:
    if not sources or len({(source.directory, source.name) for source in sources}) != len(sources):
        raise CloneError("Choose distinct entries to move.")
    if any(source.directory != sources[0].directory for source in sources):
        raise CloneError("Marked entries must come from the same directory.")
    registry = CloneRegistry(registry_path)
    try:
        with clone_queue.job_lock(registry):
            clone_copy._schema(registry)
            for source in sources:
                try:
                    _validate(registry, source, destination)
                except (CloneError, OSError) as exc:
                    raise CloneError(f"{source.directory.root / source.name}: {exc}") from exc
    finally:
        registry.close()


class BulkLocalMoveScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    BulkLocalMoveScreen { align: center middle; }
    BulkLocalMoveScreen #bulk-local-move-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    BulkLocalMoveScreen #bulk-local-move-details-scroll { height: 1fr; }
    BulkLocalMoveScreen #bulk-local-move-status { height: auto; max-height: 6; overflow-y: auto; }
    BulkLocalMoveScreen #bulk-local-move-actions { height: auto; }
    BulkLocalMoveScreen #bulk-local-move-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, sources: tuple[RenameAnchor, ...], destination: DirectoryAnchor):
        super().__init__()
        self.registry_path, self.sources, self.destination = registry_path, sources, destination
        self.completed: list[str] = []
        self.valid = False
        self.running = False
        self.started = False

    def compose(self) -> ComposeResult:
        with Vertical(id="bulk-local-move-dialog"):
            yield Static(Text(f"Review {len(self.sources):,} marked local move(s)"))
            with VerticalScroll(id="bulk-local-move-details-scroll"):
                yield Static(
                    "Only the displayed entries will be moved, outside clone sets and on the same filesystem. "
                    "Existing destinations are never overwritten. The batch stops at the first error; "
                    "earlier moves remain. The batch is not resumable and creates no clone job."
                )
                details = Text()
                for source in self.sources:
                    details.append(f"From: {source.directory.root / source.name}\n"
                                   f"To:   {self.destination.root / source.name}\n\n")
                yield Static(details, id="bulk-local-move-details")
            yield Static("Checking all marked entries...", id="bulk-local-move-status")
            with Horizontal(id="bulk-local-move-actions"):
                yield Button("Move marked", id="bulk-local-move-confirm", variant="warning",
                             compact=True, disabled=True)
                yield Button("Cancel", id="bulk-local-move-cancel", compact=True)

    def on_mount(self) -> None:
        self._prepare()

    @work(thread=True, exclusive=True, group="bulk-local-move-preview", exit_on_error=False)
    def _prepare(self) -> None:
        worker = get_current_worker()
        try:
            _validate_batch(self.registry_path, self.sources, self.destination)
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._preview_error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._ready)

    def _ready(self) -> None:
        self.valid = True
        self.query_one("#bulk-local-move-status", Static).update("Ready to move; confirmation is required.")
        self.query_one("#bulk-local-move-confirm", Button).disabled = False

    def _preview_error(self, message: str) -> None:
        self.query_one("#bulk-local-move-status", Static).update(Text(f"Cannot prepare moves: {message}"))

    @on(Button.Pressed, "#bulk-local-move-confirm")
    def confirm(self) -> None:
        if not self.valid or self.running:
            return
        self.started = self.running = True
        self.query_one("#bulk-local-move-confirm", Button).disabled = True
        self.query_one("#bulk-local-move-cancel", Button).disabled = True
        self.query_one("#bulk-local-move-status", Static).update("Rechecking all marked entries...")
        self.app.run_worker(self._move, thread=True, exclusive=True, group="bulk-local-move", exit_on_error=False)

    def _move(self) -> None:
        worker = get_current_worker()
        current: RenameAnchor | None = None
        try:
            _validate_batch(self.registry_path, self.sources, self.destination)
            for current in self.sources:
                if worker.is_cancelled:
                    return
                self.app.call_from_thread(
                    self._status, f"Moving {len(self.completed) + 1}/{len(self.sources)}: {current.name}"
                )
                move_local(self.registry_path, current, self.destination)
                self.completed.append(current.name)
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                location = f" at {current.name}" if current is not None else " before moving any entries"
                self.app.call_from_thread(
                    self._failed, f"Moved {len(self.completed)}/{len(self.sources)}; stopped{location}: {exc}"
                )
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, True)

    def _status(self, message: str) -> None:
        self.query_one("#bulk-local-move-status", Static).update(Text(message))

    def _failed(self, message: str) -> None:
        self.running = self.valid = False
        self.query_one("#bulk-local-move-cancel", Button).disabled = False
        self._status(message)

    @on(Button.Pressed, "#bulk-local-move-cancel")
    def action_cancel(self) -> None:
        if not self.running:
            self.dismiss(False)
