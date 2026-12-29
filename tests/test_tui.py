import asyncio
import threading

import pytest
from textual.widgets import Input, OptionList, SelectionList, Static

from dsync import clone_queue
from dsync.clones import CloneError, CloneRegistry
from dsync.inventory import initialize
from dsync.tui import (
    BrowserScreen, ConfirmBulkQueueScreen, ConfirmMissingSuggestionsScreen, ConfirmQueueScreen,
    DifferenceScreen, DirectoryPane, DsyncApp,
)
from dsync.tui_picker import DirectoryPicker
from dsync.tui_groups import GroupEditor, GroupScreen


def test_dashboard_compares_selected_set_and_browses_files(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    roots = [tmp_path / "a", tmp_path / "b"]
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    for root in roots:
        root.mkdir()
        (root / "photos").mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root / "photos")
    (roots[0] / "photos" / "only.txt").write_text("only")
    clone_queue.add_file(registry, "Photos", 1, "only.txt")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            assert app.selected_name == "Photos"
            assert str(roots[0] / "photos") in str(app.query_one("#details", Static).content)
            assert "1 propagation job(s) pending" in str(app.query_one("#details", Static).content)
            await pilot.click("#compare")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "1 differing path(s)" in str(app.query_one("#scan-status", Static).content)
            assert "only.txt" in str(app.query_one("#scan-status", Static).content)
            assert isinstance(app.screen, DifferenceScreen)
            await pilot.press("escape")
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, BrowserScreen)
            left, right = list(app.screen.query(DirectoryPane))
            assert left.current == tmp_path
            assert right.current == roots[0] / "photos"
            assert any(entry[0] == "only.txt" for entry in right.entries)
            options = left.query_one(OptionList)
            index = next(i for i, entry in enumerate(left.entries) if entry[0] == "a")
            options.highlighted = index
            options.focus()
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert left.current == roots[0]
            left.load_directory(tmp_path / "missing")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert left.current == roots[0]
            assert "Cannot open directory" in str(left.query_one(".directory-status", Static).content)
            await pilot.press("escape")
            assert app.selected_name == "Photos"

    asyncio.run(exercise())


