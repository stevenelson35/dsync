"""Manage clone-set groups and compare selected sets sequentially."""

import sqlite3
import time
from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, Footer, Header, Input, OptionList, Static
from textual.widgets.option_list import Option
from textual.worker import get_current_worker

from .clone_compare import compare_set
from .clones import CloneError, CloneRegistry
from .tui_selection import DsyncCheckbox as Checkbox, DsyncSelectionList as SelectionList


class GroupEditor(ModalScreen[str | None]):
    BINDINGS = [("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    GroupEditor { align: center middle; }
    GroupEditor #group-editor {
        width: 90%; max-width: 90; height: 85%; background: $surface;
        border: solid $primary; padding: 1 2;
    }
    GroupEditor #group-editor-sets { height: 1fr; }
    GroupEditor #group-editor-status { height: auto; }
    GroupEditor #group-editor-actions { height: auto; }
    """

    def __init__(self, registry_path: Path, group_id: str | None = None):
        super().__init__()
        self.registry_path, self.group_id = registry_path, group_id

    def compose(self) -> ComposeResult:
        with Vertical(id="group-editor"):
            yield Static("Create or edit a clone-set group")
            yield Input(placeholder="Group name", id="group-name")
            yield Static("Choose the clone sets belonging to this group:")
            yield SelectionList(id="group-editor-sets")
            yield Static("", id="group-editor-status")
            with Horizontal(id="group-editor-actions"):
                yield Button("Save", id="group-save", compact=True)
                yield Button("Cancel", id="group-editor-cancel", compact=True)

    def on_mount(self) -> None:
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                groups = registry.groups()
                selected = {row["id"] for row in registry.group_sets(self.group_id)} if self.group_id else set()
                if self.group_id:
                    group = next((row for row in groups if row["id"] == self.group_id), None)
                    if group is None:
                        raise CloneError("Clone group no longer exists.")
                    self.query_one("#group-name", Input).value = group["name"]
                choices = [(Text(row["name"]), row["id"], row["id"] in selected) for row in registry.sets()]
            finally:
                registry.close()
            self.query_one("#group-editor-sets", SelectionList).add_options(choices)
        except (CloneError, sqlite3.Error, OSError) as exc:
            self.query_one("#group-editor-status", Static).update(Text(str(exc)))
            self.query_one("#group-save", Button).disabled = True

    @on(Button.Pressed, "#group-save")
    def save(self) -> None:
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                group_id = registry.save_group(
                    self.query_one("#group-name", Input).value,
                    tuple(self.query_one("#group-editor-sets", SelectionList).selected),
                    group_id=self.group_id,
                )
            finally:
                registry.close()
        except (CloneError, sqlite3.Error, OSError) as exc:
            self.query_one("#group-editor-status", Static).update(Text(str(exc)))
            return
        self.dismiss(group_id)

    @on(Button.Pressed, "#group-editor-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class GroupScanCancelled(Exception):
    pass


class GroupScreen(Screen):
    BINDINGS = [("escape", "back", "Dashboard")]
    DEFAULT_CSS = """
    GroupScreen #group-columns { height: 1fr; }
    GroupScreen #group-list-column, GroupScreen #group-sets-column, GroupScreen #group-results-column {
        width: 1fr; border: solid $primary; padding: 0 1;
    }
    GroupScreen #group-list, GroupScreen #group-selection, GroupScreen #group-results-scroll { height: 1fr; }
    GroupScreen #group-status { height: auto; max-height: 4; }
    GroupScreen .group-actions { height: auto; }
    GroupScreen .group-actions Button { min-width: 1; margin-right: 1; }
    """

    def __init__(self, registry_path: Path):
        super().__init__()
        self.registry_path = registry_path
        self.groups: list[tuple[str, str]] = []
        self.group_id: str | None = None
        self.members: tuple[tuple[str, str], ...] = ()
        self.running = False

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="group-columns"):
            with Vertical(id="group-list-column"):
                yield Static("Clone-set groups")
                yield OptionList(id="group-list", markup=False)
                with Horizontal(classes="group-actions"):
                    yield Button("New", id="group-new", compact=True)
                    yield Button("Edit", id="group-edit", compact=True, disabled=True)
            with Vertical(id="group-sets-column"):
                yield Static("Select sets to compare")
                yield SelectionList(id="group-selection")
                with Horizontal(classes="group-actions"):
                    yield Button("Select all", id="group-select-all", compact=True)
                    yield Button("Clear all", id="group-clear-all", compact=True)
                yield Checkbox("Full rehash", id="group-full")
                with Horizontal(classes="group-actions"):
                    yield Button("Compare selected", id="group-compare", compact=True, disabled=True)
                    yield Button("Back", id="group-back", compact=True)
            with Vertical(id="group-results-column"):
                yield Static("Comparison results")
                with VerticalScroll(id="group-results-scroll"):
                    yield Static("Choose a group.", id="group-results")
                yield Static("", id="group-status")
        yield Footer()

    def on_mount(self) -> None:
        self.load_groups()

    def load_groups(self) -> None:
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                self.groups = [(row["id"], row["name"]) for row in registry.groups()]
            finally:
                registry.close()
            options = self.query_one("#group-list", OptionList)
            options.clear_options()
            options.add_options([Option(Text(name)) for _, name in self.groups])
            if self.groups:
                index = next((i for i, group in enumerate(self.groups) if group[0] == self.group_id), 0)
                options.highlighted = index
                self.load_group(self.groups[index][0])
            else:
                self.group_id = None
                self.members = ()
                self.query_one("#group-selection", SelectionList).clear_options()
                self.query_one("#group-edit", Button).disabled = True
                self.query_one("#group-compare", Button).disabled = True
                self.query_one("#group-status", Static).update("Create a group to get started.")
        except (CloneError, sqlite3.Error, OSError) as exc:
            self.query_one("#group-status", Static).update(Text(f"Cannot load groups: {exc}"))

    def load_group(self, group_id: str) -> None:
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                self.members = tuple((row["id"], row["name"]) for row in registry.group_sets(group_id))
            finally:
                registry.close()
            self.group_id = group_id
            choices = self.query_one("#group-selection", SelectionList)
            choices.clear_options()
            choices.add_options([(Text(name), set_id, True) for set_id, name in self.members])
            self.query_one("#group-edit", Button).disabled = False
            self.query_one("#group-compare", Button).disabled = not self.members
            self.query_one("#group-results", Static).update("Select sets and compare.")
            self.query_one("#group-status", Static).update("")
        except (CloneError, sqlite3.Error, OSError) as exc:
            self.query_one("#group-status", Static).update(Text(f"Cannot load group: {exc}"))
            self.query_one("#group-compare", Button).disabled = True

    @on(OptionList.OptionHighlighted, "#group-list")
    def select_group(self, event: OptionList.OptionHighlighted) -> None:
        if not self.running and event.option_index < len(self.groups):
            self.load_group(self.groups[event.option_index][0])

    @on(Button.Pressed, "#group-new")
    def new_group(self) -> None:
        self.app.push_screen(GroupEditor(self.registry_path), self._group_saved)

    @on(Button.Pressed, "#group-edit")
    def edit_group(self) -> None:
        if self.group_id:
            self.app.push_screen(GroupEditor(self.registry_path, self.group_id), self._group_saved)

    def _group_saved(self, group_id: str | None) -> None:
        if group_id is not None:
            self.group_id = group_id
            self.load_groups()

    @on(Button.Pressed, "#group-select-all")
    def select_all(self) -> None:
        self.query_one("#group-selection", SelectionList).select_all()

    @on(Button.Pressed, "#group-clear-all")
    def clear_all(self) -> None:
        self.query_one("#group-selection", SelectionList).deselect_all()

    @on(SelectionList.SelectedChanged, "#group-selection")
    def selection_changed(self) -> None:
        self.query_one("#group-compare", Button).disabled = (
            self.running or not self.query_one("#group-selection", SelectionList).selected
        )

    @on(Button.Pressed, "#group-compare")
    def compare_selected(self) -> None:
        selected = set(self.query_one("#group-selection", SelectionList).selected)
        if self.running or not self.group_id or not selected:
            return
        chosen = tuple(item for item in self.members if item[0] in selected)
        self.running = True
        for selector in ("#group-list", "#group-new", "#group-edit", "#group-selection", "#group-select-all",
                         "#group-clear-all", "#group-full", "#group-compare", "#group-back"):
            self.query_one(selector).disabled = True
        self.query_one("#group-results", Static).update("Starting comparison...")
        self._compare(self.group_id, self.members, chosen, self.query_one("#group-full", Checkbox).value)

    @work(thread=True, exclusive=True, group="group-comparison", exit_on_error=False)
    def _compare(self, group_id: str, members: tuple[tuple[str, str], ...],
                 chosen: tuple[tuple[str, str], ...], full: bool) -> None:
        worker = get_current_worker()
        lines: list[str] = []
        last_report = 0.0
        processed = 0
        matching = differing = errors = 0
        try:
            registry = CloneRegistry(self.registry_path)
            try:
                for index, (set_id, name) in enumerate(chosen, 1):
                    if worker.is_cancelled:
                        raise GroupScanCancelled()
                    self.app.call_from_thread(self._status, f"Comparing {index}/{len(chosen)}: {name}")
                    try:
                        current = tuple((row["id"], row["name"]) for row in registry.group_sets(group_id))
                        if current != members:
                            raise CloneError("Group membership changed; reload and compare again.")
                        before = tuple(
                            (row["drive_id"], row["relative_path"], row["root"]) for row in registry.members(name)
                        )

                        def report(label: str, checked: int, hashed: int, reused: int) -> None:
                            nonlocal last_report
                            if worker.is_cancelled:
                                raise GroupScanCancelled()
                            now = time.monotonic()
                            if now - last_report >= 1:
                                self.app.call_from_thread(
                                    self._status, f"{index}/{len(chosen)} {name}: {label}; {checked:,} checked"
                                )
                                last_report = now

                        comparison = compare_set(registry, name, full=full, progress=report)
                        after = tuple(
                            (row["drive_id"], row["relative_path"], row["root"]) for row in registry.members(name)
                        )
                        if (comparison.set_id != set_id or before != after or len(after) != comparison.members
                                or tuple((row["id"], row["name"]) for row in registry.group_sets(group_id)) != members):
                            raise CloneError("Membership or mappings changed during comparison; compare again.")
                        count = 0
                        examples = []
                        for row in comparison.differences():
                            if worker.is_cancelled:
                                raise GroupScanCancelled()
                            count += 1
                            if len(examples) < 5:
                                examples.append(row["path"])
                        lines.append(f"{name}: {count:,} differing path(s)" if count else f"{name}: matching")
                        if count:
                            differing += 1
                        else:
                            matching += 1
                        lines.extend(f"  {path}" for path in examples)
                        if count > len(examples):
                            lines.append("  Compare this set individually to review all differences.")
                    except (CloneError, sqlite3.Error, OSError) as exc:
                        lines.append(f"{name}: ERROR: {exc}")
                        errors += 1
                    processed += 1
                    self.app.call_from_thread(self._results, "\n".join(lines))
            finally:
                registry.close()
        except GroupScanCancelled:
            return
        except (CloneError, sqlite3.Error, OSError) as exc:
            lines.append(f"Comparison stopped: {exc}")
        if not worker.is_cancelled:
            summary = f"Processed {processed}/{len(chosen)}: {matching} matching, {differing} different, {errors} errors."
            self.app.call_from_thread(self._finished, "\n".join(lines), summary)

    def _results(self, message: str) -> None:
        self.query_one("#group-results", Static).update(Text(message))

    def _status(self, message: str) -> None:
        self.query_one("#group-status", Static).update(Text(message))

    def _finished(self, message: str, summary: str) -> None:
        self.running = False
        for selector in ("#group-list", "#group-new", "#group-edit", "#group-selection", "#group-select-all",
                         "#group-clear-all", "#group-full", "#group-back"):
            self.query_one(selector).disabled = False
        self.selection_changed()
        self._results(message)
        self._status(summary)

    @on(Button.Pressed, "#group-back")
    def action_back(self) -> None:
        if not self.running:
            self.dismiss(None)
