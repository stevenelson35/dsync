"""Review, pause, and resume journaled local file moves."""

import sqlite3
import threading
import time
from pathlib import Path
from typing import Literal

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Footer, Header, Input, OptionList, Static
from textual.widgets.option_list import Option
from textual.worker import get_current_worker

from . import clone_queue, local_moves
from .clones import CloneError, CloneRegistry


MoveAction = Literal["resume", "cancel", "reconcile"]


def _describe(move: sqlite3.Row) -> Text:
    source, destination = Path(move["source_dir"]), Path(move["destination_dir"])
    staged, ready, partial = local_moves._names(move["id"])
    return Text(
        f"Move {move['id']} ({move['status']})\n"
        f"Source: {source / move['name']}\nStaged source: {source / staged}\n"
        f"Destination: {destination / move['name']}\nStaged destination: {destination / ready}\n"
        f"Partial: {destination / partial}\n{move['size']:,} bytes; SHA-256 {move['digest']}"
    )


class ConfirmLocalMoveJobScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ConfirmLocalMoveJobScreen { align: center middle; }
    ConfirmLocalMoveJobScreen #local-move-job-confirm-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $warning; padding: 1 2;
    }
    ConfirmLocalMoveJobScreen #local-move-job-confirm-details { height: 1fr; }
    ConfirmLocalMoveJobScreen #local-move-job-confirm-actions { height: auto; }
    ConfirmLocalMoveJobScreen #local-move-job-confirm-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, move: sqlite3.Row, action: MoveAction):
        super().__init__()
        self.move, self.operation = move, action

    def compose(self) -> ComposeResult:
        verb = {"resume": "MOVE", "cancel": "CANCEL", "reconcile": "RECONCILE"}[self.operation]
        with Vertical(id="local-move-job-confirm-dialog"):
            yield Static(Text(f"Review local move: {self.operation}"))
            with VerticalScroll(id="local-move-job-confirm-details"):
                yield Static(_describe(self.move))
                if self.operation == "resume":
                    yield Static(
                        "Resuming may remove the original source after verifying the destination. "
                        "No existing destination will be overwritten."
                    )
                elif self.operation == "cancel":
                    yield Static(
                        "The original source must still exist and be verified. Any partial, staged destination, "
                        "or published destination is retained."
                    )
                else:
                    yield Static(
                        "A missing staged source may have been removed or moved elsewhere. Inspect both source "
                        "names and the destination. This records your resolution, not proof of removal."
                    )
            yield Input(placeholder=f"Type {verb}", id="local-move-job-confirmation")
            with Horizontal(id="local-move-job-confirm-actions"):
                yield Button("Confirm", id="local-move-job-confirm", compact=True, variant="warning", disabled=True)
                yield Button("Cancel", id="local-move-job-confirm-cancel", compact=True)

    @on(Input.Changed, "#local-move-job-confirmation")
    def changed(self) -> None:
        verb = {"resume": "MOVE", "cancel": "CANCEL", "reconcile": "RECONCILE"}[self.operation]
        self.query_one("#local-move-job-confirm", Button).disabled = (
            self.query_one("#local-move-job-confirmation", Input).value != verb
        )

    @on(Button.Pressed, "#local-move-job-confirm")
    def confirm(self) -> None:
        if not self.query_one("#local-move-job-confirm", Button).disabled:
            self.dismiss(True)

    @on(Button.Pressed, "#local-move-job-confirm-cancel")
    def action_cancel(self) -> None:
        self.dismiss(False)


class LocalMoveStopped(Exception):
    pass


class LocalMovePaused(Exception):
    pass


