import asyncio

import pytest
from textual.widgets import Static

from dsync import clone_copy, clone_queue, clone_rename
from dsync.clones import CloneRegistry
from dsync.inventory import initialize
from dsync.tui import DsyncApp
from dsync.tui_jobs import ConfirmApplyScreen, JobsScreen
from dsync.tui_copy_jobs import ConfirmCopyResumeScreen, CopyJobsScreen
from dsync.tui_rename_jobs import ConfirmRenameJobScreen, RenameJobsScreen


@pytest.fixture
def queued_job(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b", "c")]
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
    (roots[0] / "file.jpg").write_bytes(b"photo data")
    job_id = clone_queue.add_file(registry, "Photos", 1, "file.jpg")
    registry.close()
    return registry_path, roots, job_id


async def open_jobs(app, pilot):
    await pilot.click("#jobs")
    await app.workers.wait_for_complete()
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()
    assert isinstance(app.screen, JobsScreen)
    assert app.screen.preview is not None


async def confirm_apply(app, pilot):
    await pilot.click("#job-apply")
    assert isinstance(app.screen, ConfirmApplyScreen)
    await pilot.click("#confirm-apply")
    await app.workers.wait_for_complete()
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


def test_jobs_preview_confirm_and_resume_offline_target(queued_job, tmp_path):
    registry_path, roots, job_id = queued_job
    roots[2].rename(tmp_path / "offline")

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_jobs(app, pilot)
            await pilot.click("#job-apply")
            assert isinstance(app.screen, ConfirmApplyScreen)
            assert app.screen.preview.job_id == job_id
            assert [target.name for target in app.screen.preview.targets] == ["b", "c"]
            await pilot.press("escape")
            assert not (roots[1] / "file.jpg").exists()
            await pilot.pause(0.25)
            await confirm_apply(app, pilot)
            assert (roots[1] / "file.jpg").read_bytes() == b"photo data"
            assert "1 target(s) remain pending" in str(app.screen.query_one("#job-status", Static).content)
            (tmp_path / "offline").rename(roots[2])
            await pilot.pause(0.25)
            await confirm_apply(app, pilot)
            assert (roots[2] / "file.jpg").read_bytes() == b"photo data"
            assert "All queued targets verified" in str(app.screen.query_one("#job-status", Static).content)
            assert app.screen.query_one("#job-apply").disabled
            await pilot.press("escape")
            await pilot.pause()
            assert "0 propagation job(s) pending" in str(app.query_one("#details", Static).content)

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    assert all(row["status"] == "completed" for row in clone_queue.targets(registry, job_id))
    registry.close()


def test_jobs_apply_reports_conflict_without_overwriting(queued_job):
    registry_path, roots, job_id = queued_job
    (roots[1] / "file.jpg").write_bytes(b"keep")

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_jobs(app, pilot)
            await confirm_apply(app, pilot)
            assert "different contents" in str(app.screen.query_one("#job-status", Static).content)
            assert (roots[1] / "file.jpg").read_bytes() == b"keep"
            assert not (roots[2] / "file.jpg").exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    assert all(row["status"] == "pending" for row in clone_queue.targets(registry, job_id))
    registry.close()


def test_jobs_apply_refuses_mapping_changed_after_confirmation_preview(queued_job, tmp_path):
    registry_path, roots, job_id = queued_job

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(80, 24)) as pilot:
            await open_jobs(app, pilot)
            await pilot.click("#job-apply")
            assert isinstance(app.screen, ConfirmApplyScreen)
            moved = tmp_path / "moved-b"
            roots[1].rename(moved)
            registry = CloneRegistry(registry_path)
            registry.map_drive(moved)
            registry.close()
            await pilot.click("#confirm-apply")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert "mappings changed since preview" in str(app.screen.query_one("#job-status", Static).content)
            assert not (moved / "file.jpg").exists()
            assert not (roots[2] / "file.jpg").exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    assert all(row["status"] == "pending" for row in clone_queue.targets(registry, job_id))
    registry.close()


