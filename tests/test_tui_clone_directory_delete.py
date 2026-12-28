import asyncio

from textual.widgets import Input, Static

from dsync import clone_directory_delete
from dsync.clones import CloneRegistry
from dsync.inventory import initialize
from dsync.tui import BrowserScreen, DirectoryPane, DsyncApp
from dsync.tui_clone_directory_delete import CloneDirectoryDeleteScreen
from dsync.tui_delete_jobs import ConfirmDeletionScreen, DeletionJobsScreen


def _setup(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b")]
    name = ".dsync-quarantine-" + "a" * 32 + "--event"
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
        (root / name / "empty").mkdir(parents=True)
        (root / name / "photo.jpg").write_bytes(b"photo data")
    registry.close()
    return registry_path, roots, name


def test_browser_queues_quarantined_directory_without_deleting_it(tmp_path):
    registry_path, roots, name = _setup(tmp_path)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#browse")
            await app.workers.wait_for_complete()
            await pilot.pause()
            panes = list(app.screen.query(DirectoryPane))
            pane = panes[1]
            pane.query_one(".directory-entries").highlighted = next(
                i for i, entry in enumerate(pane.entries) if entry[0] == name
            )
            await pilot.pause()
            delete = pane.query_one(".delete-clone-tree")
            assert not delete.disabled
            await pilot.click(delete)
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, CloneDirectoryDeleteScreen)
            details = str(app.screen.query_one("#directory-delete-preview", Static).content)
            assert name in details and "1 file;" in details and "file bytes" in details
            app.screen.query_one("#directory-delete-confirmation", Input).value = "QUEUE"
            await pilot.pause()
            await pilot.click("#directory-delete-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, BrowserScreen)
            registry = CloneRegistry(registry_path)
            try:
                jobs = clone_directory_delete.directory_deletions(registry)
                assert len(jobs) == 1
                assert jobs[0]["name"] == "Photos"
            finally:
                registry.close()
            assert all((root / name / "photo.jpg").exists() for root in roots)

    asyncio.run(exercise())


def test_deletions_screen_reviews_and_applies_directory_jobs(tmp_path):
    registry_path, roots, name = _setup(tmp_path)
    registry = CloneRegistry(registry_path)
    try:
        job = clone_directory_delete.queue_directory_deletion(registry, "Photos", 1, name)
    finally:
        registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#deletion-jobs")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, DeletionJobsScreen)
            assert app.screen.preview is not None
            assert app.screen.preview.id == job and app.screen.preview.is_directory
            await pilot.click("#deletion-apply")
            assert isinstance(app.screen, ConfirmDeletionScreen)
            assert app.screen.preview.is_directory
            app.screen.query_one("#deletion-confirmation", Input).value = "DELETE"
            await pilot.pause()
            await pilot.click("#deletion-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, DeletionJobsScreen)
            assert all(not (root / name).exists() for root in roots)
            assert app.screen.preview is not None
            assert app.screen.preview.is_directory
            assert all(target.status == "completed" for target in app.screen.preview.targets)

    asyncio.run(exercise())