class LocalMoveJobsScreen(Screen):
    BINDINGS = [("escape", "back", "Dashboard")]
    DEFAULT_CSS = """
    LocalMoveJobsScreen #local-move-jobs-columns { height: 1fr; }
    LocalMoveJobsScreen #local-move-list-column, LocalMoveJobsScreen #local-move-detail-column {
        width: 1fr; border: solid $primary; padding: 0 1;
    }
    LocalMoveJobsScreen #local-move-list, LocalMoveJobsScreen #local-move-detail-scroll { height: 1fr; }
    LocalMoveJobsScreen #local-move-job-status { height: auto; max-height: 6; overflow-y: auto; }
    LocalMoveJobsScreen .local-move-job-actions { height: auto; }
    LocalMoveJobsScreen .local-move-job-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path):
        super().__init__()
        self.registry_path = registry_path
        self.jobs: list[sqlite3.Row] = []
        self.preview: sqlite3.Row | None = None
        self.selected_id: str | None = None
        self.running = False
        self.pause_requested = threading.Event()

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("Journaled local file moves")
        with Horizontal(id="local-move-jobs-columns"):
            with Vertical(id="local-move-list-column"):
                yield Static("Select a move")
                yield OptionList(id="local-move-list", markup=False)
            with Vertical(id="local-move-detail-column"):
                with VerticalScroll(id="local-move-detail-scroll"):
                    yield Static("", id="local-move-job-details")
                yield Static("", id="local-move-job-status")
                with Horizontal(classes="local-move-job-actions"):
                    yield Button("Resume...", id="local-move-job-resume", compact=True, disabled=True)
                    yield Button("Cancel job...", id="local-move-job-cancel", compact=True, disabled=True)
                    yield Button("Pause", id="local-move-job-pause", compact=True, disabled=True)
                with Horizontal(classes="local-move-job-actions"):
                    yield Button("Reconcile...", id="local-move-job-reconcile", compact=True, disabled=True)
                    yield Button("Refresh", id="local-move-job-refresh", compact=True)
                    yield Button("Back", id="local-move-job-back", compact=True)
        yield Footer()

    def on_mount(self) -> None:
        self.load_jobs()

    def load_jobs(self) -> None:
        self.preview = None
        self.jobs = []
        for selector in ("#local-move-job-resume", "#local-move-job-cancel", "#local-move-job-reconcile"):
            self.query_one(selector, Button).disabled = True
        self.query_one("#local-move-list", OptionList).clear_options()
        self.query_one("#local-move-job-details", Static).update("Loading local moves...")
        self._load()

    @work(thread=True, exclusive=True, group="local-move-jobs-load", exit_on_error=False)
    def _load(self) -> None:
        worker = get_current_worker()
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                jobs = local_moves.moves(registry)
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._show_jobs, jobs)

    def _show_jobs(self, jobs: list[sqlite3.Row]) -> None:
        self.jobs = jobs
        options = self.query_one("#local-move-list", OptionList)
        options.add_options([Option(Text(f"{job['name']} ({job['status']}) [{job['id'][:8]}]")) for job in jobs])
        if jobs:
            index = next((i for i, job in enumerate(jobs) if job["id"] == self.selected_id), 0)
            options.highlighted = index
            self._show_preview(jobs[index])
        else:
            self.selected_id = None
            self.query_one("#local-move-job-details", Static).update("No local file moves.")

    @on(OptionList.OptionHighlighted, "#local-move-list")
    def select_job(self, event: OptionList.OptionHighlighted) -> None:
        if not self.running and event.option_index < len(self.jobs):
            self._show_preview(self.jobs[event.option_index])

    def _show_preview(self, move: sqlite3.Row) -> None:
        self.selected_id = move["id"]
        self.preview = move
        self.query_one("#local-move-job-details", Static).update(_describe(move))
        pending = move["status"] not in ("completed", "cancelled")
        self.query_one("#local-move-job-resume", Button).disabled = not pending
        self.query_one("#local-move-job-cancel", Button).disabled = not pending or move["status"] == "staged"
        self.query_one("#local-move-job-reconcile", Button).disabled = move["status"] != "staged"

    @on(Button.Pressed, "#local-move-job-resume")
    def resume(self) -> None:
        self._confirm("resume")

    @on(Button.Pressed, "#local-move-job-cancel")
    def cancel_job(self) -> None:
        self._confirm("cancel")

    @on(Button.Pressed, "#local-move-job-reconcile")
    def reconcile(self) -> None:
        self._confirm("reconcile")

    def _confirm(self, action: MoveAction) -> None:
        preview = self.preview
        if self.running or preview is None:
            return

        def confirmed(accept: bool | None) -> None:
            if accept:
                self.running = True
                self.pause_requested.clear()
                for selector in ("#local-move-list", "#local-move-job-resume", "#local-move-job-cancel",
                                 "#local-move-job-reconcile", "#local-move-job-refresh", "#local-move-job-back"):
                    self.query_one(selector).disabled = True
                self.query_one("#local-move-job-pause", Button).disabled = action != "resume"
                self._status("Working...")
                self._run(preview, action)

        self.app.push_screen(ConfirmLocalMoveJobScreen(preview, action), confirmed)

    @work(thread=True, exclusive=True, group="local-move-jobs-run", exit_on_error=False)
    def _run(self, preview: sqlite3.Row, action: MoveAction) -> None:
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
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    current = local_moves.describe_move(registry, preview["id"])
                    if tuple(current) != tuple(preview):
                        raise CloneError("Move changed since preview; refresh and review again.")
                    if action == "resume":
                        local_moves.finish_move(registry, preview["id"], progress=progress, checkpoint=checkpoint)
                        result = "Move completed."
                    elif action == "cancel":
                        local_moves.cancel_move(registry, preview["id"])
                        result = "Move cancelled; no files were removed."
                    else:
                        local_moves.reconcile_move(registry, preview["id"])
                        result = "Move recorded as resolved; no files were removed."
            finally:
                registry.close()
        except LocalMoveStopped:
            return
        except LocalMovePaused:
            result = "Paused. Review both locations; resuming requires confirmation."
        except (CloneError, sqlite3.Error, OSError) as exc:
            result = f"Could not complete local move: {exc}"
        if not worker.is_cancelled:
            self.app.call_from_thread(self._finished, result)

    def _status(self, message: str) -> None:
        self.query_one("#local-move-job-status", Static).update(Text(message))

    def _finished(self, message: str) -> None:
        self.running = False
        self.query_one("#local-move-job-pause", Button).disabled = True
        for selector in ("#local-move-list", "#local-move-job-refresh", "#local-move-job-back"):
            self.query_one(selector).disabled = False
        self._status(message)
        self.load_jobs()

    def _error(self, message: str) -> None:
        self.preview = None
        self.query_one("#local-move-job-details", Static).update(Text(f"Cannot load local moves: {message}"))

    @on(Button.Pressed, "#local-move-job-pause")
    def pause(self) -> None:
        if self.running:
            self.pause_requested.set()
            self.query_one("#local-move-job-pause", Button).disabled = True
            self._status("Pause requested; stopping at a safe checkpoint...")

    @on(Button.Pressed, "#local-move-job-refresh")
    def refresh_jobs(self) -> None:
        if not self.running:
            self.load_jobs()

    @on(Button.Pressed, "#local-move-job-back")
    def action_back(self) -> None:
        if not self.running:
            self.dismiss(None)