def test_jobs_resume_after_copy_published_before_completion(queued_job, monkeypatch):
    registry_path, roots, job_id = queued_job
    copy_verified = clone_queue._copy_verified
    interrupted = False

    def interrupt(*args, **kwargs):
        nonlocal interrupted
        copy_verified(*args, **kwargs)
        if not interrupted:
            interrupted = True
            raise OSError("simulated interruption")

    monkeypatch.setattr(clone_queue, "_copy_verified", interrupt)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_jobs(app, pilot)
            await confirm_apply(app, pilot)
            assert "simulated interruption" in str(app.screen.query_one("#job-status", Static).content)
            assert (roots[1] / "file.jpg").read_bytes() == b"photo data"
            registry = CloneRegistry(registry_path)
            assert all(row["status"] == "pending" for row in clone_queue.targets(registry, job_id))
            registry.close()
            monkeypatch.setattr(clone_queue, "_copy_verified", copy_verified)
            await pilot.pause(0.25)
            await confirm_apply(app, pilot)
            assert "All queued targets verified" in str(app.screen.query_one("#job-status", Static).content)
            assert (roots[2] / "file.jpg").read_bytes() == b"photo data"

    asyncio.run(exercise())


def test_jobs_screen_reports_missing_target_members(queued_job):
    registry_path, _, job_id = queued_job
    registry = CloneRegistry(registry_path)
    target = clone_queue.targets(registry, job_id)[0]
    with registry.conn:
        registry.conn.execute("DELETE FROM members WHERE drive_id=?", (target["drive_id"],))
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#jobs")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert "target is no longer" in str(app.screen.query_one("#job-details", Static).content)
            assert app.screen.query_one("#job-apply").disabled

    asyncio.run(exercise())


def test_jobs_screen_reports_missing_source_member(queued_job):
    registry_path, _, job_id = queued_job
    registry = CloneRegistry(registry_path)
    source_id = clone_queue.describe_job(registry, job_id)["source_drive"]
    with registry.conn:
        registry.conn.execute("DELETE FROM members WHERE drive_id=?", (source_id,))
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#jobs")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "missing source members or targets" in str(app.screen.query_one("#job-details", Static).content)
            assert app.screen.query_one("#job-apply").disabled

    asyncio.run(exercise())


