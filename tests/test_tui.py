import asyncio

import pytest
from textual.widgets import Input, OptionList, Static

from dsync import clone_queue
from dsync.clones import CloneError, CloneRegistry
from dsync.inventory import initialize
from dsync.tui import BrowserScreen, ConfirmQueueScreen, DifferenceScreen, DirectoryPane, DsyncApp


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

    asyncio.run(exercise())