def test_empty_dashboard_disables_comparison(tmp_path):
    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            assert "No clone sets yet" in str(app.query_one("#details", Static).content)
            assert app.query_one("#compare").disabled
            assert await pilot.click("#browse")
            await app.workers.wait_for_complete()
            assert isinstance(app.screen, BrowserScreen)

    asyncio.run(exercise())


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_group_editor_and_subset_comparison(tmp_path, size):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    roots = [tmp_path / "a", tmp_path / "b"]
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
    ids = {}
    for name in ("A", "B", "C"):
        ids[name] = registry.create(name)
        for root in roots:
            (root / name).mkdir()
            registry.add_member(name, root, root / name)
    (roots[0] / "A" / "only").write_text("only")
    (roots[0] / "B").rename(roots[0] / "B-offline")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await pilot.click("#groups")
            assert isinstance(app.screen, GroupScreen)
            await pilot.click("#group-new")
            assert isinstance(app.screen, GroupEditor)
            app.screen.query_one("#group-name", Input).value = "Inbox sets"
            choices = app.screen.query_one("#group-editor-sets", SelectionList)
            choices.select_all()
            await pilot.click("#group-save")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, GroupScreen)
            selected = screen.query_one("#group-selection", SelectionList)
            assert set(selected.selected) == set(ids.values())
            await pilot.click("#group-clear-all")
            await pilot.pause()
            assert not selected.selected
            assert screen.query_one("#group-compare").disabled
            await pilot.click("#group-select-all")
            await pilot.pause()
            assert set(selected.selected) == set(ids.values())
            selected.highlighted = 1
            selected.focus()
            await pilot.press("space")
            await pilot.pause()
            assert set(selected.selected) == {ids["A"], ids["C"]}
            await pilot.click("#group-compare")
            await app.workers.wait_for_complete()
            await pilot.pause()
            result = str(screen.query_one("#group-results", Static).content)
            assert "A: 1 differing path(s)" in result and "only" in result
            assert "C: matching" in result and "B:" not in result
            assert "Processed 2/2" in str(screen.query_one("#group-status", Static).content)
            selected.select_all()
            await pilot.click("#group-compare")
            await app.workers.wait_for_complete()
            await pilot.pause()
            result = str(screen.query_one("#group-results", Static).content)
            assert "B: ERROR:" in result and "C: matching" in result
            assert result.index("A:") < result.index("B: ERROR:") < result.index("C:")
            await pilot.click("#group-edit")
            choices = app.screen.query_one("#group-editor-sets", SelectionList)
            choices.deselect(ids["B"])
            await pilot.click("#group-save")
            await pilot.pause()
            assert set(screen.query_one("#group-selection", SelectionList).selected) == {ids["A"], ids["C"]}
            await pilot.click("#group-new")
            app.screen.query_one("#group-name", Input).value = "Second group"
            app.screen.query_one("#group-editor-sets", SelectionList).select(ids["B"])
            await pilot.click("#group-save")
            await pilot.pause()
            assert screen.query_one("#group-selection", SelectionList).selected == [ids["B"]]

    asyncio.run(exercise())
    assert (roots[0] / "A" / "only").read_text() == "only"
    assert not (roots[1] / "A" / "only").exists()
    registry = CloneRegistry(registry_path)
    try:
        groups = {row["name"]: row["id"] for row in registry.groups()}
        assert [row["name"] for row in registry.group_sets(groups["Inbox sets"])] == ["A", "C"]
        assert [row["name"] for row in registry.group_sets(groups["Second group"])] == ["B"]
    finally:
        registry.close()


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_tui_removes_offline_member_only_after_confirmation(tmp_path, size):
    root = tmp_path / "drive"
    root.mkdir()
    (root / "photos").mkdir()
    (root / "photos" / "keep.txt").write_text("keep")
    initialize(root, "Drive")
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    registry.add_member("Photos", root, root / "photos")
    registry.close()
    offline = tmp_path / "offline"
    root.rename(offline)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await pilot.click("#remove-member")
            await pilot.click("#review-remove-member")
            await pilot.click("#cancel-remove-confirmation")
            registry = CloneRegistry(registry_path)
            assert len(registry.members("Photos")) == 1
            registry.close()
            await pilot.click("#review-remove-member")
            await pilot.click("#confirm-remove-member")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "No members configured" in str(app.query_one("#details", Static).content)
            assert "compare again" in str(app.query_one("#scan-status", Static).content)

    asyncio.run(exercise())
    assert (offline / "photos" / "keep.txt").read_text() == "keep"


def test_member_removal_worker_completes_when_screen_closes(tmp_path, monkeypatch):
    root = tmp_path / "drive"
    root.mkdir()
    initialize(root, "Drive")
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    registry.add_member("Photos", root, root)
    registry.close()
    started, release = threading.Event(), threading.Event()
    remove = CloneRegistry.remove_member

    def blocked_remove(self, *args, **kwargs):
        started.set()
        if not release.wait(5):
            raise RuntimeError("Timed out waiting to release removal")
        return remove(self, *args, **kwargs)

    monkeypatch.setattr(CloneRegistry, "remove_member", blocked_remove)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.click("#remove-member")
            await pilot.click("#review-remove-member")
            await pilot.click("#confirm-remove-member")
            try:
                assert await asyncio.to_thread(started.wait, 5)
                workers = list(app.workers)
                assert workers
            finally:
                release.set()
            await app.workers.wait_for_complete(workers)
            await pilot.pause()
            assert "No members configured" in str(app.query_one("#details", Static).content)

    asyncio.run(exercise())


