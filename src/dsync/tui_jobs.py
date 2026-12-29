"""Review and explicitly apply queued clone propagation jobs."""

import sqlite3
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Footer, Header, OptionList, Static
from textual.widgets.option_list import Option
from textual.worker import get_current_worker

from . import clone_queue
from .clones import CloneError, CloneRegistry


@dataclass(frozen=True)
class JobSummary:
    job_id: str
    path: str
    kind: str
    pending: int
    targets: int
    cancelled: bool


@dataclass(frozen=True)
class JobTarget:
    target_id: str
    drive_id: str
    name: str
    member_path: str
    root: str | None
    status: str


@dataclass(frozen=True)
class JobPreview:
    job_id: str
    set_id: str
    set_name: str
    path: str
    kind: str
    size: int
    digest: str
    source_drive: str
    source_name: str
    source_member: str
    source_root: str | None
    targets: tuple[JobTarget, ...]
    cancelled: bool


def _preview(registry: CloneRegistry, job_id: str) -> JobPreview:
    job = clone_queue.describe_job(registry, job_id)
    source = clone_queue._member(registry, job["set_id"], job["source_drive"], job["source_member"])
    targets = tuple(
        JobTarget(row["id"], row["drive_id"], row["drive_name"], row["member_path"],
                  row["root"], row["status"])
        for row in clone_queue.targets(registry, job["id"])
    )
    expected = registry.conn.execute(
        "SELECT COUNT(*) FROM clone_job_targets WHERE job_id=?", (job["id"],)
    ).fetchone()[0]
    if len(targets) != expected:
        raise CloneError("A queued target is no longer in the clone set; review the job before applying.")
    return JobPreview(job["id"], job["set_id"], job["name"], job["path"], job["kind"], job["size"], job["digest"],
                      job["source_drive"], job["source_name"], job["source_member"], source["root"], targets,
                      bool(job["cancelled"]))


def _describe(preview: JobPreview, *, pending_only: bool = False) -> Text:
    operation = f"{preview.kind.capitalize()}: {preview.set_name} / {preview.path}\n"
    if preview.kind == "file":
        operation += f"Size: {preview.size:,} bytes\nSHA-256: {preview.digest}\n"
    result = Text(
        f"Job {preview.job_id}\n"
        f"Status: {'cancelled' if preview.cancelled else 'active'}\n"
        f"{operation}"
        f"Source: {preview.source_name} [{preview.source_drive[:8]}]\n"
        f"  {preview.source_root or '(not mapped)'} / {preview.source_member}\n\n"
        f"{'Pending targets' if pending_only else 'Targets'}:\n"
    )
    for target in preview.targets:
        if pending_only and target.status != "pending":
            continue
        result.append(f"  {target.name} [{target.drive_id[:8]}]: {target.status}\n"
                      f"    {target.root or '(not mapped)'} / {target.member_path}\n")
    return result


class ConfirmApplyScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ConfirmApplyScreen { align: center middle; }
    ConfirmApplyScreen #apply-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    ConfirmApplyScreen #apply-preview { height: 1fr; }
    ConfirmApplyScreen #apply-actions { height: auto; }
    ConfirmApplyScreen #apply-actions Button { margin-right: 1; }
    """

    def __init__(self, preview: JobPreview):
        super().__init__()
        self.preview = preview

    def compose(self) -> ComposeResult:
        with Vertical(id="apply-dialog"):
            yield Static("Review pending targets before applying")
            with VerticalScroll(id="apply-preview"):
                yield Static(_describe(self.preview, pending_only=True))
                yield Static(
                    "Apply to available targets? Different files will not be overwritten; "
                    "directory paths must not be symlinks or files. "
                    "Offline targets remain pending."
                )
            with Horizontal(id="apply-actions"):
                yield Button("Copy", id="confirm-apply", variant="warning")
                yield Button("Cancel", id="cancel-apply")

    @on(Button.Pressed, "#confirm-apply")
    def confirm(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#cancel-apply")
    def action_cancel(self) -> None:
        self.dismiss(False)


class ConfirmBulkApplyScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ConfirmBulkApplyScreen { align: center middle; }
    ConfirmBulkApplyScreen #bulk-apply-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    ConfirmBulkApplyScreen #bulk-apply-preview { height: 1fr; }
    ConfirmBulkApplyScreen #bulk-apply-actions { height: auto; }
    ConfirmBulkApplyScreen #bulk-apply-actions Button { margin-right: 1; }
    """

    def __init__(self, previews: tuple[JobPreview, ...]):
        super().__init__()
        self.previews = previews

    def compose(self) -> ComposeResult:
        with Vertical(id="bulk-apply-dialog"):
            yield Static(Text(f"Review {len(self.previews):,} pending job(s) before applying"))
            with VerticalScroll(id="bulk-apply-preview"):
                yield Static(
                    "Only the jobs shown below will be applied. Different files are not overwritten; "
                    "directory paths must not be symlinks or files. "
                    "Offline targets remain pending. The batch stops at the first error; earlier copies remain."
                )
                details = Text()
                for preview in self.previews:
                    details.append_text(_describe(preview, pending_only=True))
                    details.append("\n")
                yield Static(details, id="bulk-apply-details")
            with Horizontal(id="bulk-apply-actions"):
                yield Button("Copy jobs", id="confirm-bulk-apply", variant="warning")
                yield Button("Cancel", id="cancel-bulk-apply")

    @on(Button.Pressed, "#confirm-bulk-apply")
    def confirm(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#cancel-bulk-apply")
    def action_cancel(self) -> None:
        self.dismiss(False)


class ConfirmCancelJobScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ConfirmCancelJobScreen { align: center middle; }
    ConfirmCancelJobScreen #cancel-job-dialog {
        width: 90%; max-width: 100; height: 80%; max-height: 28;
        background: $surface; border: solid $primary; padding: 1 2;
    }
    ConfirmCancelJobScreen #cancel-job-preview { height: 1fr; }
    ConfirmCancelJobScreen #cancel-job-actions { height: auto; }
    ConfirmCancelJobScreen #cancel-job-actions Button { margin-right: 1; }
    """

    def __init__(self, preview: JobPreview):
        super().__init__()
        self.preview = preview

    def compose(self) -> ComposeResult:
        with Vertical(id="cancel-job-dialog"):
            yield Static("Review propagation job cancellation")
            with VerticalScroll(id="cancel-job-preview"):
                yield Static(
                    "Cancel all remaining targets? Completed copies and created directories remain. "
                    "Other computers are unchanged until they import a new cancellation snapshot."
                )
                yield Static(_describe(self.preview))
            with Horizontal(id="cancel-job-actions"):
                yield Button("Cancel job", id="confirm-cancel-job", variant="warning")
                yield Button("Keep job", id="keep-job")

    @on(Button.Pressed, "#confirm-cancel-job")
    def confirm(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#keep-job")
    def action_cancel(self) -> None:
        self.dismiss(False)


class JobCancelled(Exception):
    pass


class JobsScreen(Screen):
    BINDINGS = [("escape", "back", "Dashboard")]
    DEFAULT_CSS = """
    JobsScreen #jobs-title { height: 1; text-style: bold; }
    JobsScreen #jobs-columns { height: 1fr; }
    JobsScreen #jobs-column, JobsScreen #job-details-column {
        width: 1fr; border: solid $primary; padding: 0 1;
    }
    JobsScreen #jobs-list, JobsScreen #job-details-scroll { height: 1fr; }
    JobsScreen #job-status { height: auto; max-height: 7; overflow-y: auto; }
    JobsScreen #job-actions, JobsScreen #job-bulk-actions { height: auto; }
    JobsScreen #job-actions Button, JobsScreen #job-bulk-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path, set_name: str):
        super().__init__()
        self.registry_path = registry_path
        self.set_name = set_name
        self.jobs: list[JobSummary] = []
        self.preview: JobPreview | None = None
        self.selected_id: str | None = None
        self.applying = False

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(Text(f"Queued jobs: {self.set_name}"), id="jobs-title")
        with Horizontal(id="jobs-columns"):
            with Vertical(id="jobs-column"):
                yield Static("Select a job")
                yield OptionList(id="jobs-list", markup=False)
            with Vertical(id="job-details-column"):
                yield Static("Job details")
                with VerticalScroll(id="job-details-scroll"):
                    yield Static("", id="job-details")
                yield Static("", id="job-status")
                with Horizontal(id="job-actions"):
                    yield Button("Apply", id="job-apply", compact=True, disabled=True)
                    yield Button("Refresh", id="job-refresh", compact=True)
                    yield Button("Back", id="job-back", compact=True)
                with Horizontal(id="job-bulk-actions"):
                    yield Button("Apply pending jobs", id="job-apply-pending", compact=True, disabled=True)
                    yield Button("Cancel job", id="job-cancel", compact=True, disabled=True)
        yield Footer()

    def on_mount(self) -> None:
        self.load_jobs()

    def load_jobs(self) -> None:
        self.preview = None
        self.jobs = []
        self.query_one("#job-apply", Button).disabled = True
        self.query_one("#job-apply-pending", Button).disabled = True
        self.query_one("#job-cancel", Button).disabled = True
        self.query_one("#jobs-list", OptionList).clear_options()
        self.query_one("#job-details", Static).update("Loading jobs...")
        self._read_jobs()

    @work(thread=True, exclusive=True, group="jobs", exit_on_error=False)
    def _read_jobs(self) -> None:
        worker = get_current_worker()
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                clone_set = registry.get_set(self.set_name)
                jobs = [JobSummary(row["id"], row["path"], row["kind"], row["pending"],
                                   row["targets"], bool(row["cancelled"]))
                        for row in clone_queue.jobs(registry) if row["name"] == self.set_name]
                count = registry.conn.execute(
                    "SELECT COUNT(*) FROM clone_jobs WHERE set_id=?", (clone_set["id"],)
                ).fetchone()[0]
                if count != len(jobs):
                    raise CloneError("Some jobs have missing source members or targets; review the registry.")
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._show_jobs, jobs)

    def _show_jobs(self, jobs: list[JobSummary]) -> None:
        self.jobs = jobs
        self.query_one("#job-apply-pending", Button).disabled = not any(item.pending for item in jobs)
        options = self.query_one("#jobs-list", OptionList)
        options.add_options([
            Option(Text(f"{item.kind.capitalize()}: {item.path}  "
                        f"({'cancelled' if item.cancelled else f'{item.pending}/{item.targets} pending'}) "
                        f"[{item.job_id[:8]}]"))
            for item in jobs
        ])
        if jobs:
            index = next((i for i, job in enumerate(jobs) if job.job_id == self.selected_id), 0)
            options.highlighted = index
            self.load_preview(jobs[index].job_id)
        else:
            self.selected_id = None
            self.query_one("#job-details", Static).update("No jobs in this clone set.")

    @on(OptionList.OptionHighlighted, "#jobs-list")
    def select_job(self, event: OptionList.OptionHighlighted) -> None:
        if not self.applying and event.option_index < len(self.jobs):
            job_id = self.jobs[event.option_index].job_id
            if self.selected_id != job_id:
                self._status("")
            self.load_preview(job_id)

    def load_preview(self, job_id: str) -> None:
        self.selected_id = job_id
        self.preview = None
        self.query_one("#job-apply", Button).disabled = True
        self.query_one("#job-cancel", Button).disabled = True
        self.query_one("#job-details", Static).update("Loading job details...")
        self._read_preview(job_id)

    @work(thread=True, exclusive=True, group="job-preview", exit_on_error=False)
    def _read_preview(self, job_id: str) -> None:
        worker = get_current_worker()
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                preview = _preview(registry, job_id)
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._error, str(exc))
            return
        if not worker.is_cancelled:
            self.app.call_from_thread(self._show_preview, preview)

    def _show_preview(self, preview: JobPreview) -> None:
        if self.selected_id != preview.job_id or self.applying:
            return
        self.preview = preview
        self.query_one("#job-details", Static).update(_describe(preview))
        self.query_one("#job-apply", Button).disabled = not any(
            target.status == "pending" for target in preview.targets
        )
        self.query_one("#job-cancel", Button).disabled = not any(
            target.status == "pending" for target in preview.targets
        )

    @on(Button.Pressed, "#job-apply")
    def apply(self) -> None:
        preview = self.preview
        if self.applying or preview is None or not any(t.status == "pending" for t in preview.targets):
            return

        def confirmed(accept: bool) -> None:
            if accept:
                self.applying = True
                for selector in ("#jobs-list", "#job-apply", "#job-cancel", "#job-apply-pending",
                                 "#job-refresh", "#job-back"):
                    self.query_one(selector).disabled = True
                self._status("Preparing to apply...")
                self._apply(preview)

        self.app.push_screen(ConfirmApplyScreen(preview), confirmed)

    @on(Button.Pressed, "#job-apply-pending")
    def apply_pending(self) -> None:
        if self.applying or not any(job.pending for job in self.jobs):
            return
        self.applying = True
        for selector in ("#jobs-list", "#job-apply", "#job-cancel", "#job-apply-pending",
                         "#job-refresh", "#job-back"):
            self.query_one(selector).disabled = True
        self._status("Preparing pending jobs for review...")
        self._prepare_bulk()

    @on(Button.Pressed, "#job-cancel")
    def cancel_job(self) -> None:
        preview = self.preview
        if self.applying or preview is None or not any(t.status == "pending" for t in preview.targets):
            return

        def confirmed(accept: bool) -> None:
            if accept:
                self.applying = True
                for selector in ("#jobs-list", "#job-apply", "#job-cancel", "#job-apply-pending",
                                 "#job-refresh", "#job-back"):
                    self.query_one(selector).disabled = True
                self._status("Cancelling remaining targets...")
                self._cancel(preview)

        self.app.push_screen(ConfirmCancelJobScreen(preview), confirmed)

    @work(thread=True, exclusive=True, group="apply-job", exit_on_error=False)
    def _cancel(self, preview: JobPreview) -> None:
        worker = get_current_worker()
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    if _preview(registry, preview.job_id) != preview:
                        raise CloneError("Job or mappings changed since preview; refresh and review again.")
                    clone_queue.cancel_job(registry, preview.job_id)
            finally:
                registry.close()
            result = "Remaining targets cancelled. Completed copies and created directories remain."
        except (CloneError, sqlite3.Error, OSError) as exc:
            result = f"Could not cancel job: {exc}"
        if not worker.is_cancelled:
            self.app.call_from_thread(self._finished, result)

    @work(thread=True, exclusive=True, group="apply-job", exit_on_error=False)
    def _prepare_bulk(self) -> None:
        worker = get_current_worker()
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    clone_set = registry.get_set(self.set_name)
                    jobs = [row for row in clone_queue.jobs(registry) if row["name"] == self.set_name]
                    count = registry.conn.execute(
                        "SELECT COUNT(*) FROM clone_jobs WHERE set_id=?", (clone_set["id"],)
                    ).fetchone()[0]
                    if count != len(jobs):
                        raise CloneError("Some jobs have missing source members or targets; review the registry.")
                    previews = []
                    for job in jobs:
                        if worker.is_cancelled:
                            return
                        if job["pending"]:
                            previews.append(_preview(registry, job["id"]))
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            if not worker.is_cancelled:
                self.app.call_from_thread(self._finished, f"Could not prepare jobs: {exc}")
            return
        if not worker.is_cancelled:
            if previews:
                self.app.call_from_thread(self._confirm_bulk, tuple(previews))
            else:
                self.app.call_from_thread(self._finished, "No pending jobs.")

    def _confirm_bulk(self, previews: tuple[JobPreview, ...]) -> None:
        def confirmed(accept: bool) -> None:
            if accept:
                self._status("Preparing to apply reviewed jobs...")
                self._apply_bulk(previews)
            else:
                self._finished("No jobs applied.")

        self.app.push_screen(ConfirmBulkApplyScreen(previews), confirmed)

    @work(thread=True, exclusive=True, group="apply-job", exit_on_error=False)
    def _apply_bulk(self, previews: tuple[JobPreview, ...]) -> None:
        worker = get_current_worker()
        messages: deque[str] = deque(maxlen=4)
        finished = 0
        pending_jobs = 0
        pending_targets = 0
        current: JobPreview | None = None

        def progress(message: str) -> None:
            if worker.is_cancelled:
                raise JobCancelled()
            messages.append(message)
            self.app.call_from_thread(self._status, "\n".join(messages))

        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    for current in previews:
                        if worker.is_cancelled:
                            raise JobCancelled()
                        if _preview(registry, current.job_id) != current:
                            raise CloneError("Job or mappings changed since preview; refresh and review again.")
                    for current in previews:
                        if _preview(registry, current.job_id) != current:
                            raise CloneError("Job or mappings changed since preview; refresh and review again.")
                        progress(f"Job {finished + 1}/{len(previews)}: {current.path}")
                        remaining = clone_queue.apply_job(registry, current.job_id, progress=progress)
                        finished += 1
                        pending_jobs += bool(remaining)
                        pending_targets += remaining
            finally:
                registry.close()
            result = (f"Processed {finished}/{len(previews)} job(s); "
                      f"{pending_jobs} job(s) have {pending_targets} pending target(s).")
        except JobCancelled:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            job = f" at {current.path} [{current.job_id}]" if current is not None else ""
            partial = ("The current job may have partially copied."
                       if current is not None and current.kind == "file"
                       else "The current directory tree may be partially created.")
            result = (f"Stopped after {finished}/{len(previews)} job(s){job}: {exc}. "
                      f"Earlier jobs have {pending_targets} pending target(s). "
                      f"{partial} Review remaining jobs.")
        if not worker.is_cancelled:
            self.app.call_from_thread(self._finished, "\n".join([*messages, result]))

    @work(thread=True, exclusive=True, group="apply-job", exit_on_error=False)
    def _apply(self, preview: JobPreview) -> None:
        worker = get_current_worker()
        messages: deque[str] = deque(maxlen=4)

        def progress(message: str) -> None:
            if worker.is_cancelled:
                raise JobCancelled()
            messages.append(message)
            self.app.call_from_thread(self._status, "\n".join(messages))

        try:
            registry = CloneRegistry(self.registry_path)
            try:
                with clone_queue.job_lock(registry):
                    if _preview(registry, preview.job_id) != preview:
                        raise CloneError("Job or mappings changed since preview; refresh and review again.")
                    remaining = clone_queue.apply_job(registry, preview.job_id, progress=progress)
            finally:
                registry.close()
            result = (f"{remaining} target(s) remain pending; reconnect or remap and retry."
                      if remaining else "All queued targets verified.")
        except JobCancelled:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            result = f"Could not complete job: {exc}"
        if not worker.is_cancelled:
            self.app.call_from_thread(self._finished, "\n".join([*messages, result]))

    def _status(self, message: str) -> None:
        self.query_one("#job-status", Static).update(Text(message))

    def _finished(self, message: str) -> None:
        self.applying = False
        self.query_one("#jobs-list", OptionList).disabled = False
        self.query_one("#job-refresh", Button).disabled = False
        self.query_one("#job-back", Button).disabled = False
        self._status(message)
        self.load_jobs()

    def _error(self, message: str) -> None:
        self.preview = None
        self.query_one("#job-apply", Button).disabled = True
        self.query_one("#job-cancel", Button).disabled = True
        self.query_one("#job-apply-pending", Button).disabled = True
        self.query_one("#job-details", Static).update(Text(f"Cannot load job: {message}"))

    @on(Button.Pressed, "#job-refresh")
    def refresh_jobs(self) -> None:
        if not self.applying:
            self.load_jobs()

    @on(Button.Pressed, "#job-back")
    def action_back(self) -> None:
        if not self.applying:
            self.dismiss(None)
