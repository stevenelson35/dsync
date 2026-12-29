import asyncio
import threading

import pytest
from textual.widgets import Input, Static

from dsync import clone_copy, clone_delete, clone_queue, clone_rename
from dsync.clones import CloneError, CloneRegistry
from dsync.inventory import initialize
from dsync.tui import DsyncApp
from dsync.tui_jobs import ConfirmApplyScreen, ConfirmBulkApplyScreen, ConfirmCancelJobScreen, JobsScreen
from dsync.tui_copy_jobs import ConfirmBulkCopyResumeScreen, ConfirmCopyResumeScreen, CopyJobsScreen
from dsync.tui_rename_jobs import (
    ConfirmBulkRenameDeletionScreen,
    ConfirmBulkRenameScreen,
    ConfirmRenameJobScreen,
    RenameJobsScreen,
    _bulk_deletion_previews,
)
from dsync.tui_delete_jobs import ConfirmBulkDeletionScreen, ConfirmDeletionScreen, DeletionJobsScreen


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


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_deletion_jobs_require_explicit_confirmation(tmp_path, size):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b")]
    name = ".dsync-quarantine-" + "a" * 32 + "--photo.jpg"
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
        (root / name).write_bytes(b"photo data")
    job = clone_delete.queue_deletion(registry, "Photos", 1, name)
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await pilot.click("#deletion-jobs")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, DeletionJobsScreen)
            assert app.screen.preview is not None and app.screen.preview.id == job
            await pilot.click("#deletion-apply")
            assert isinstance(app.screen, ConfirmDeletionScreen)
            assert app.screen.query_one("#deletion-confirm").disabled
            await pilot.press("escape")
            assert all((root / name).exists() for root in roots)
            await pilot.click("#deletion-apply")
            app.screen.query_one("#deletion-confirmation").value = "DELETE"
            await pilot.pause()
            await pilot.click("#deletion-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert all(not (root / name).exists() for root in roots)
            assert app.screen.preview is not None
            assert all(target.status == "completed" for target in app.screen.preview.targets)

    asyncio.run(exercise())


def test_deletion_job_rechecks_preview_before_apply(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b")]
    name = ".dsync-quarantine-" + "a" * 32 + "--photo.jpg"
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
        (root / name).write_bytes(b"photo data")
    job = clone_delete.queue_deletion(registry, "Photos", 1, name)
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#deletion-jobs")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#deletion-apply")
            registry = CloneRegistry(registry_path)
            with registry.conn:
                registry.conn.execute("UPDATE clone_deletions SET digest=? WHERE id=?", ("0" * 64, job))
            registry.close()
            app.screen.query_one("#deletion-confirmation").value = "DELETE"
            await pilot.pause()
            await pilot.click("#deletion-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "changed since preview" in str(app.screen.query_one("#deletion-status", Static).content)
            assert all((root / name).read_bytes() == b"photo data" for root in roots)

    asyncio.run(exercise())


def test_deletion_job_reconcile_requires_target_and_confirmation(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b")]
    name = ".dsync-quarantine-" + "a" * 32 + "--photo.jpg"
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
        (root / name).write_bytes(b"photo data")
    job = clone_delete.queue_deletion(registry, "Photos", 1, name)
    target = clone_delete.targets(registry, job)[0]["id"]
    (roots[0] / name).unlink()
    with registry.conn:
        registry.conn.execute("UPDATE clone_deletion_targets SET status='staged' WHERE id=?", (target,))
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#deletion-jobs")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#deletion-reconcile")
            assert isinstance(app.screen, ConfirmDeletionScreen)
            app.screen.query_one("#deletion-confirmation").value = "RECONCILE"
            await pilot.pause()
            assert app.screen.query_one("#deletion-confirm").disabled
            app.screen.query_one("#deletion-target").value = target
            await pilot.pause()
            await pilot.click("#deletion-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.screen.preview is not None
            assert app.screen.preview.targets[0].status == "completed"
            assert (roots[1] / name).exists()

    asyncio.run(exercise())


def test_deletion_job_can_pause_during_verification_and_resume(tmp_path, monkeypatch):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b")]
    name = ".dsync-quarantine-" + "a" * 32 + "--photo.jpg"
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
        (root / name).write_bytes(b"photo data")
    job = clone_delete.queue_deletion(registry, "Photos", 1, name)
    registry.close()
    entered, release = threading.Event(), threading.Event()
    original_hash = clone_rename._hash_at

    def wait_then_hash(fd, filename, progress=None):
        if not entered.is_set():
            entered.set()
            if not release.wait(10):
                raise RuntimeError("Timed out waiting for pause test")
        return original_hash(fd, filename, progress)

    monkeypatch.setattr(clone_rename, "_hash_at", wait_then_hash)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#deletion-jobs")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#deletion-apply")
            app.screen.query_one("#deletion-confirmation").value = "DELETE"
            await pilot.pause()
            await pilot.click("#deletion-confirm")
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                await pilot.click("#deletion-pause")
            finally:
                release.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "Paused" in str(app.screen.query_one("#deletion-status", Static).content)
            assert all((root / name).exists() for root in roots)
            assert app.screen.preview is not None and app.screen.preview.id == job
            await pilot.click("#deletion-apply")
            app.screen.query_one("#deletion-confirmation").value = "DELETE"
            await pilot.pause()
            await pilot.click("#deletion-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert all(not (root / name).exists() for root in roots)

    asyncio.run(exercise())


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_bulk_deletion_applies_only_reviewed_jobs(tmp_path, size):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b")]
    names = tuple(f".dsync-quarantine-{digit * 32}--{digit}.jpg" for digit in ("a", "b", "c"))
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
        for name in names:
            (root / name).write_bytes(name.encode())
    reviewed = [clone_delete.queue_deletion(registry, "Photos", 1, name) for name in names[:2]]
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await pilot.click("#deletion-jobs")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#deletion-apply-all")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, ConfirmBulkDeletionScreen)
            assert [preview.id for preview in app.screen.previews] == reviewed
            assert app.screen.query_one("#bulk-deletion-confirm").disabled
            await pilot.press("escape")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert all((root / name).exists() for root in roots for name in names)
            await pilot.click("#deletion-apply-all")
            await app.workers.wait_for_complete()
            await pilot.pause()
            registry = CloneRegistry(registry_path)
            late = clone_delete.queue_deletion(registry, "Photos", 1, names[2])
            registry.close()
            assert late not in [preview.id for preview in app.screen.previews]
            app.screen.query_one("#bulk-deletion-confirmation").value = "DELETE"
            await pilot.pause()
            await pilot.click("#bulk-deletion-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert all(not (root / name).exists() for root in roots for name in names[:2])
            assert all((root / names[2]).exists() for root in roots)

    asyncio.run(exercise())


def test_bulk_deletion_rechecks_every_job_before_any_deletion(tmp_path):
    registry_path = tmp_path / "state.sqlite3"
    registry = CloneRegistry(registry_path)
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b")]
    names = tuple(f".dsync-quarantine-{digit * 32}--{digit}.jpg" for digit in ("a", "b"))
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
        for name in names:
            (root / name).write_bytes(name.encode())
    jobs = [clone_delete.queue_deletion(registry, "Photos", 1, name) for name in names]
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.click("#deletion-jobs")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            await pilot.click("#deletion-apply-all")
            await app.workers.wait_for_complete()
            await pilot.pause()
            registry = CloneRegistry(registry_path)
            with registry.conn:
                registry.conn.execute("UPDATE clone_deletions SET digest=? WHERE id=?", ("0" * 64, jobs[1]))
            registry.close()
            app.screen.query_one("#bulk-deletion-confirmation").value = "DELETE"
            await pilot.pause()
            await pilot.click("#bulk-deletion-confirm")
            await app.workers.wait_for_complete()
            await pilot.pause()
            status = str(app.screen.query_one("#deletion-status", Static).content)
            assert "changed since preview" in status and "Stopped after 0/2" in status
            assert all((root / name).exists() for root in roots for name in names)

    asyncio.run(exercise())


async def open_bulk_apply(app, pilot):
    await pilot.click("#job-apply-pending")
    await app.workers.wait_for_complete()
    await pilot.pause()
    assert isinstance(app.screen, ConfirmBulkApplyScreen)


async def confirm_bulk_apply(app, pilot):
    await pilot.click("#confirm-bulk-apply")
    await app.workers.wait_for_complete()
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_cancel_job_previews_and_requires_confirmation(queued_job, size):
    registry_path, roots, job_id = queued_job

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await open_jobs(app, pilot)
            await pilot.click("#job-cancel")
            assert isinstance(app.screen, ConfirmCancelJobScreen)
            assert app.screen.preview.job_id == job_id
            await pilot.press("escape")
            assert not app.screen.preview.cancelled
            await pilot.click("#job-cancel")
            await pilot.click("#confirm-cancel-job")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.screen.preview.cancelled
            assert app.screen.query_one("#job-apply").disabled
            assert app.screen.query_one("#job-cancel").disabled
            assert "cancelled" in str(app.screen.query_one("#job-details", Static).content)
            assert (roots[0] / "file.jpg").read_bytes() == b"photo data"
            assert not (roots[1] / "file.jpg").exists()

    asyncio.run(exercise())


def test_cancel_job_rechecks_preview(queued_job):
    registry_path, roots, job_id = queued_job

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_jobs(app, pilot)
            await pilot.click("#job-cancel")
            registry = CloneRegistry(registry_path)
            with registry.conn:
                registry.conn.execute("UPDATE clone_jobs SET digest=? WHERE id=?", ("0" * 64, job_id))
            registry.close()
            await pilot.click("#confirm-cancel-job")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "changed since preview" in str(app.screen.query_one("#job-status", Static).content)
            assert (roots[0] / "file.jpg").read_bytes() == b"photo data"

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        assert not clone_queue.jobs(registry)[0]["cancelled"]
    finally:
        registry.close()


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_bulk_apply_previews_exact_jobs_and_requires_confirmation(queued_job, size):
    registry_path, roots, first_id = queued_job
    (roots[0] / "second.jpg").write_bytes(b"second")
    (roots[0] / "finished.jpg").write_bytes(b"finished")
    registry = CloneRegistry(registry_path)
    second_id = clone_queue.add_file(registry, "Photos", 1, "second.jpg")
    finished_id = clone_queue.add_file(registry, "Photos", 1, "finished.jpg")
    assert clone_queue.apply_job(registry, finished_id) == 0
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await open_jobs(app, pilot)
            await open_bulk_apply(app, pilot)
            assert [preview.job_id for preview in app.screen.previews] == [first_id, second_id]
            assert all(len(preview.targets) == 2 for preview in app.screen.previews)
            details = str(app.screen.query_one("#bulk-apply-details", Static).content)
            assert all(value in details for value in (first_id, second_id, "file.jpg", "second.jpg", str(roots[1])))
            await pilot.press("escape")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not (roots[1] / "file.jpg").exists()
            assert not (roots[1] / "second.jpg").exists()
            await pilot.pause(0.25)
            await open_bulk_apply(app, pilot)
            (roots[0] / "later.jpg").write_bytes(b"later")
            registry = CloneRegistry(registry_path)
            later_id = clone_queue.add_file(registry, "Photos", 1, "later.jpg")
            registry.close()
            assert later_id not in [preview.job_id for preview in app.screen.previews]
            await confirm_bulk_apply(app, pilot)
            assert "Processed 2/2" in str(app.screen.query_one("#job-status", Static).content)
            for root in roots[1:]:
                assert (root / "file.jpg").read_bytes() == b"photo data"
                assert (root / "second.jpg").read_bytes() == b"second"
                assert not (root / "later.jpg").exists()

    asyncio.run(exercise())


@pytest.mark.parametrize("change", ["mapping", "second-job"])
def test_bulk_apply_rechecks_all_jobs_before_copying(queued_job, tmp_path, change):
    registry_path, roots, _ = queued_job
    (roots[0] / "second.jpg").write_bytes(b"second")
    registry = CloneRegistry(registry_path)
    second_id = clone_queue.add_file(registry, "Photos", 1, "second.jpg")
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_jobs(app, pilot)
            await open_bulk_apply(app, pilot)
            registry = CloneRegistry(registry_path)
            if change == "mapping":
                moved = tmp_path / "moved-b"
                roots[1].rename(moved)
                registry.map_drive(moved)
            else:
                moved = roots[1]
                with registry.conn:
                    registry.conn.execute("UPDATE clone_jobs SET digest=? WHERE id=?", ("0" * 64, second_id))
            registry.close()
            await confirm_bulk_apply(app, pilot)
            status = str(app.screen.query_one("#job-status", Static).content)
            assert "Stopped after 0/2" in status and "mappings changed" in status
            assert not (moved / "file.jpg").exists()
            assert not (roots[2] / "file.jpg").exists()
            assert not (roots[2] / "second.jpg").exists()

    asyncio.run(exercise())


def test_bulk_apply_stops_at_conflict_and_keeps_earlier_progress(queued_job):
    registry_path, roots, first_id = queued_job
    registry = CloneRegistry(registry_path)
    for name in ("second.jpg", "third.jpg"):
        (roots[0] / name).write_bytes(name.encode())
        clone_queue.add_file(registry, "Photos", 1, name)
    registry.close()
    (roots[1] / "second.jpg").write_bytes(b"keep")

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_jobs(app, pilot)
            await open_bulk_apply(app, pilot)
            await confirm_bulk_apply(app, pilot)
            status = str(app.screen.query_one("#job-status", Static).content)
            assert "Stopped after 1/3" in status and "different contents" in status
            assert (roots[1] / "file.jpg").read_bytes() == b"photo data"
            assert (roots[2] / "file.jpg").read_bytes() == b"photo data"
            assert (roots[1] / "second.jpg").read_bytes() == b"keep"
            assert not (roots[2] / "second.jpg").exists()
            assert not (roots[1] / "third.jpg").exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        jobs = clone_queue.jobs(registry)
        assert jobs[0]["id"] == first_id
        assert [job["pending"] for job in jobs] == [0, 2, 2]
    finally:
        registry.close()


def test_bulk_apply_reports_partial_job_and_can_retry(queued_job, monkeypatch):
    registry_path, roots, first_id = queued_job
    (roots[0] / "second.jpg").write_bytes(b"second")
    registry = CloneRegistry(registry_path)
    second_id = clone_queue.add_file(registry, "Photos", 1, "second.jpg")
    registry.close()
    copy_verified = clone_queue._copy_verified
    second_targets = 0

    def interrupt(source, *args, **kwargs):
        nonlocal second_targets
        if source.name == "second.jpg":
            second_targets += 1
            if second_targets == 2:
                raise OSError("simulated interruption")
        return copy_verified(source, *args, **kwargs)

    monkeypatch.setattr(clone_queue, "_copy_verified", interrupt)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_jobs(app, pilot)
            await open_bulk_apply(app, pilot)
            await confirm_bulk_apply(app, pilot)
            status = str(app.screen.query_one("#job-status", Static).content)
            assert "Stopped after 1/2" in status and "may have partially copied" in status
            assert (roots[1] / "second.jpg").read_bytes() == b"second"
            assert not (roots[2] / "second.jpg").exists()
            registry = CloneRegistry(registry_path)
            try:
                assert all(t["status"] == "completed" for t in clone_queue.targets(registry, first_id))
                assert [t["status"] for t in clone_queue.targets(registry, second_id)] == ["completed", "pending"]
            finally:
                registry.close()
            monkeypatch.setattr(clone_queue, "_copy_verified", copy_verified)
            await pilot.pause(0.25)
            await open_bulk_apply(app, pilot)
            assert [preview.job_id for preview in app.screen.previews] == [second_id]
            await confirm_bulk_apply(app, pilot)
            assert (roots[2] / "second.jpg").read_bytes() == b"second"

    asyncio.run(exercise())


def test_bulk_apply_leaves_offline_targets_pending_and_can_retry(queued_job, tmp_path):
    registry_path, roots, _ = queued_job
    (roots[0] / "second.jpg").write_bytes(b"second")
    registry = CloneRegistry(registry_path)
    clone_queue.add_file(registry, "Photos", 1, "second.jpg")
    registry.close()
    roots[2].rename(tmp_path / "offline")

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_jobs(app, pilot)
            await open_bulk_apply(app, pilot)
            await confirm_bulk_apply(app, pilot)
            status = str(app.screen.query_one("#job-status", Static).content)
            assert "2 job(s) have 2 pending target(s)" in status
            assert (roots[1] / "file.jpg").exists() and (roots[1] / "second.jpg").exists()
            (tmp_path / "offline").rename(roots[2])
            await pilot.pause(0.25)
            await open_bulk_apply(app, pilot)
            await confirm_bulk_apply(app, pilot)
            assert "0 job(s) have 0 pending target(s)" in str(app.screen.query_one("#job-status", Static).content)
            assert (roots[2] / "file.jpg").exists() and (roots[2] / "second.jpg").exists()

    asyncio.run(exercise())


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


@pytest.fixture
def queued_renames(rename_job):
    registry_path, roots, first = rename_job
    registry = CloneRegistry(registry_path)
    clone_rename.finish_file_rename(registry, first)
    for root in roots:
        (root / "destination").mkdir()
        (root / "second.jpg").write_bytes(b"second")
        (root / "recover.jpg").write_bytes(b"recover")
    second = clone_rename.start_file_move(registry, "Photos", 1, "second.jpg", "destination/second.jpg")
    clone_rename.finish_file_rename(registry, second)
    recovery = clone_rename.start_file_rename(registry, "Photos", 1, "recover.jpg", "recovered.jpg")
    registry.close()
    return registry_path, roots, first, second, recovery


@pytest.fixture
def pending_source_renames(rename_job):
    registry_path, roots, first = rename_job
    registry = CloneRegistry(registry_path)
    for root in roots:
        (root / "destination").mkdir()
        (root / "second.jpg").write_bytes(b"second")
        (root / "queued.jpg").write_bytes(b"queued")
    second = clone_rename.start_file_move(registry, "Photos", 2, "second.jpg", "destination/second.jpg")
    queued = clone_rename.start_file_rename(registry, "Photos", 1, "queued.jpg", "queued-new.jpg")
    clone_rename.finish_file_rename(registry, queued)
    registry.close()
    return registry_path, roots, first, second, queued


async def open_bulk_renames(app, pilot):
    await pilot.click("#rename-jobs-apply-pending")
    await app.workers.wait_for_complete()
    await pilot.pause()
    assert isinstance(app.screen, ConfirmBulkRenameScreen)


async def open_bulk_sources(app, pilot):
    await pilot.click("#rename-jobs-resume-pending")
    await app.workers.wait_for_complete()
    await pilot.pause()
    assert isinstance(app.screen, ConfirmBulkRenameScreen)
    assert app.screen.mode == "sources"


async def confirm_bulk_renames(app, pilot):
    await pilot.click("#confirm-bulk-rename")
    await app.workers.wait_for_complete()
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_renames_can_queue_deletions_for_completed_destinations(queued_renames, size):
    registry_path, roots, first, second, recovery = queued_renames
    registry = CloneRegistry(registry_path)
    try:
        clone_rename.apply_file_rename(registry, first)
        clone_rename.apply_file_rename(registry, second)
    finally:
        registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await open_rename_jobs(app, pilot)
            assert not app.screen.query_one("#rename-jobs-queue-deletions").disabled
            await pilot.click("#rename-jobs-queue-deletions")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, ConfirmBulkRenameDeletionScreen)
            assert [item.rename.id for item in app.screen.previews] == [first, second]
            details = str(app.screen.query_one("#bulk-rename-deletion-review", Static).content)
            assert "new.jpg" in details and "destination/second.jpg" in details
            assert recovery not in details
            confirmation = app.screen.query_one("#bulk-rename-deletion-confirmation", Input)
            confirmation.value = "DELETE"
            await pilot.pause()
            assert app.screen.query_one("#confirm-bulk-rename-deletion").disabled
            confirmation.value = "QUEUE"
            await pilot.pause()
            assert not app.screen.query_one("#confirm-bulk-rename-deletion").disabled
            await pilot.click("#confirm-bulk-rename-deletion")
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "Queued 2 deletion job(s)" in str(app.screen.query_one("#rename-jobs-status", Static).content)
            assert all((root / "new.jpg").read_bytes() == b"photo data" for root in roots)
            assert all((root / "destination" / "second.jpg").read_bytes() == b"second" for root in roots)

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    try:
        deletions = clone_delete.deletions(registry)
        assert len(deletions) == 2
        assert all(row["path"] == row["original_path"] for row in deletions)
        assert all(
            target["status"] == "pending"
            for row in deletions for target in clone_delete.targets(registry, row["id"])
        )
    finally:
        registry.close()


def test_bulk_rename_deletion_excludes_missing_destinations(queued_renames):
    registry_path, roots, first, second, _ = queued_renames
    registry = CloneRegistry(registry_path)
    try:
        clone_rename.apply_file_rename(registry, first)
        clone_rename.apply_file_rename(registry, second)
        (roots[0] / "new.jpg").unlink()
        previews, skipped = _bulk_deletion_previews(registry, "Photos")
        assert [preview.rename.id for preview in previews] == [second]
        assert len(skipped) == 1 and "new.jpg" in skipped[0]
        assert not clone_delete.deletions(registry)
    finally:
        registry.close()


def test_bulk_rename_deletion_rejects_changed_destination(queued_renames):
    registry_path, roots, first, second, _ = queued_renames
    registry = CloneRegistry(registry_path)
    try:
        clone_rename.apply_file_rename(registry, first)
        clone_rename.apply_file_rename(registry, second)
        (roots[0] / "new.jpg").write_bytes(b"changed")
        with pytest.raises(CloneError, match="no longer matches its completed rename"):
            _bulk_deletion_previews(registry, "Photos")
        assert not clone_delete.deletions(registry)
    finally:
        registry.close()


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_bulk_source_recovery_requires_review_and_excludes_targets(pending_source_renames, size):
    registry_path, roots, first, second, queued = pending_source_renames

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await open_rename_jobs(app, pilot)
            await open_bulk_sources(app, pilot)
            assert [preview.id for preview in app.screen.previews] == [first, second]
            details = str(app.screen.query_one("#bulk-rename-details", Static).content)
            assert all(value in details for value in (first, second, "old.jpg", "destination/second.jpg"))
            assert queued not in details
            await pilot.press("escape")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (roots[0] / "old.jpg").exists()
            assert (roots[1] / "second.jpg").exists()
            await open_bulk_sources(app, pilot)
            for root in roots:
                (root / "later.jpg").write_bytes(b"later")
            registry = CloneRegistry(registry_path)
            later = clone_rename.start_file_rename(registry, "Photos", 1, "later.jpg", "later-new.jpg")
            registry.close()
            await confirm_bulk_renames(app, pilot)
            status = str(app.screen.query_one("#rename-jobs-status", Static).content)
            assert "Resumed 2/2 source job(s)" in status and "separate confirmation" in status
            assert (roots[0] / "new.jpg").exists()
            assert (roots[1] / "destination" / "second.jpg").exists()
            assert (roots[1] / "old.jpg").exists() and (roots[2] / "old.jpg").exists()
            assert (roots[0] / "second.jpg").exists() and (roots[2] / "second.jpg").exists()
            assert (roots[0] / "later.jpg").exists()
            registry = CloneRegistry(registry_path)
            try:
                assert clone_rename.describe_rename(registry, later)["status"] == "local_pending"
                for job_id in (first, second, queued):
                    assert all(t["status"] == "pending" for t in clone_rename.targets(registry, job_id))
            finally:
                registry.close()

    asyncio.run(exercise())


def test_bulk_source_recovery_rechecks_all_previews(pending_source_renames):
    registry_path, roots, _, second, _ = pending_source_renames

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_rename_jobs(app, pilot)
            await open_bulk_sources(app, pilot)
            registry = CloneRegistry(registry_path)
            with registry.conn:
                registry.conn.execute("UPDATE clone_file_renames SET digest=? WHERE id=?", ("0" * 64, second))
            registry.close()
            await confirm_bulk_renames(app, pilot)
            status = str(app.screen.query_one("#rename-jobs-status", Static).content)
            assert "Stopped after 0/2" in status and "changed since preview" in status
            assert (roots[0] / "old.jpg").exists() and (roots[1] / "second.jpg").exists()

    asyncio.run(exercise())


def test_bulk_source_recovery_retries_after_interrupted_rename(pending_source_renames, monkeypatch):
    registry_path, roots, first, second, _ = pending_source_renames
    rename_one = clone_rename._rename_one

    def interrupt(root, old, *args, **kwargs):
        result = rename_one(root, old, *args, **kwargs)
        if str(old) == "second.jpg":
            raise OSError("simulated interruption after rename")
        return result

    monkeypatch.setattr(clone_rename, "_rename_one", interrupt)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_rename_jobs(app, pilot)
            await open_bulk_sources(app, pilot)
            await confirm_bulk_renames(app, pilot)
            status = str(app.screen.query_one("#rename-jobs-status", Static).content)
            assert "Stopped after 1/2" in status and "current source may have moved" in status
            assert (roots[0] / "new.jpg").exists()
            assert (roots[1] / "destination" / "second.jpg").exists()
            registry = CloneRegistry(registry_path)
            try:
                assert clone_rename.describe_rename(registry, first)["status"] == "queued"
                assert clone_rename.describe_rename(registry, second)["status"] == "local_pending"
            finally:
                registry.close()
            monkeypatch.setattr(clone_rename, "_rename_one", rename_one)
            await open_bulk_sources(app, pilot)
            assert [preview.id for preview in app.screen.previews] == [second]
            await confirm_bulk_renames(app, pilot)
            assert "Resumed 1/1" in str(app.screen.query_one("#rename-jobs-status", Static).content)
            assert (roots[0] / "second.jpg").exists() and (roots[2] / "second.jpg").exists()

    asyncio.run(exercise())


def test_bulk_source_recovery_stops_for_offline_source_and_retries(pending_source_renames, tmp_path):
    registry_path, roots, _, second, _ = pending_source_renames
    roots[1].rename(tmp_path / "offline")

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_rename_jobs(app, pilot)
            await open_bulk_sources(app, pilot)
            await confirm_bulk_renames(app, pilot)
            status = str(app.screen.query_one("#rename-jobs-status", Static).content)
            assert "Stopped after 1/2" in status and "Targets were not applied" in status
            assert (roots[0] / "new.jpg").exists()
            assert (tmp_path / "offline" / "second.jpg").exists()
            (tmp_path / "offline").rename(roots[1])
            await open_bulk_sources(app, pilot)
            assert [preview.id for preview in app.screen.previews] == [second]
            await confirm_bulk_renames(app, pilot)
            assert (roots[1] / "destination" / "second.jpg").read_bytes() == b"second"
            assert (roots[2] / "second.jpg").exists()

    asyncio.run(exercise())


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_bulk_renames_review_exact_jobs_and_exclude_source_recovery(queued_renames, size):
    registry_path, roots, first, second, recovery = queued_renames

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await open_rename_jobs(app, pilot)
            await open_bulk_renames(app, pilot)
            assert [preview.id for preview in app.screen.previews] == [first, second]
            details = str(app.screen.query_one("#bulk-rename-details", Static).content)
            assert all(value in details for value in (first, second, "old.jpg", "destination/second.jpg", str(roots[1])))
            assert recovery not in details
            await pilot.press("escape")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert (roots[1] / "old.jpg").exists()
            await open_bulk_renames(app, pilot)
            for root in roots:
                (root / "later.jpg").write_bytes(b"later")
            registry = CloneRegistry(registry_path)
            later = clone_rename.start_file_rename(registry, "Photos", 1, "later.jpg", "later-new.jpg")
            clone_rename.finish_file_rename(registry, later)
            registry.close()
            await confirm_bulk_renames(app, pilot)
            assert "Processed 2/2" in str(app.screen.query_one("#rename-jobs-status", Static).content)
            for root in roots[1:]:
                assert (root / "new.jpg").read_bytes() == b"photo data"
                assert (root / "destination" / "second.jpg").read_bytes() == b"second"
                assert (root / "later.jpg").exists()
                assert not (root / "later-new.jpg").exists()
            assert (roots[0] / "recover.jpg").exists()

    asyncio.run(exercise())


@pytest.mark.parametrize("change", ["mapping", "second-job"])
def test_bulk_renames_recheck_all_jobs_before_applying(queued_renames, tmp_path, change):
    registry_path, roots, _, second, _ = queued_renames

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_rename_jobs(app, pilot)
            await open_bulk_renames(app, pilot)
            registry = CloneRegistry(registry_path)
            if change == "mapping":
                roots[1].rename(tmp_path / "remounted")
                registry.map_drive(tmp_path / "remounted")
            else:
                with registry.conn:
                    registry.conn.execute("UPDATE clone_file_renames SET digest=? WHERE id=?", ("0" * 64, second))
            registry.close()
            await confirm_bulk_renames(app, pilot)
            status = str(app.screen.query_one("#rename-jobs-status", Static).content)
            assert "Stopped after 0/2" in status and "changed since preview" in status
            assert (roots[2] / "old.jpg").exists()
            assert (roots[2] / "second.jpg").exists()

    asyncio.run(exercise())


def test_bulk_renames_stop_at_conflict_and_preserve_earlier_progress(queued_renames):
    registry_path, roots, first, second, _ = queued_renames
    (roots[1] / "destination" / "second.jpg").write_bytes(b"keep")

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_rename_jobs(app, pilot)
            await open_bulk_renames(app, pilot)
            await confirm_bulk_renames(app, pilot)
            status = str(app.screen.query_one("#rename-jobs-status", Static).content)
            assert "Stopped after 1/2" in status and "may be partially applied" in status
            assert (roots[1] / "new.jpg").exists() and (roots[2] / "new.jpg").exists()
            assert (roots[1] / "second.jpg").read_bytes() == b"second"
            assert (roots[1] / "destination" / "second.jpg").read_bytes() == b"keep"
            assert (roots[2] / "second.jpg").exists()

    asyncio.run(exercise())
    registry = CloneRegistry(registry_path)
    assert all(t["status"] == "completed" for t in clone_rename.targets(registry, first))
    assert all(t["status"] == "pending" for t in clone_rename.targets(registry, second))
    registry.close()


def test_bulk_renames_recheck_remaining_jobs_during_batch(queued_renames, monkeypatch):
    registry_path, roots, first, second, _ = queued_renames
    apply = clone_rename.apply_file_rename

    def change_next(registry, rename_id, progress=None):
        remaining = apply(registry, rename_id, progress)
        if rename_id == first:
            with registry.conn:
                registry.conn.execute("UPDATE clone_file_renames SET digest=? WHERE id=?", ("0" * 64, second))
        return remaining

    monkeypatch.setattr(clone_rename, "apply_file_rename", change_next)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_rename_jobs(app, pilot)
            await open_bulk_renames(app, pilot)
            await confirm_bulk_renames(app, pilot)
            status = str(app.screen.query_one("#rename-jobs-status", Static).content)
            assert "Stopped after 1/2" in status and "changed since preview" in status
            assert (roots[1] / "new.jpg").exists()
            assert (roots[1] / "second.jpg").exists()
            assert not (roots[1] / "destination" / "second.jpg").exists()

    asyncio.run(exercise())


def test_bulk_renames_resume_after_partial_job(queued_renames, monkeypatch):
    registry_path, roots, first, second, _ = queued_renames
    rename_one = clone_rename._rename_one

    def interrupt(root, old, *args, **kwargs):
        if root == roots[2] and str(old) == "second.jpg":
            raise OSError("simulated interruption")
        return rename_one(root, old, *args, **kwargs)

    monkeypatch.setattr(clone_rename, "_rename_one", interrupt)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_rename_jobs(app, pilot)
            await open_bulk_renames(app, pilot)
            await confirm_bulk_renames(app, pilot)
            status = str(app.screen.query_one("#rename-jobs-status", Static).content)
            assert "Stopped after 1/2" in status and "may be partially applied" in status
            registry = CloneRegistry(registry_path)
            try:
                assert all(t["status"] == "completed" for t in clone_rename.targets(registry, first))
                assert [t["status"] for t in clone_rename.targets(registry, second)] == ["completed", "pending"]
            finally:
                registry.close()
            monkeypatch.setattr(clone_rename, "_rename_one", rename_one)
            await open_bulk_renames(app, pilot)
            assert [preview.id for preview in app.screen.previews] == [second]
            await confirm_bulk_renames(app, pilot)
            assert (roots[2] / "destination" / "second.jpg").read_bytes() == b"second"
            assert not (roots[2] / "second.jpg").exists()

    asyncio.run(exercise())


def test_bulk_renames_leave_offline_targets_pending_and_retry(queued_renames, tmp_path):
    registry_path, roots, _, _, _ = queued_renames
    roots[2].rename(tmp_path / "offline")

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_rename_jobs(app, pilot)
            await open_bulk_renames(app, pilot)
            await confirm_bulk_renames(app, pilot)
            assert "2 job(s) have 2 pending target(s)" in str(
                app.screen.query_one("#rename-jobs-status", Static).content
            )
            (tmp_path / "offline").rename(roots[2])
            await open_bulk_renames(app, pilot)
            await confirm_bulk_renames(app, pilot)
            assert "0 job(s) have 0 pending target(s)" in str(
                app.screen.query_one("#rename-jobs-status", Static).content
            )
            assert (roots[2] / "new.jpg").exists()
            assert (roots[2] / "destination" / "second.jpg").exists()

    asyncio.run(exercise())


def test_rename_jobs_resume_and_confirm_offline_targets(rename_job, tmp_path):
    registry_path, roots, rename_id = rename_job

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_rename_jobs(app, pilot)
            assert app.screen.preview.status == "local_pending"
            assert app.screen.query_one("#rename-jobs-apply-pending").disabled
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


@pytest.fixture
def pending_copies(pending_copy, tmp_path):
    registry_path, roots, source, first = pending_copy
    registry = CloneRegistry(registry_path)
    second_source = tmp_path / "second.jpg"
    second_source.write_bytes(b"second")
    second = clone_copy.start_copy(registry, "Photos", 2, second_source, "second.jpg")
    cancelled_source = tmp_path / "cancelled.jpg"
    cancelled_source.write_bytes(b"cancelled")
    cancelled = clone_copy.start_copy(registry, "Photos", 1, cancelled_source, "cancelled.jpg")
    with registry.conn:
        registry.conn.execute("INSERT INTO clone_job_cancellations VALUES (?)", (cancelled,))
    queued_source = tmp_path / "queued.jpg"
    queued_source.write_bytes(b"queued")
    queued = clone_copy.start_copy(registry, "Photos", 1, queued_source, "queued.jpg")
    clone_copy.finish_copy(registry, queued)
    registry.close()
    return registry_path, roots, source, first, second, cancelled, queued


async def open_bulk_copies(app, pilot):
    await pilot.click("#copy-jobs-resume-pending")
    await app.workers.wait_for_complete()
    await pilot.pause()
    assert isinstance(app.screen, ConfirmBulkCopyResumeScreen)


async def confirm_bulk_copies(app, pilot):
    await pilot.click("#confirm-bulk-copy")
    await app.workers.wait_for_complete()
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize("after_queue", [False, True])
def test_copy_recovery_can_pause_and_resume(pending_copies, monkeypatch, bulk, after_queue):
    registry_path, roots, _, first, second, _, _ = pending_copies
    finish = clone_copy.finish_copy
    entered, release = threading.Event(), threading.Event()

    def gated_finish(registry, copy_id, *args, **kwargs):
        progress = kwargs["progress"]

        def gated_progress(message):
            if not entered.is_set() and (not after_queue or message.startswith("Verified the copy")):
                entered.set()
                if not release.wait(10):
                    raise TimeoutError("Pause test timed out")
            progress(message)

        kwargs["progress"] = gated_progress
        return finish(registry, copy_id, *args, **kwargs)

    monkeypatch.setattr(clone_copy, "finish_copy", gated_finish)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_copy_jobs(app, pilot)
            if bulk:
                await open_bulk_copies(app, pilot)
                await pilot.click("#confirm-bulk-copy")
            else:
                await pilot.click("#copy-jobs-apply")
                await pilot.click("#copy-resume-confirm")
            try:
                assert await asyncio.to_thread(entered.wait, 5)
                await pilot.click("#copy-jobs-pause")
            finally:
                release.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            status = str(app.screen.query_one("#copy-jobs-status", Static).content)
            assert "Paused" in status and "Copies and Jobs" in status
            if bulk:
                assert ("Paused after 1/2" if after_queue else "Paused after 0/2") in status
            registry = CloneRegistry(registry_path)
            try:
                assert clone_copy.describe_copy(registry, first)["status"] == (
                    "queued" if after_queue else "pending"
                )
                assert clone_copy.describe_copy(registry, second)["status"] == "pending"
            finally:
                registry.close()
            monkeypatch.setattr(clone_copy, "finish_copy", finish)
            await open_bulk_copies(app, pilot)
            await confirm_bulk_copies(app, pilot)
            assert (roots[0] / "photo.jpg").read_bytes() == b"photo data"
            assert (roots[1] / "second.jpg").read_bytes() == b"second"

    asyncio.run(exercise())


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_bulk_copy_recovery_reviews_exact_jobs_and_excludes_cancelled(pending_copies, tmp_path, size):
    registry_path, roots, source, first, second, cancelled, queued = pending_copies

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=size) as pilot:
            await open_copy_jobs(app, pilot)
            await open_bulk_copies(app, pilot)
            assert [preview.id for preview in app.screen.previews] == [first, second]
            details = str(app.screen.query_one("#bulk-copy-details", Static).content)
            assert all(value in details for value in (first, second, "photo.jpg", "second.jpg", str(roots[1])))
            assert cancelled not in details and queued not in details
            await pilot.press("escape")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not (roots[0] / "photo.jpg").exists()
            await open_bulk_copies(app, pilot)
            later_source = tmp_path / "later.jpg"
            later_source.write_bytes(b"later")
            registry = CloneRegistry(registry_path)
            later = clone_copy.start_copy(registry, "Photos", 1, later_source, "later.jpg")
            registry.close()
            await confirm_bulk_copies(app, pilot)
            assert "Resumed 2/2 copy job(s)" in str(app.screen.query_one("#copy-jobs-status", Static).content)
            assert (roots[0] / "photo.jpg").read_bytes() == source.read_bytes() == b"photo data"
            assert (roots[1] / "second.jpg").read_bytes() == b"second"
            assert not (roots[1] / "photo.jpg").exists()
            assert not (roots[0] / "second.jpg").exists()
            assert not (roots[0] / "cancelled.jpg").exists()
            assert not (roots[0] / "later.jpg").exists()
            registry = CloneRegistry(registry_path)
            try:
                assert clone_copy.describe_copy(registry, later)["status"] == "pending"
                assert {job["id"] for job in clone_queue.jobs(registry)} == {first, second, queued}
            finally:
                registry.close()

    asyncio.run(exercise())


@pytest.mark.parametrize("change", ["mapping", "copy", "cancellation"])
def test_bulk_copy_recovery_rechecks_all_previews(pending_copies, tmp_path, change):
    registry_path, roots, _, _, second, _, _ = pending_copies

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_copy_jobs(app, pilot)
            await open_bulk_copies(app, pilot)
            registry = CloneRegistry(registry_path)
            if change == "mapping":
                roots[1].rename(tmp_path / "remounted")
                registry.map_drive(tmp_path / "remounted")
            elif change == "copy":
                with registry.conn:
                    registry.conn.execute("UPDATE clone_copies SET digest=? WHERE id=?", ("0" * 64, second))
            else:
                with registry.conn:
                    registry.conn.execute("INSERT INTO clone_job_cancellations VALUES (?)", (second,))
            registry.close()
            await confirm_bulk_copies(app, pilot)
            status = str(app.screen.query_one("#copy-jobs-status", Static).content)
            assert "Stopped after 0/2" in status and "changed since preview" in status
            assert not (roots[0] / "photo.jpg").exists()

    asyncio.run(exercise())


def test_bulk_copy_recovery_stops_at_conflict_and_retries(pending_copies):
    registry_path, roots, _, first, second, _, _ = pending_copies
    (roots[1] / "second.jpg").write_bytes(b"keep")

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_copy_jobs(app, pilot)
            await open_bulk_copies(app, pilot)
            await confirm_bulk_copies(app, pilot)
            status = str(app.screen.query_one("#copy-jobs-status", Static).content)
            assert "Stopped after 1/2" in status and "already queued" in status
            assert (roots[0] / "photo.jpg").read_bytes() == b"photo data"
            assert (roots[1] / "second.jpg").read_bytes() == b"keep"
            registry = CloneRegistry(registry_path)
            try:
                assert clone_copy.describe_copy(registry, first)["status"] == "queued"
                assert clone_copy.describe_copy(registry, second)["status"] == "pending"
            finally:
                registry.close()
            (roots[1] / "second.jpg").unlink()
            await open_bulk_copies(app, pilot)
            assert [preview.id for preview in app.screen.previews] == [second]
            await confirm_bulk_copies(app, pilot)
            assert (roots[1] / "second.jpg").read_bytes() == b"second"

    asyncio.run(exercise())


def test_bulk_copy_recovery_rechecks_cancellation_during_batch(pending_copies, monkeypatch):
    registry_path, roots, _, first, second, _, _ = pending_copies
    finish = clone_copy.finish_copy

    def cancel_next(registry, copy_id, *args, **kwargs):
        result = finish(registry, copy_id, *args, **kwargs)
        if copy_id == first:
            with registry.conn:
                registry.conn.execute("INSERT INTO clone_job_cancellations VALUES (?)", (second,))
        return result

    monkeypatch.setattr(clone_copy, "finish_copy", cancel_next)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_copy_jobs(app, pilot)
            await open_bulk_copies(app, pilot)
            await confirm_bulk_copies(app, pilot)
            status = str(app.screen.query_one("#copy-jobs-status", Static).content)
            assert "Stopped after 1/2" in status and "changed since preview" in status
            assert (roots[0] / "photo.jpg").exists()
            assert not (roots[1] / "second.jpg").exists()

    asyncio.run(exercise())


def test_bulk_copy_recovery_retries_after_publish_before_queue(pending_copies, monkeypatch):
    registry_path, roots, _, first, second, _, queued = pending_copies
    insert_job = clone_queue._insert_job

    def interrupt(registry, job_id, *args, **kwargs):
        if job_id == second:
            raise CloneError("simulated failure before queueing")
        return insert_job(registry, job_id, *args, **kwargs)

    monkeypatch.setattr(clone_queue, "_insert_job", interrupt)

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_copy_jobs(app, pilot)
            await open_bulk_copies(app, pilot)
            await confirm_bulk_copies(app, pilot)
            status = str(app.screen.query_one("#copy-jobs-status", Static).content)
            assert "Stopped after 1/2" in status and "may be partial, complete, or already queued" in status
            assert (roots[1] / "second.jpg").read_bytes() == b"second"
            registry = CloneRegistry(registry_path)
            try:
                assert clone_copy.describe_copy(registry, second)["status"] == "pending"
                assert {job["id"] for job in clone_queue.jobs(registry)} == {first, queued}
            finally:
                registry.close()
            monkeypatch.setattr(clone_queue, "_insert_job", insert_job)
            await open_bulk_copies(app, pilot)
            assert [preview.id for preview in app.screen.previews] == [second]
            await confirm_bulk_copies(app, pilot)
            registry = CloneRegistry(registry_path)
            try:
                assert {job["id"] for job in clone_queue.jobs(registry)} == {first, second, queued}
            finally:
                registry.close()

    asyncio.run(exercise())


def test_bulk_copy_recovery_leaves_offline_destination_pending(pending_copies, tmp_path):
    registry_path, roots, _, first, second, _, _ = pending_copies
    roots[1].rename(tmp_path / "offline")

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_copy_jobs(app, pilot)
            await open_bulk_copies(app, pilot)
            await confirm_bulk_copies(app, pilot)
            assert "Stopped after 1/2" in str(app.screen.query_one("#copy-jobs-status", Static).content)
            assert (roots[0] / "photo.jpg").exists()
            (tmp_path / "offline").rename(roots[1])
            await open_bulk_copies(app, pilot)
            assert [preview.id for preview in app.screen.previews] == [second]
            await confirm_bulk_copies(app, pilot)
            assert (roots[1] / "second.jpg").exists()
            registry = CloneRegistry(registry_path)
            try:
                assert {first, second}.issubset({job["id"] for job in clone_queue.jobs(registry)})
            finally:
                registry.close()

    asyncio.run(exercise())


def test_copy_jobs_show_cancelled_propagation(pending_copy):
    registry_path, roots, source, copy_id = pending_copy
    registry = CloneRegistry(registry_path)
    with registry.conn:
        registry.conn.execute("INSERT INTO clone_job_cancellations VALUES (?)", (copy_id,))
    registry.close()

    async def exercise():
        app = DsyncApp(registry_path)
        async with app.run_test(size=(120, 40)) as pilot:
            await open_copy_jobs(app, pilot)
            assert app.screen.query_one("#copy-jobs-apply").disabled
            assert app.screen.query_one("#copy-jobs-resume-pending").disabled
            assert "propagation job was cancelled" in str(app.screen.query_one("#copy-jobs-details", Static).content)
            assert not (roots[0] / "photo.jpg").exists()
            assert source.read_bytes() == b"photo data"

    asyncio.run(exercise())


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