def test_tui_explains_when_job_history_blocks_member_removal(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    for name in ("a", "b"):
        root = tmp_path / name
        root.mkdir()
        initialize(root, name)
        registry.add_member("Photos", root, root)
    (tmp_path / "a" / "file").write_text("data")
    clone_queue.add_file(registry, "Photos", 1, "file")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.click("#remove-member")
            await pilot.click("#review-remove-member")
            assert "prevents removal" in str(app.screen.query_one("#remove-member-status", Static).content)
            await pilot.click("#cancel-remove-member")

    asyncio.run(exercise())


def test_tui_creates_set_and_adds_registered_member(tmp_path):
    root = tmp_path / "drive"
    root.mkdir()
    (root / "photos").mkdir()
    initialize(root, "Drive")
    registry_path = tmp_path / "state.sqlite3"

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#new-set")
            await pilot.click("#confirm-create")
            assert "must have a name" in str(app.screen.query_one(".dialog-error", Static).content)
            app.screen.query_one("#set-name", Input).value = "Photos"
            await pilot.pause(0.25)
            await pilot.click("#confirm-create")
            await pilot.pause()
            assert app.selected_name == "Photos", str(app.screen.query_one(".dialog-error", Static).content)
            await pilot.click("#add-member")
            await pilot.click("#confirm-member")
            assert "Both paths are required" in str(app.screen.query_one(".dialog-error", Static).content)
            app.screen.query_one("#member-root", Input).value = str(root)
            app.screen.query_one("#member-directory", Input).value = str(root / "photos")
            await pilot.pause(0.25)
            await pilot.click("#confirm-member")
            await pilot.pause()
            assert str(root / "photos") in str(app.query_one("#details", Static).content)
            await pilot.click("#new-set")
            app.screen.query_one("#set-name", Input).value = "Photos"
            await pilot.click("#confirm-create")
            assert "already exists" in str(app.screen.query_one(".dialog-error", Static).content)
            await pilot.press("escape")

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    assert len(registry.members("Photos")) == 1
    registry.close()


async def open_picker_directory(app, pilot, name):
    picker = app.screen
    assert isinstance(picker, DirectoryPicker)
    options = picker.query_one("#picker-list", OptionList)
    index = picker.entries.index(name) - picker.page * picker.PAGE_SIZE
    options.highlighted = index
    options.focus()
    await pilot.press("enter")
    await app.workers.wait_for_complete()
    await pilot.pause()


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_tui_browses_and_adds_multiple_members(tmp_path, monkeypatch, size):
    monkeypatch.setenv("HOME", str(tmp_path))
    roots = [tmp_path / "drive-a", tmp_path / "drive-b"]
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
    (roots[0] / "photos" / "2025").mkdir(parents=True)
    (roots[0] / "linked").symlink_to(tmp_path, target_is_directory=True)
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await pilot.click("#add-member")
            await pilot.click("#browse-member-root")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await open_picker_directory(app, pilot, "drive-a")
            assert ".dsync" not in app.screen.entries
            assert "linked" not in app.screen.entries
            await pilot.click("#picker-select")
            await pilot.pause()
            assert app.screen.query_one("#member-root", Input).value == str(roots[0])
            await pilot.click("#browse-member-directory")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await open_picker_directory(app, pilot, "photos")
            await open_picker_directory(app, pilot, "2025")
            await pilot.click("#picker-select")
            await pilot.pause()
            assert app.screen.query_one("#member-directory", Input).value == str(roots[0] / "photos" / "2025")
            await pilot.click("#add-another-member")
            assert "Member added" in str(app.screen.query_one(".dialog-error", Static).content)
            assert app.screen.query_one("#member-root", Input).value == ""
            await pilot.click("#browse-member-root")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await open_picker_directory(app, pilot, "drive-b")
            await pilot.click("#picker-select")
            await pilot.pause()
            await pilot.click("#confirm-member")
            await pilot.pause()
            assert str(roots[1]) in str(app.query_one("#details", Static).content)

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        assert {row["relative_path"] for row in registry.members("Photos")} == {".", "photos/2025"}
    finally:
        registry.close()


def test_tui_picker_requires_registered_root_and_confines_member(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "drive"
    root.mkdir()
    initialize(root, "Drive")
    (root / "inside").mkdir()
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#add-member")
            await pilot.click("#browse-member-root")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#picker-select")
            assert "Cannot select directory" in str(app.screen.query_one("#picker-status", Static).content)
            await open_picker_directory(app, pilot, "drive")
            await pilot.pause(0.25)
            await pilot.click("#picker-select")
            await pilot.pause()
            await pilot.click("#browse-member-directory")
            await app.workers.wait_for_complete()
            await pilot.pause()
            app.screen.query_one("#picker-path", Input).value = str(tmp_path)
            await pilot.click("#picker-open")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "inside" in str(app.screen.query_one("#picker-status", Static).content)
            assert app.screen.query_one("#picker-select").disabled
            await pilot.press("escape")
            await pilot.press("escape")

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        assert registry.members("Photos") == []
    finally:
        registry.close()


def test_tui_add_another_then_cancel_refreshes_dashboard(tmp_path):
    root = tmp_path / "drive"
    root.mkdir()
    initialize(root, "Drive")
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#add-member")
            app.screen.query_one("#member-root", Input).value = str(root)
            app.screen.query_one("#member-directory", Input).value = str(root)
            await pilot.click("#add-another-member")
            await pilot.press("escape")
            await pilot.pause()
            assert str(root) in str(app.query_one("#details", Static).content)

    asyncio.run(exercise())


def test_tui_directory_picker_paginates_and_selects_later_entry(tmp_path):
    root = tmp_path / "drive"
    root.mkdir()
    initialize(root, "Drive")
    for number in range(251):
        (root / f"dir-{number:03}").mkdir()
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#add-member")
            app.screen.query_one("#member-root", Input).value = str(root)
            await pilot.click("#browse-member-directory")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.screen.query_one("#picker-list", OptionList).option_count == 250
            await pilot.click("#picker-next")
            assert app.screen.query_one("#picker-list", OptionList).option_count == 1
            await open_picker_directory(app, pilot, "dir-250")
            await pilot.click("#picker-select")
            await pilot.pause()
            assert app.screen.query_one("#member-directory", Input).value == str(root / "dir-250")
            await pilot.press("escape")

    asyncio.run(exercise())


@pytest.mark.parametrize("change", ["picker", "root", "root-symlink", "member", "member-ancestor"])
def test_tui_rejects_replaced_browsed_directory(tmp_path, monkeypatch, change):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "drive"
    root.mkdir()
    initialize(root, "Drive")
    (root / "photos").mkdir()
    (root / "photos" / "2025").mkdir()
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#add-member")
            await pilot.click("#browse-member-root")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await open_picker_directory(app, pilot, "drive")
            if change == "picker":
                root.rename(tmp_path / "moved")
                root.mkdir()
                initialize(root, "Other")
                await pilot.click("#picker-select")
                assert "directory changed" in str(app.screen.query_one("#picker-status", Static).content)
                return
            await pilot.click("#picker-select")
            await pilot.pause()
            if change in ("member", "member-ancestor"):
                await pilot.click("#browse-member-directory")
                await app.workers.wait_for_complete()
                await pilot.pause()
                await open_picker_directory(app, pilot, "photos")
                if change == "member-ancestor":
                    await open_picker_directory(app, pilot, "2025")
                await pilot.click("#picker-select")
                await pilot.pause()
                (root / "photos").rename(root / "old-photos")
                if change == "member-ancestor":
                    (root / "photos").symlink_to(root / "old-photos", target_is_directory=True)
                else:
                    (root / "photos").mkdir()
            else:
                root.rename(tmp_path / "moved")
                if change == "root-symlink":
                    root.symlink_to(tmp_path / "moved", target_is_directory=True)
                else:
                    root.mkdir()
                    initialize(root, "Other")
            await pilot.click("#confirm-member")
            assert "changed" in str(app.screen.query_one(".dialog-error", Static).content)

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        assert registry.members("Photos") == []
    finally:
        registry.close()


def test_comparison_reports_unavailable_members(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    for name in ("a", "b"):
        root = tmp_path / name
        root.mkdir()
        initialize(root, name)
        registry.add_member("Photos", root, root)
    (tmp_path / "b").rename(tmp_path / "offline")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            assert "Unavailable:" in str(app.query_one("#details", Static).content)
            await pilot.click("#compare")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "Comparison failed" in str(app.query_one("#scan-status", Static).content)
            assert not app.query_one("#compare").disabled

    asyncio.run(exercise())


def test_equal_comparison_stays_on_dashboard(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    for name in ("a", "b"):
        root = tmp_path / name
        root.mkdir()
        initialize(root, name)
        registry.add_member("Photos", root, root)
        (root / "same").write_text("data")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.click("#compare")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not isinstance(app.screen, DifferenceScreen)
            assert "no differences found" in str(app.query_one("#scan-status", Static).content)

    asyncio.run(exercise())


def test_browser_paginates_large_directories(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for number in range(251):
        (tmp_path / f"file-{number:03}").touch()

    async def exercise():
        app = DsyncApp(tmp_path / "state.sqlite3")
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            left = list(app.screen.query(DirectoryPane))[0]
            assert left.query_one(OptionList).option_count == 250
            assert not left.query_one(".next").disabled
            left.next()
            assert left.query_one(OptionList).option_count == len(left.entries) - 250
            left.previous()
            assert left.query_one(OptionList).option_count == 250

    asyncio.run(exercise())


@pytest.fixture
def bulk_difference_environment(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / "a", tmp_path / "b"]
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
        (root / "first.jpg").write_text(f"first-{root.name}")
        (root / "second.jpg").write_text(f"second-{root.name}")
    registry.close()
    return registry_path, roots


async def open_differences(app, pilot):
    await pilot.click("#compare")
    await app.workers.wait_for_complete()
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()
    assert isinstance(app.screen, DifferenceScreen)


async def choose_difference(app, pilot, path, source_name):
    screen = app.screen
    index = next(i for i, entry in enumerate(screen.entries) if entry.path == path)
    screen.query_one("#difference-paths", OptionList).highlighted = index
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()
    index = next(i for i, source in enumerate(screen.sources) if source.name == source_name)
    screen.query_one("#difference-members", OptionList).highlighted = index
    await pilot.pause()


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_missing_suggestions_only_mark_single_version_files_and_preserve_existing_marks(tmp_path, size):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b", "c")]
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
    (roots[0] / "one.txt").write_text("one")
    for root in roots[:2]:
        (root / "same.txt").write_text("same")
    (roots[0] / "conflict.txt").write_text("first")
    (roots[1] / "conflict.txt").write_text("second")
    (roots[0] / "type-conflict").write_text("file")
    (roots[1] / "type-conflict").mkdir()
    (roots[0] / "empty-directory").mkdir()
    (roots[1] / "already.txt").write_text("marked manually")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await open_differences(app, pilot)
            await choose_difference(app, pilot, "already.txt", "b")
            await pilot.click("#difference-mark")
            await pilot.click("#difference-suggest-missing")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, ConfirmMissingSuggestionsScreen)
            assert [item.path for item in app.screen.suggestions] == ["one.txt", "same.txt"]
            assert [item.source.name for item in app.screen.suggestions] == ["a", "a"]
            warning = str(app.screen.query_one("#missing-suggestions-warning", Static).content)
            assert "intentionally deleted" in warning and "creates no jobs" in warning
            details = str(app.screen.query_one("#missing-suggestions-details", Static).content)
            assert all(value in details for value in ("one.txt", "same.txt", "1/3", "2/3", "SHA-256"))
            await pilot.press("escape")
            assert set(app.screen.marked) == {"already.txt"}
            await pilot.pause(0.25)
            await pilot.click("#difference-suggest-missing")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#confirm-missing-suggestions")
            await pilot.pause()
            assert set(app.screen.marked) == {"already.txt", "one.txt", "same.txt"}
            assert app.screen.marked["already.txt"].name == "b"
            check = CloneRegistry(registry_path)
            try:
                assert clone_queue.jobs(check) == []
            finally:
                check.close()
            assert not (roots[2] / "one.txt").exists()
            assert not (roots[2] / "same.txt").exists()
            (roots[1] / "one.txt").write_text("keep this")
            await pilot.click("#difference-queue-marked")
            await pilot.click("#confirm-bulk-queue")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "Queued 3/3" in str(app.screen.query_one("#difference-status", Static).content)

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        job = next(row for row in clone_queue.jobs(registry) if row["path"] == "one.txt")
        with pytest.raises(CloneError, match="different contents"):
            clone_queue.apply_job(registry, job["id"])
        assert (roots[1] / "one.txt").read_text() == "keep this"
        assert not (roots[2] / "one.txt").exists()
    finally:
        registry.close()


def test_missing_suggestions_exclude_pending_jobs(bulk_difference_environment):
    registry_path, roots = bulk_difference_environment
    (roots[0] / "pending.txt").write_text("pending")
    (roots[0] / "available.txt").write_text("available")
    (roots[0] / "cancelled.txt").write_text("cancelled")
    registry = CloneRegistry(registry_path)
    clone_queue.add_file(registry, "Photos", 1, "pending.txt")
    cancelled = clone_queue.add_file(registry, "Photos", 1, "cancelled.txt")
    clone_queue.cancel_job(registry, cancelled)
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_differences(app, pilot)
            await pilot.click("#difference-suggest-missing")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, ConfirmMissingSuggestionsScreen)
            assert [item.path for item in app.screen.suggestions] == ["available.txt", "cancelled.txt"]
            await pilot.click("#confirm-missing-suggestions")
            await pilot.pause()
            assert set(app.screen.marked) == {"available.txt", "cancelled.txt"}

    asyncio.run(exercise())


def test_missing_suggestion_rechecks_source_before_queue(bulk_difference_environment):
    registry_path, roots = bulk_difference_environment
    (roots[0] / "missing.txt").write_text("original")

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_differences(app, pilot)
            await pilot.click("#difference-suggest-missing")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert [item.path for item in app.screen.suggestions] == ["missing.txt"]
            await pilot.click("#confirm-missing-suggestions")
            await pilot.pause()
            (roots[0] / "missing.txt").write_text("changed")
            await pilot.click("#difference-queue-marked")
            await pilot.click("#confirm-bulk-queue")
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(app.screen.query_one("#difference-status", Static).content)
            assert "Queued 0/1" in status and "changed since comparison" in status
            assert set(app.screen.marked) == {"missing.txt"}
            assert not (roots[1] / "missing.txt").exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        assert clone_queue.jobs(registry) == []
    finally:
        registry.close()


def test_missing_suggestions_report_when_only_conflicts_are_present(bulk_difference_environment):
    registry_path, _ = bulk_difference_environment

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_differences(app, pilot)
            await pilot.click("#difference-suggest-missing")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, DifferenceScreen)
            assert "No unmarked missing-copy suggestions" in str(
                app.screen.query_one("#difference-status", Static).content
            )
            assert not app.screen.marked

    asyncio.run(exercise())


def test_missing_suggestions_cover_only_current_page(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    for name in ("a", "b"):
        root = tmp_path / name
        root.mkdir()
        initialize(root, name)
        registry.add_member("Photos", root, root)
    for number in range(101):
        (tmp_path / "a" / f"file-{number:03}").write_text("data")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_differences(app, pilot)
            await pilot.click("#difference-suggest-missing")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, ConfirmMissingSuggestionsScreen)
            assert len(app.screen.suggestions) == 100
            assert all(item.path != "file-100" for item in app.screen.suggestions)
            await pilot.click("#confirm-missing-suggestions")
            await pilot.pause()
            assert len(app.screen.marked) == 100
            await pilot.click("#difference-next")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#difference-suggest-missing")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert [item.path for item in app.screen.suggestions] == ["file-100"]
            await pilot.click("#confirm-missing-suggestions")
            await pilot.pause()
            assert len(app.screen.marked) == 101

    asyncio.run(exercise())


def test_missing_suggestions_refuse_changed_membership(bulk_difference_environment, tmp_path):
    registry_path, _ = bulk_difference_environment

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_differences(app, pilot)
            root = tmp_path / "c"
            root.mkdir()
            initialize(root, root.name)
            changed = CloneRegistry(registry_path)
            changed.add_member("Photos", root, root)
            changed.close()
            await pilot.click("#difference-suggest-missing")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "membership changed" in str(app.screen.query_one("#difference-status", Static).content)
            assert not app.screen.marked

    asyncio.run(exercise())


def test_missing_suggestions_recheck_membership_when_queued(bulk_difference_environment, tmp_path):
    registry_path, roots = bulk_difference_environment
    (roots[0] / "missing.txt").write_text("data")

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_differences(app, pilot)
            await pilot.click("#difference-suggest-missing")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert [item.path for item in app.screen.suggestions] == ["missing.txt"]
            root = tmp_path / "c"
            root.mkdir()
            initialize(root, root.name)
            registry = CloneRegistry(registry_path)
            registry.add_member("Photos", root, root)
            registry.close()
            await pilot.click("#confirm-missing-suggestions")
            await pilot.pause()
            await pilot.click("#difference-queue-marked")
            await pilot.click("#confirm-bulk-queue")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "membership changed" in str(app.screen.query_one("#difference-status", Static).content)
            assert set(app.screen.marked) == {"missing.txt"}

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        assert clone_queue.jobs(registry) == []
    finally:
        registry.close()


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_difference_bulk_marks_versions_and_queues_after_review(bulk_difference_environment, size):
    registry_path, roots = bulk_difference_environment

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await open_differences(app, pilot)
            assert app.screen.query_one("#difference-paths").region.height > 0
            assert app.screen.query_one("#difference-members").region.height > 0
            await choose_difference(app, pilot, "first.jpg", "a")
            await pilot.click("#difference-mark")
            assert app.screen.marked["first.jpg"].name == "a"
            await choose_difference(app, pilot, "first.jpg", "b")
            await pilot.pause(0.25)
            await pilot.click("#difference-mark")
            assert app.screen.marked["first.jpg"].name == "b"
            await pilot.pause(0.25)
            await pilot.click("#difference-mark")
            assert not app.screen.marked
            await pilot.pause(0.25)
            await pilot.click("#difference-mark")
            await choose_difference(app, pilot, "second.jpg", "a")
            await pilot.click("#difference-mark")
            assert set(app.screen.marked) == {"first.jpg", "second.jpg"}
            assert "[x]" in str(app.screen.query_one("#difference-paths", OptionList).get_option_at_index(0).prompt)
            await pilot.click("#difference-queue-marked")
            assert isinstance(app.screen, ConfirmBulkQueueScreen)
            details = str(app.screen.query_one("#bulk-queue-details", Static).content)
            assert all(value in details for value in ("first.jpg", "second.jpg", "Source: b", "Source: a", "SHA-256"))
            await pilot.press("escape")
            registry = CloneRegistry(registry_path)
            assert clone_queue.jobs(registry) == []
            registry.close()
            await pilot.pause(0.25)
            await pilot.click("#difference-queue-marked")
            await pilot.click("#confirm-bulk-queue")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "Queued 2/2 jobs. No files copied" in str(app.screen.query_one("#difference-status", Static).content)
            assert not app.screen.marked
            assert (roots[0] / "first.jpg").read_text() == "first-a"
            assert (roots[1] / "second.jpg").read_text() == "second-b"

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        assert [(job["path"], job["source_name"]) for job in clone_queue.jobs(registry)] == [
            ("first.jpg", "b"), ("second.jpg", "a")
        ]
    finally:
        registry.close()


def test_difference_bulk_stops_on_stale_source_and_keeps_remaining_marks(bulk_difference_environment):
    registry_path, roots = bulk_difference_environment

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_differences(app, pilot)
            for path in ("first.jpg", "second.jpg"):
                await choose_difference(app, pilot, path, "a")
                await pilot.click("#difference-mark")
            (roots[0] / "second.jpg").write_text("changed")
            await pilot.click("#difference-queue-marked")
            await pilot.click("#confirm-bulk-queue")
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(app.screen.query_one("#difference-status", Static).content)
            assert "Queued 1/2" in status and "changed since comparison" in status
            assert set(app.screen.marked) == {"second.jpg"}
            (roots[0] / "second.jpg").write_text("second-a")
            await pilot.pause(0.25)
            await pilot.click("#difference-queue-marked")
            await pilot.click("#confirm-bulk-queue")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "Queued 1/1" in str(app.screen.query_one("#difference-status", Static).content)
            assert not app.screen.marked

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        assert [job["path"] for job in clone_queue.jobs(registry)] == ["first.jpg", "second.jpg"]
    finally:
        registry.close()


def test_difference_bulk_stops_when_membership_changes_between_jobs(bulk_difference_environment, tmp_path, monkeypatch):
    registry_path, roots = bulk_difference_environment
    extra = tmp_path / "c"
    extra.mkdir()
    initialize(extra, "c")
    add_file = clone_queue.add_file
    added = False

    def add_then_change(registry, *args, **kwargs):
        nonlocal added
        job_id = add_file(registry, *args, **kwargs)
        if not added:
            registry.add_member("Photos", extra, extra)
            added = True
        return job_id

    monkeypatch.setattr(clone_queue, "add_file", add_then_change)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_differences(app, pilot)
            for path in ("first.jpg", "second.jpg"):
                await choose_difference(app, pilot, path, "a")
                await pilot.click("#difference-mark")
            await pilot.click("#difference-queue-marked")
            await pilot.click("#confirm-bulk-queue")
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(app.screen.query_one("#difference-status", Static).content)
            assert "Queued 1/2" in status and "membership changed" in status
            assert set(app.screen.marked) == {"second.jpg"}

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        jobs = clone_queue.jobs(registry)
        assert [job["path"] for job in jobs] == ["first.jpg"]
        assert [target["drive_name"] for target in clone_queue.targets(registry, jobs[0]["id"])] == ["b"]
        assert (roots[1] / "first.jpg").read_text() == "first-b"
    finally:
        registry.close()


def test_difference_single_queue_clears_matching_mark(bulk_difference_environment):
    registry_path, _ = bulk_difference_environment

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_differences(app, pilot)
            await choose_difference(app, pilot, "first.jpg", "a")
            await pilot.click("#difference-mark")
            await pilot.click("#difference-queue")
            await pilot.click("#confirm-queue")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not app.screen.marked
            assert app.screen.query_one("#difference-queue-marked").disabled

    asyncio.run(exercise())


def test_difference_bulk_keeps_marks_across_pages(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    for name in ("a", "b"):
        root = tmp_path / name
        root.mkdir()
        initialize(root, name)
        registry.add_member("Photos", root, root)
    for number in range(101):
        (tmp_path / "a" / f"file-{number:03}").write_text("data")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_differences(app, pilot)
            await choose_difference(app, pilot, "file-000", "a")
            await pilot.click("#difference-mark")
            await pilot.click("#difference-next")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            await choose_difference(app, pilot, "file-100", "a")
            await pilot.click("#difference-mark")
            assert set(app.screen.marked) == {"file-000", "file-100"}
            await pilot.click("#difference-queue-marked")
            assert [path for path, _ in app.screen.marked] == ["file-000", "file-100"]
            await pilot.press("escape")
            await pilot.click("#difference-previous")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "[x]" in str(app.screen.query_one("#difference-paths", OptionList).get_option_at_index(0).prompt)

    asyncio.run(exercise())


@pytest.mark.parametrize("change_source", [False, True])
def test_difference_queue_confirmed_and_rechecks_selected_version(tmp_path, change_source):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / "a", tmp_path / "b"]
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
    (roots[0] / "file").write_text("first version")
    (roots[1] / "file").write_text("second version")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#compare")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert isinstance(app.screen, DifferenceScreen)
            members = app.screen.query_one("#difference-members", OptionList)
            assert len(app.screen.sources) == 2
            members.highlighted = 1
            await pilot.pause()
            await pilot.click("#difference-queue")
            assert isinstance(app.screen, ConfirmQueueScreen)
            await pilot.press("escape")
            check = CloneRegistry(registry_path)
            assert clone_queue.jobs(check) == []
            check.close()
            if change_source:
                (roots[1] / "file").write_text("changed after comparison")
            await pilot.pause(0.25)
            await pilot.click("#difference-queue")
            await pilot.click("#confirm-queue")
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(app.screen.query_one("#difference-status", Static).content)
            if change_source:
                assert "changed since comparison" in status
            else:
                assert "No files copied" in status

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    jobs = clone_queue.jobs(registry)
    if change_source:
        assert jobs == []
    else:
        assert len(jobs) == 1
        assert clone_queue.describe_job(registry, jobs[0]["id"])["source_name"] == "b"
        with pytest.raises(CloneError, match="different contents"):
            clone_queue.apply_job(registry, jobs[0]["id"])
        assert (roots[0] / "file").read_text() == "first version"
    registry.close()


def test_difference_results_paginate(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    for name in ("a", "b"):
        root = tmp_path / name
        root.mkdir()
        initialize(root, name)
        registry.add_member("Photos", root, root)
    for number in range(101):
        (tmp_path / "a" / f"file-{number:03}").write_text("data")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#compare")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            screen = app.screen
            assert isinstance(screen, DifferenceScreen)
            assert len(screen.entries) == 100
            await pilot.click("#difference-next")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert [entry.path for entry in screen.entries] == ["file-100"]
            await pilot.click("#difference-previous")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert len(screen.entries) == 100

    asyncio.run(exercise())


def test_difference_queue_refuses_changed_membership(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    for name in ("a", "b"):
        root = tmp_path / name
        root.mkdir()
        initialize(root, name)
        registry.add_member("Photos", root, root)
    (tmp_path / "a" / "file").write_text("data")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#compare")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert not app.screen.query_one("#difference-queue").disabled, (
                app.screen.sources, app.screen.query_one("#difference-members", OptionList).highlighted
            )
            third = tmp_path / "c"
            third.mkdir()
            initialize(third, "c")
            changed = CloneRegistry(registry_path)
            changed.add_member("Photos", third, third)
            changed.close()
            await pilot.click("#difference-queue")
            await pilot.click("#confirm-queue")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "membership changed" in str(app.screen.query_one("#difference-status", Static).content)

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    assert clone_queue.jobs(registry) == []
    registry.close()


def test_directory_difference_cannot_be_queued_as_a_file(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    for name in ("a", "b"):
        root = tmp_path / name
        root.mkdir()
        initialize(root, name)
        registry.add_member("Photos", root, root)
    (tmp_path / "a" / "empty").mkdir()
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#compare")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert app.screen.query_one("#difference-queue").disabled
            assert app.screen.query_one("#difference-mark").disabled

    asyncio.run(exercise())
