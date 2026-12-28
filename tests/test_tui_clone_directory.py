import asyncio

from textual.widgets import Input, Static

from dsync import clone_directory
from dsync.clones import CloneRegistry
from dsync.inventory import initialize
from dsync.tui import BrowserScreen, DirectoryPane, DsyncApp
from dsync.tui_clone_directory import (
    CloneDirectoryMoveScreen,
    ConfirmDirectoryMoveJobScreen,
    DirectoryMoveJobsScreen,
)


def test_browser_directory_move_and_dashboard_target_recovery(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b")]
    for root in roots:
        root.mkdir()
        (root / "photos").mkdir()
        (root / "photos" / "destination").mkdir()
        (root / "photos" / "event").mkdir()
        (root / "photos" / "event" / "photo.jpg").write_bytes(b"photo data")
        initialize(root, root.name)
        registry.add_member("Photos", root, root / "photos")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            pane = list(app.screen.query(DirectoryPane))[1]
            index = next(i for i, entry in enumerate(pane.entries) if entry[0] == "event")
            pane.query_one(".directory-entries").highlighted = index
            await pilot.pause()
            button = pane.query_one(".clone-rename-entry")
            assert button.label == "Clone dir move"
            assert not button.disabled
            await pilot.click(button)
            assert isinstance(app.screen, CloneDirectoryMoveScreen)
            app.screen.query_one("#clone-directory-destination", Input).value = "destination/event"
            await pilot.click("#clone-directory-preview-button")
            assert "Destination parents must already exist" in str(
                app.screen.query_one("#clone-directory-preview", Static).content
            )
            assert (roots[0] / "photos" / "event").is_dir()
            await pilot.click("#clone-directory-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (roots[0] / "photos" / "destination" / "event" / "photo.jpg").read_bytes() == b"photo data"
            assert (roots[1] / "photos" / "event" / "photo.jpg").read_bytes() == b"photo data"
            assert isinstance(app.screen, BrowserScreen)

            await pilot.press("escape")
            assert not isinstance(app.screen, BrowserScreen)
            assert app.selected_name == "Photos"
            assert not app.query_one("#directory-move-jobs").disabled
            clicked = await pilot.click("#directory-move-jobs")
            assert clicked, app.query_one("#directory-move-jobs").region
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert isinstance(app.screen, DirectoryMoveJobsScreen)
            assert app.screen.preview is not None
            await pilot.click("#directory-move-jobs-apply")
            assert isinstance(app.screen, ConfirmDirectoryMoveJobScreen)
            await pilot.click("#directory-move-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (roots[1] / "photos" / "destination" / "event" / "photo.jpg").read_bytes() == b"photo data"
            assert not (roots[1] / "photos" / "event").exists()

    asyncio.run(exercise())

    registry = CloneRegistry(registry_path)
    try:
        jobs = clone_directory.directory_renames(registry)
        assert len(jobs) == 1 and jobs[0]["status"] == "queued"
        assert jobs[0]["pending"] == 0
    finally:
        registry.close()
