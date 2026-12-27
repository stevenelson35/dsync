import asyncio

from textual.widgets import Input, OptionList, Static

from dsync import clone_queue
from dsync.clones import CloneRegistry
from dsync.inventory import initialize
from dsync.tui import BrowserScreen, DirectoryPane, DsyncApp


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
