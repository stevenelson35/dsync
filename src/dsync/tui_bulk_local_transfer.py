"""Review and transfer marked non-clone entries without overwriting."""

import sqlite3
import stat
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
from .tui_files import DirectoryAnchor, RenameAnchor
from .tui_local_copy import _validate as _validate_copy, _validate_directory, copy_local
from .tui_local_move import _validate as _validate_move, move_local


class BulkTransferStopped(Exception):
    pass


class BulkTransferPaused(Exception):
    pass


def _validate_batch(registry_path: Path, sources: tuple[RenameAnchor, ...], destination: DirectoryAnchor,
                    *, copying: bool = False) -> None:
    if not sources or len({(source.directory, source.name) for source in sources}) != len(sources):
        raise CloneError("Choose distinct entries to copy." if copying else "Choose distinct entries to move.")
    if any(source.directory != sources[0].directory for source in sources):
        raise CloneError("Marked entries must come from the same directory.")
    if copying:
        directory_flags = [stat.S_ISDIR(source.mode) for source in sources]
        if any(directory_flags) and not all(directory_flags):
            raise CloneError("Copy marked requires either files or directories, not a mixture.")
    registry = CloneRegistry(registry_path)
    try:
        with clone_queue.job_lock(registry):
            clone_copy._schema(registry)
            for source in sources:
                try:
                    if copying:
                        if stat.S_ISDIR(source.mode):
                            _validate_directory(registry, source, destination)
                        else:
                            _validate_copy(registry, source, destination)
                    else:
                        _validate_move(registry, source, destination, allow_cross_file=True)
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
        self.current_job: str | None = None
        self.pause_requested = threading.Event()

    @property
    def prefix(self) -> str:
        return f"bulk-local-{self.operation}"

    def compose(self) -> ComposeResult:
        copying = self.operation == "copy"
        copying_directories = copying and bool(self.sources) and all(
            stat.S_ISDIR(source.mode) for source in self.sources
        )
        if self.clone_mode and copying_directories:
            description = (
                "Only the displayed directory trees will be copied into one clone member. Sources remain in place. "
                "Each completed tree queues file and directory propagation jobs for separate confirmation under "
                "Jobs. Symlinks, special files, and .dsync metadata are refused. "
            )
            outcome = (
                "Earlier completed trees remain; a failed directory copy may leave a partial or completed "
                "destination that must be inspected before retrying."
            )
        elif self.clone_mode and copying:
            description = (
                "Only the displayed regular files will be copied into one clone member. Sources remain in place. "
                "Each copy is journaled; other members require separate confirmation under Jobs. "
            )
            outcome = "Earlier copies remain; interrupted copies can be reviewed and resumed under Copies."
        elif self.clone_mode:
            description = (
                "Only the displayed regular files will be moved within one clone member. "
                "Each source move is journaled; other members require separate confirmation under Renames. "
            )
            outcome = "Earlier completed operations remain; interrupted source jobs can be resumed under Renames."
        elif copying_directories:
            description = (
                "Only the displayed directory trees will be copied, outside clone sets. Sources remain in place. "
                "Symlinks, special files, and .dsync metadata are refused. A failed copy may leave a partial or "
                "completed destination. "
            )
            outcome = (
                "Earlier completed operations remain. The batch is not resumable and creates no clone job."
            )
        elif copying:
            description = (
                "Only the displayed regular files will be copied, outside clone sets. Sources remain in place. "
                "A failed copy may leave a partial or completed destination. "
            )
            outcome = "Earlier completed operations remain. The batch is not resumable and creates no clone job."
        elif self.sources and self.sources[0].directory.device != self.destination.device:
            description = (
                "Only the displayed regular files will be moved across filesystems, outside clone sets. "
                "Each source is retained until its destination is verified. Ordinary permission bits and "
                "modification time are preserved when supported; other metadata may not be. "
            )
            outcome = (
                "Earlier moves remain; each file is journaled and interrupted moves can be reviewed under Local moves."
            )
        else:
            description = "Only the displayed entries will be moved, outside clone sets and on the same filesystem. "
            outcome = "Earlier completed operations remain. The batch is not resumable and creates no clone job."
        with Vertical(id=f"{self.prefix}-dialog", classes="bulk-local-dialog"):
            yield Static(Text(f"Review {len(self.sources):,} marked "
                              f"{'clone' if self.clone_mode else 'local'} {self.operation}(s)"))
            with VerticalScroll(id=f"{self.prefix}-details-scroll", classes="bulk-local-details-scroll"):
                yield Static(
                    "Existing destinations are never overwritten. The batch stops at the first error; "
                    + description + outcome
                )
                details = Text()
                for source in self.sources:
                    details.append(f"From: {source.directory.root / source.name}\n"
                                   f"To:   {self.destination.root / source.name}\n\n")
                yield Static(details, id=f"{self.prefix}-details")
            yield Static("Checking all marked entries...", id=f"{self.prefix}-status", classes="bulk-local-status")
            with Horizontal(id=f"{self.prefix}-actions", classes="bulk-local-actions"):
                yield Button(f"{self.operation.capitalize()} marked", id=f"{self.prefix}-confirm", variant="warning",
                             compact=True, disabled=True)
                yield Button("Pause", id=f"{self.prefix}-pause", compact=True, disabled=True)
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
        elif event.button.id == f"{self.prefix}-pause":
            self.pause()

    def confirm(self) -> None:
        if not self.valid or self.running:
            return
        self.started = self.running = True
        self.query_one(f"#{self.prefix}-confirm", Button).disabled = True
        self.query_one(f"#{self.prefix}-cancel", Button).disabled = True
        self.query_one(f"#{self.prefix}-pause", Button).disabled = (
            self.operation != "move" or self.clone_mode or not self.sources
            or self.sources[0].directory.device == self.destination.device
        )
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
                unit = "entries" if current is not None and stat.S_ISDIR(current.mode) else "bytes"
                self.app.call_from_thread(
                    self._status,
                    f"Copying or verifying {len(self.completed) + 1}/{len(self.sources)}: "
                    f"{done:,} / {total:,} {unit}",
                )
                last_report = now

        def checkpoint() -> None:
            if worker.is_cancelled:
                raise BulkTransferStopped()
            if self.pause_requested.is_set():
                raise BulkTransferPaused()

        def report(message: str) -> None:
            nonlocal last_report
            checkpoint()
            now = time.monotonic()
            if not message.startswith("Copying or verifying:") or now - last_report >= 1:
                self.app.call_from_thread(self._status, message)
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
                elif current.directory.device != self.destination.device:
                    checkpoint()
                    registry = CloneRegistry(self.registry_path)
                    try:
                        with clone_queue.job_lock(registry):
                            self.current_job = local_moves.start_move(registry, current, self.destination, checkpoint)
                            local_moves.finish_move(registry, self.current_job, progress=report, checkpoint=checkpoint)
                    finally:
                        registry.close()
                    self.current_job = None
                else:
                    move_local(self.registry_path, current, self.destination)
                self.completed.append(current.name)
        except BulkTransferStopped:
            return
        except BulkTransferPaused:
            if not worker.is_cancelled:
                recovery = (f" Move {self.current_job} is journaled; review it under Local moves."
                            if self.current_job else "")
                self.app.call_from_thread(
                    self._failed,
                    f"Paused after {len(self.completed)}/{len(self.sources)} moves.{recovery}",
                )
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                location = f" at {current.name}" if current is not None else (
                    " before copying any entries" if copying else " before moving any entries"
                )
                self.app.call_from_thread(
                    self._failed, f"{verb} {len(self.completed)}/{len(self.sources)}; stopped{location}: {exc}"
                    + (f" Move {self.current_job} is journaled; review it under Local moves."
                       if self.current_job else "")
                )
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self.dismiss, True)

    def _status(self, message: str) -> None:
        self.query_one(f"#{self.prefix}-status", Static).update(Text(message))

    def _failed(self, message: str) -> None:
        self.running = self.valid = False
        self.query_one(f"#{self.prefix}-pause", Button).disabled = True
        self.query_one(f"#{self.prefix}-cancel", Button).disabled = False
        self._status(message)

    def pause(self) -> None:
        if self.running and not self.query_one(f"#{self.prefix}-pause", Button).disabled:
            self.pause_requested.set()
            self.query_one(f"#{self.prefix}-pause", Button).disabled = True
            self._status("Pause requested; stopping at a safe checkpoint...")

    def action_cancel(self) -> None:
        if not self.running:
            self.dismiss(False)


class BulkLocalMoveScreen(BulkLocalTransferScreen):
    pass


class BulkLocalCopyScreen(BulkLocalTransferScreen):
    operation = "copy"