@pytest.fixture
def rename_job(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b", "c")]
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
        (root / "old.jpg").write_bytes(b"photo data")
    rename_id = clone_rename.start_file_rename(registry, "Photos", 1, "old.jpg", "new.jpg")
    registry.close()
    return registry_path, roots, rename_id


async def open_rename_jobs(app, pilot):
    await pilot.click("#rename-jobs")
    await app.workers.wait_for_complete()
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()
    assert isinstance(app.screen, RenameJobsScreen)
    assert app.screen.preview is not None


async def confirm_rename_job(app, pilot):
    await pilot.click("#rename-jobs-apply")
    assert isinstance(app.screen, ConfirmRenameJobScreen)
    await pilot.click("#rename-job-confirm")
    await app.workers.wait_for_complete()
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


def test_rename_jobs_resume_and_confirm_offline_targets(rename_job, tmp_path):
    registry_path, roots, rename_id = rename_job

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_rename_jobs(app, pilot)
            assert app.screen.preview.status == "local_pending"
            await pilot.click("#rename-jobs-apply")
            assert isinstance(app.screen, ConfirmRenameJobScreen)
            await pilot.press("escape")
            assert (roots[0] / "old.jpg").exists()
            await pilot.pause(0.25)
            await confirm_rename_job(app, pilot)
            assert (roots[0] / "new.jpg").exists()
            assert all((root / "old.jpg").exists() for root in roots[1:])
            roots[2].rename(tmp_path / "offline")
            await pilot.pause(0.25)
            await confirm_rename_job(app, pilot)
            assert (roots[1] / "new.jpg").exists()
            assert "1 target(s) remain pending" in str(app.screen.query_one("#rename-jobs-status", Static).content)
            (tmp_path / "offline").rename(roots[2])
            await pilot.pause(0.25)
            await confirm_rename_job(app, pilot)
            assert (roots[2] / "new.jpg").exists()
            assert app.screen.query_one("#rename-jobs-apply").disabled
            await pilot.press("escape")
            await pilot.pause()
            assert "0 rename job(s) pending" in str(app.query_one("#details", Static).content)

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    assert all(row["status"] == "completed" for row in clone_rename.targets(registry, rename_id))
    registry.close()


def test_rename_jobs_review_and_apply_move(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b")]
    for root in roots:
        root.mkdir()
        (root / "destination").mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
        (root / "old.jpg").write_bytes(b"photo data")
    rename_id = clone_rename.start_file_move(registry, "Photos", 1, "old.jpg", "destination/old.jpg")
    clone_rename.finish_file_rename(registry, rename_id)
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_rename_jobs(app, pilot)
            assert app.screen.preview.old == "old.jpg"
            assert app.screen.preview.new == "destination/old.jpg"
            await confirm_rename_job(app, pilot)
            assert (roots[1] / "destination" / "old.jpg").read_bytes() == b"photo data"
            assert not (roots[1] / "old.jpg").exists()

    asyncio.run(exercise())


def test_rename_jobs_reject_mapping_changed_after_confirmation(rename_job, tmp_path):
    registry_path, roots, _ = rename_job

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_rename_jobs(app, pilot)
            await pilot.click("#rename-jobs-apply")
            assert isinstance(app.screen, ConfirmRenameJobScreen)
            moved = tmp_path / "moved"
            roots[1].rename(moved)
            registry = CloneRegistry(registry_path)
            registry.map_drive(moved)
            registry.close()
            await pilot.click("#rename-job-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "mappings changed since preview" in str(app.screen.query_one("#rename-jobs-status", Static).content)
            assert (roots[0] / "old.jpg").exists()

    asyncio.run(exercise())


def test_rename_jobs_report_missing_target_member(rename_job):
    registry_path, _, rename_id = rename_job
    registry = CloneRegistry(registry_path)
    target = clone_rename.targets(registry, rename_id)[0]
    with registry.conn:
        registry.conn.execute("DELETE FROM members WHERE drive_id=?", (target["drive_id"],))
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#rename-jobs")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert "membership changed" in str(app.screen.query_one("#rename-jobs-details", Static).content)
            assert app.screen.query_one("#rename-jobs-apply").disabled

    asyncio.run(exercise())


@pytest.fixture
def pending_copy(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / "a", tmp_path / "b"]
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
    source = tmp_path / "incoming.jpg"
    source.write_bytes(b"photo data")
    copy_id = clone_copy.start_copy(registry, "Photos", 1, source, "photo.jpg")
    registry.close()
    return registry_path, roots, source, copy_id


async def open_copy_jobs(app, pilot):
    await pilot.click("#copy-jobs")
    await app.workers.wait_for_complete()
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()
    assert isinstance(app.screen, CopyJobsScreen)
    assert app.screen.preview is not None


def test_copy_jobs_confirm_resume_and_queue(pending_copy):
    registry_path, roots, source, copy_id = pending_copy

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            assert "1 copy job(s) pending" in str(app.query_one("#details", Static).content)
            await open_copy_jobs(app, pilot)
            await pilot.click("#copy-jobs-apply")
            assert isinstance(app.screen, ConfirmCopyResumeScreen)
            await pilot.press("escape")
            assert not (roots[0] / "photo.jpg").exists()
            await pilot.pause(0.25)
            await pilot.click("#copy-jobs-apply")
            await pilot.click("#copy-resume-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert (roots[0] / "photo.jpg").read_bytes() == b"photo data"
            assert source.read_bytes() == b"photo data"
            assert "Copy complete" in str(app.screen.query_one("#copy-jobs-status", Static).content)
            await pilot.press("escape")
            await pilot.pause()
            details = str(app.query_one("#details", Static).content)
            assert "0 copy job(s) pending" in details
            assert "1 propagation job(s) pending" in details

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        assert clone_copy.describe_copy(registry, copy_id)["status"] == "queued"
        assert clone_queue.jobs(registry)[0]["id"] == copy_id
    finally:
        registry.close()


def test_copy_jobs_reject_mapping_changed_after_confirmation(pending_copy, tmp_path):
    registry_path, roots, _, _ = pending_copy

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_copy_jobs(app, pilot)
            await pilot.click("#copy-jobs-apply")
            assert isinstance(app.screen, ConfirmCopyResumeScreen)
            moved = tmp_path / "moved"
            roots[1].rename(moved)
            registry = CloneRegistry(registry_path)
            registry.map_drive(moved)
            registry.close()
            await pilot.click("#copy-resume-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "mappings changed" in str(app.screen.query_one("#copy-jobs-status", Static).content)
            assert not (roots[0] / "photo.jpg").exists()

    asyncio.run(exercise())


def test_copy_jobs_report_missing_destination_member(pending_copy):
    registry_path, _, _, copy_id = pending_copy
    registry = CloneRegistry(registry_path)
    destination = clone_copy.describe_copy(registry, copy_id)
    with registry.conn:
        registry.conn.execute("DELETE FROM members WHERE drive_id=?", (destination["drive_id"],))
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#copy-jobs")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "missing destination members" in str(app.screen.query_one("#copy-jobs-details", Static).content)
            assert app.screen.query_one("#copy-jobs-apply").disabled

    asyncio.run(exercise())
