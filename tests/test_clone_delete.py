import os

import pytest
from typer.testing import CliRunner

from dsync import clone_copy, clone_delete, clone_queue, clone_rename
from dsync.cli import app
from dsync.clones import CloneError, CloneRegistry
from dsync.inventory import initialize


@pytest.fixture
def deletion_environment(tmp_path):
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b", "c")]
    name = ".dsync-quarantine-" + "a" * 32 + "--photo.jpg"
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
        (root / name).write_bytes(b"photo data")
    yield registry, roots, name
    registry.close()


def test_deletion_queues_without_changes_and_deletes_matching_copies(deletion_environment):
    registry, roots, name = deletion_environment
    job = clone_delete.queue_deletion(registry, "Photos", 1, name)
    assert all((root / name).read_bytes() == b"photo data" for root in roots)
    assert [row["status"] for row in clone_delete.targets(registry, job)] == ["pending"] * 3
    assert clone_delete.apply_deletion(registry, job) == 0
    assert all(not (root / name).exists() for root in roots)
    assert [row["status"] for row in clone_delete.targets(registry, job)] == ["completed"] * 3
    assert clone_delete.apply_deletion(registry, job) == 0


def test_ordinary_deletion_queues_without_changes_and_deletes_matching_copies(deletion_environment):
    registry, roots, _ = deletion_environment
    for root in roots:
        (root / "photo.jpg").write_bytes(b"photo data")
    job = clone_delete.queue_deletion(registry, "Photos", 1, "photo.jpg", ordinary=True)
    deletion = clone_delete.describe_deletion(registry, job)
    assert deletion["path"] == deletion["original_path"] == "photo.jpg"
    assert all((root / "photo.jpg").read_bytes() == b"photo data" for root in roots)
    assert [row["status"] for row in clone_delete.targets(registry, job)] == ["pending"] * 3
    assert clone_delete.apply_deletion(registry, job) == 0
    assert all(not (root / "photo.jpg").exists() for root in roots)


def test_ordinary_deletion_rejects_changed_copy(deletion_environment):
    registry, roots, _ = deletion_environment
    for root in roots:
        (root / "photo.jpg").write_bytes(b"photo data")
    job = clone_delete.queue_deletion(registry, "Photos", 1, "photo.jpg", ordinary=True)
    (roots[1] / "photo.jpg").write_bytes(b"different")
    with pytest.raises(CloneError, match="contents differ"):
        clone_delete.apply_deletion(registry, job)
    assert (roots[1] / "photo.jpg").read_bytes() == b"different"


def test_ordinary_deletion_queue_rejects_digest_changed_since_review(deletion_environment):
    registry, roots, _ = deletion_environment
    for root in roots:
        (root / "photo.jpg").write_bytes(b"photo data")
    with pytest.raises(CloneError, match="contents changed since preview"):
        clone_delete.queue_deletion(
            registry, "Photos", 1, "photo.jpg", ordinary=True, expected_digest="0" * 64
        )
    assert not clone_delete.deletions(registry)
    assert all((root / "photo.jpg").read_bytes() == b"photo data" for root in roots)


def test_ordinary_deletion_does_not_unlink_a_recreated_path(deletion_environment):
    registry, roots, _ = deletion_environment
    for root in roots:
        (root / "photo.jpg").write_bytes(b"photo data")
    job = clone_delete.queue_deletion(registry, "Photos", 1, "photo.jpg", ordinary=True)

    def recreate_after_staging(message):
        if message.startswith("Checking staged target"):
            (roots[0] / "photo.jpg").write_bytes(b"new file")

    with pytest.raises(CloneError, match="original name exists"):
        clone_delete.apply_deletion(registry, job, progress=recreate_after_staging)
    assert (roots[0] / "photo.jpg").read_bytes() == b"new file"
    staged = clone_delete.describe_deletion(registry, job)["staging_path"]
    assert (roots[0] / staged).read_bytes() == b"photo data"


def test_deletion_keeps_offline_or_missing_targets_pending(deletion_environment, tmp_path):
    registry, roots, name = deletion_environment
    job = clone_delete.queue_deletion(registry, "Photos", 1, name)
    offline = tmp_path / "offline"
    roots[2].rename(offline)
    (roots[1] / name).unlink()
    assert clone_delete.apply_deletion(registry, job) == 2
    assert (offline / name).exists()
    (roots[1] / name).write_bytes(b"photo data")
    offline.rename(roots[2])
    assert clone_delete.apply_deletion(registry, job) == 0


def test_deletion_stops_on_different_content_or_recreated_original(deletion_environment):
    registry, roots, name = deletion_environment
    job = clone_delete.queue_deletion(registry, "Photos", 1, name)
    (roots[1] / name).write_bytes(b"different")
    with pytest.raises(CloneError, match="contents differ"):
        clone_delete.apply_deletion(registry, job)
    assert not (roots[0] / name).exists()
    assert (roots[1] / name).read_bytes() == b"different"
    assert (roots[2] / name).exists()
    (roots[1] / name).write_bytes(b"photo data")
    (roots[1] / "photo.jpg").write_bytes(b"new")
    with pytest.raises(CloneError, match="original name exists"):
        clone_delete.apply_deletion(registry, job)
    assert (roots[1] / name).exists() and (roots[1] / "photo.jpg").read_bytes() == b"new"


def test_deletion_recovers_after_staging_before_journal_update(deletion_environment, monkeypatch):
    registry, roots, name = deletion_environment
    job = clone_delete.queue_deletion(registry, "Photos", 1, name)
    stage = clone_delete.describe_deletion(registry, job)["staging_path"]
    rename_one = clone_rename._rename_one

    def interrupt(*args, **kwargs):
        rename_one(*args, **kwargs)
        raise OSError("interrupted after staging")

    with monkeypatch.context() as patch:
        patch.setattr(clone_rename, "_rename_one", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            clone_delete.apply_deletion(registry, job)
    assert not (roots[0] / name).exists()
    assert (roots[0] / stage).read_bytes() == b"photo data"
    assert clone_delete.targets(registry, job)[0]["status"] == "pending"
    assert clone_delete.apply_deletion(registry, job) == 0
    assert not (roots[0] / stage).exists()


def test_deletion_reports_uncertain_outcome_after_unlink_before_journal_update(deletion_environment, monkeypatch):
    registry, roots, name = deletion_environment
    job = clone_delete.queue_deletion(registry, "Photos", 1, name)
    stage = clone_delete.describe_deletion(registry, job)["staging_path"]
    unlink = os.unlink

    def interrupt(*args, **kwargs):
        unlink(*args, **kwargs)
        raise OSError("interrupted after unlink")

    with monkeypatch.context() as patch:
        patch.setattr("dsync.clone_delete.os.unlink", interrupt)
        patch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {interrupt})
        with pytest.raises(CloneError, match="Deletion may have completed"):
            clone_delete.apply_deletion(registry, job)
    assert not (roots[0] / name).exists() and not (roots[0] / stage).exists()
    assert clone_delete.targets(registry, job)[0]["status"] == "staged"
    with pytest.raises(CloneError, match="deletion may have completed"):
        clone_delete.apply_deletion(registry, job)
    assert clone_delete.targets(registry, job)[0]["status"] == "staged"
    target_id = clone_delete.targets(registry, job)[0]["id"]
    (roots[0] / "photo.jpg").write_bytes(b"new")
    with pytest.raises(CloneError, match="still exists"):
        clone_delete.reconcile_missing(registry, job, target_id)
    (roots[0] / "photo.jpg").unlink()
    clone_delete.reconcile_missing(registry, job, target_id)
    assert clone_delete.apply_deletion(registry, job) == 0


def test_pending_deletion_blocks_conflicting_operations_and_member_removal(deletion_environment, tmp_path):
    registry, roots, name = deletion_environment
    job = clone_delete.queue_deletion(registry, "Photos", 1, name)
    member = registry.members("Photos")[0]
    with pytest.raises(CloneError, match="pending deletion"):
        clone_queue.add_file(registry, "Photos", 1, name)
    with pytest.raises(CloneError, match="pending deletion"):
        clone_rename.start_file_rename(registry, "Photos", 1, name, "other")
    source = tmp_path / "source"
    source.write_bytes(b"other")
    with pytest.raises(CloneError, match="pending deletion"):
        clone_copy.start_copy(registry, "Photos", 1, source, "photo.jpg")
    with pytest.raises(CloneError, match="deletion"):
        registry.check_member_removal("Photos", member["drive_id"], member["relative_path"])
    assert all((root / name).exists() for root in roots)
    assert clone_delete.describe_deletion(registry, job)["path"] == name


def test_deletion_requires_quarantine_and_refuses_existing_original(deletion_environment):
    registry, roots, name = deletion_environment
    with pytest.raises(CloneError, match="Only a quarantined"):
        clone_delete.queue_deletion(registry, "Photos", 1, "photo.jpg")
    (roots[0] / "photo.jpg").write_text("new")
    with pytest.raises(CloneError, match="original name exists"):
        clone_delete.queue_deletion(registry, "Photos", 1, name)
    assert not clone_delete.deletions(registry)


def test_cancel_deletion_requires_online_unstaged_members_and_releases_paths(deletion_environment, tmp_path):
    registry, roots, name = deletion_environment
    job = clone_delete.queue_deletion(registry, "Photos", 1, name)
    extra = tmp_path / "extra"
    extra.mkdir()
    initialize(extra, "extra")
    with pytest.raises(CloneError, match="pending deletion"):
        registry.add_member("Photos", extra, extra)
    offline = tmp_path / "offline"
    roots[2].rename(offline)
    with pytest.raises(CloneError, match="Cannot access"):
        clone_delete.cancel_deletion(registry, job)
    offline.rename(roots[2])
    clone_delete.cancel_deletion(registry, job)
    assert clone_delete.describe_deletion(registry, job)["cancelled"]
    with pytest.raises(CloneError, match="cancelled"):
        clone_delete.apply_deletion(registry, job)
    assert all((root / name).exists() for root in roots)
    registry.add_member("Photos", extra, extra)
    assert len(clone_delete.targets(registry, job)) == 3


def test_cancel_deletion_rejects_unjournaled_staging(deletion_environment, monkeypatch):
    registry, roots, name = deletion_environment
    job = clone_delete.queue_deletion(registry, "Photos", 1, name)
    stage = clone_delete.describe_deletion(registry, job)["staging_path"]
    rename_one = clone_rename._rename_one

    def interrupt(*args, **kwargs):
        rename_one(*args, **kwargs)
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(clone_rename, "_rename_one", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            clone_delete.apply_deletion(registry, job)
    with pytest.raises(CloneError, match="staging file exists"):
        clone_delete.cancel_deletion(registry, job)
    assert (roots[0] / stage).exists()


def test_cli_queue_and_apply_require_separate_confirmation(deletion_environment, tmp_path, monkeypatch):
    registry, roots, name = deletion_environment
    monkeypatch.setattr("dsync.cli._registry", lambda: CloneRegistry(tmp_path / "state.sqlite3"))
    runner = CliRunner()
    args = ["clones", "delete-queue", "Photos", "1", name]
    preview = runner.invoke(app, args)
    assert preview.exit_code == 0, preview.output
    assert "Preview only" in preview.output
    assert not clone_delete.deletions(registry)
    queued = runner.invoke(app, [*args, "--queue"])
    assert queued.exit_code == 0, queued.output
    job = clone_delete.deletions(registry)[0]["id"]
    assert all((root / name).exists() for root in roots)
    listing = runner.invoke(app, ["clones", "delete-list"])
    assert listing.exit_code == 0 and job in listing.output
    declined = runner.invoke(app, ["clones", "delete-apply", job], input="no\n")
    assert declined.exit_code == 0, declined.output
    assert all((root / name).exists() for root in roots)
    accepted = runner.invoke(app, ["clones", "delete-apply", job], input="DELETE\n")
    assert accepted.exit_code == 0, accepted.output
    assert all(not (root / name).exists() for root in roots)


def test_missing_parent_is_pending_and_symlinks_are_never_deleted(deletion_environment):
    registry, roots, name = deletion_environment
    for root in roots:
        (root / "sub").mkdir()
        (root / name).rename(root / "sub" / name)
    job = clone_delete.queue_deletion(registry, "Photos", 1, f"sub/{name}")
    (roots[1] / "sub" / name).unlink()
    (roots[1] / "sub").rmdir()
    (roots[2] / "sub" / name).unlink()
    (roots[2] / "sub" / name).symlink_to(roots[0] / "sub" / name)
    with pytest.raises((CloneError, OSError)):
        clone_delete.apply_deletion(registry, job)
    assert not (roots[0] / "sub" / name).exists()
    assert (roots[2] / "sub" / name).is_symlink()
    assert [row["status"] for row in clone_delete.targets(registry, job)] == [
        "completed", "pending", "pending"
    ]


def test_cli_cancel_requires_confirmation(deletion_environment, tmp_path, monkeypatch):
    registry, roots, name = deletion_environment
    job = clone_delete.queue_deletion(registry, "Photos", 1, name)
    monkeypatch.setattr("dsync.cli._registry", lambda: CloneRegistry(tmp_path / "state.sqlite3"))
    runner = CliRunner()
    declined = runner.invoke(app, ["clones", "delete-cancel", job], input="n\n")
    assert declined.exit_code == 0, declined.output
    assert not clone_delete.describe_deletion(registry, job)["cancelled"]
    accepted = runner.invoke(app, ["clones", "delete-cancel", job], input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert clone_delete.describe_deletion(registry, job)["cancelled"]
    assert all((root / name).exists() for root in roots)


def test_stopping_after_staging_leaves_resumable_job(deletion_environment):
    registry, roots, name = deletion_environment
    job = clone_delete.queue_deletion(registry, "Photos", 1, name)
    stage = clone_delete.describe_deletion(registry, job)["staging_path"]

    class Stop(Exception):
        pass

    def stop_after_staging(message):
        if message.startswith("Checking staged"):
            raise Stop()

    with pytest.raises(Stop):
        clone_delete.apply_deletion(registry, job, progress=stop_after_staging)
    assert (roots[0] / stage).read_bytes() == b"photo data"
    assert clone_delete.targets(registry, job)[0]["status"] == "staged"
    assert clone_delete.apply_deletion(registry, job) == 0


def test_stopping_during_post_rename_verification_leaves_resumable_staging(deletion_environment):
    registry, roots, name = deletion_environment
    job = clone_delete.queue_deletion(registry, "Photos", 1, name)
    stage = clone_delete.describe_deletion(registry, job)["staging_path"]
    calls = 0

    class Stop(Exception):
        pass

    def checkpoint():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise Stop()

    with pytest.raises(Stop):
        clone_delete.apply_deletion(registry, job, checkpoint=checkpoint)
    assert (roots[0] / stage).read_bytes() == b"photo data"
    assert clone_delete.targets(registry, job)[0]["status"] == "pending"
    assert clone_delete.apply_deletion(registry, job) == 0


def test_portable_deletion_import_does_not_trust_remote_completion(deletion_environment, tmp_path):
    registry, roots, name = deletion_environment
    job = clone_delete.queue_deletion(registry, "Photos", 1, name)
    set_export, job_export = tmp_path / "sets.json", tmp_path / "deletion.json"
    registry.export_file(set_export)
    assert clone_delete.apply_deletion(registry, job) == 0
    clone_delete.export_deletion(registry, job, job_export)
    remote = CloneRegistry(tmp_path / "remote.sqlite3")
    try:
        remote.import_file(set_export)
        for root in roots:
            remote.map_drive(root)
        assert clone_delete.import_deletion(remote, job_export) == job
        assert [row["status"] for row in clone_delete.targets(remote, job)] == ["pending"] * 3
        assert clone_delete.apply_deletion(remote, job) == 3
        assert clone_delete.import_deletion(remote, job_export) == job
        assert all(not (root / name).exists() for root in roots)
    finally:
        remote.close()


def test_portable_ordinary_deletion_round_trip(deletion_environment, tmp_path):
    import json

    registry, roots, _ = deletion_environment
    for root in roots:
        (root / "photo.jpg").write_bytes(b"photo data")
    job = clone_delete.queue_deletion(registry, "Photos", 1, "photo.jpg", ordinary=True)
    set_export, job_export = tmp_path / "sets.json", tmp_path / "deletion.json"
    registry.export_file(set_export)
    clone_delete.export_deletion(registry, job, job_export)
    assert json.loads(job_export.read_text())["deletion"]["kind"] == "ordinary"
    remote = CloneRegistry(tmp_path / "remote.sqlite3")
    try:
        remote.import_file(set_export)
        for root in roots:
            remote.map_drive(root)
        assert clone_delete.import_deletion(remote, job_export) == job
        assert all((root / "photo.jpg").read_bytes() == b"photo data" for root in roots)
        assert clone_delete.apply_deletion(remote, job) == 0
        assert all(not (root / "photo.jpg").exists() for root in roots)
    finally:
        remote.close()


def test_portable_cancellation_requires_acceptance_and_rejects_staging(deletion_environment, tmp_path):
    registry, roots, name = deletion_environment
    job = clone_delete.queue_deletion(registry, "Photos", 1, name)
    set_export = tmp_path / "sets.json"
    active_export, cancelled_export = tmp_path / "active.json", tmp_path / "cancelled.json"
    registry.export_file(set_export)
    clone_delete.export_deletion(registry, job, active_export)
    remote = CloneRegistry(tmp_path / "remote.sqlite3")
    try:
        remote.import_file(set_export)
        for root in roots:
            remote.map_drive(root)
        clone_delete.import_deletion(remote, active_export)
        clone_delete.cancel_deletion(registry, job)
        clone_delete.export_deletion(registry, job, cancelled_export)
        with pytest.raises(CloneError, match="explicitly accept"):
            clone_delete.import_deletion(remote, cancelled_export)
        stage = clone_delete.describe_deletion(remote, job)["staging_path"]
        (roots[0] / name).rename(roots[0] / stage)
        with pytest.raises(CloneError, match="staging file exists"):
            clone_delete.import_deletion(remote, cancelled_export, accept_cancellation=True)
        assert not clone_delete.describe_deletion(remote, job)["cancelled"]
        (roots[0] / stage).rename(roots[0] / name)
        clone_delete.import_deletion(remote, cancelled_export, accept_cancellation=True)
        assert clone_delete.describe_deletion(remote, job)["cancelled"]
        with pytest.raises(CloneError, match="stale active export"):
            clone_delete.import_deletion(remote, active_export)
        assert all((root / name).exists() for root in roots)
    finally:
        remote.close()


def test_portable_deletion_rejects_modified_paths(deletion_environment, tmp_path):
    import json

    registry, roots, name = deletion_environment
    job = clone_delete.queue_deletion(registry, "Photos", 1, name)
    path = tmp_path / "deletion.json"
    clone_delete.export_deletion(registry, job, path)
    data = json.loads(path.read_text())
    data["deletion"]["staging_path"] = "other"
    path.write_text(json.dumps(data))
    with pytest.raises(CloneError, match="Invalid quarantine, original, or staging"):
        clone_delete.import_deletion(registry, path)
    assert all((root / name).exists() for root in roots)


def test_portable_deletion_cli_requires_accepting_cancellation(deletion_environment, tmp_path, monkeypatch):
    registry, roots, name = deletion_environment
    job = clone_delete.queue_deletion(registry, "Photos", 1, name)
    clone_delete.cancel_deletion(registry, job)
    set_export, job_export = tmp_path / "sets.json", tmp_path / "deletion.json"
    registry.export_file(set_export)
    runner = CliRunner()
    monkeypatch.setattr("dsync.cli._registry", lambda: CloneRegistry(tmp_path / "state.sqlite3"))
    exported = runner.invoke(app, ["clones", "delete-export", job, str(job_export)])
    assert exported.exit_code == 0, exported.output
    remote = CloneRegistry(tmp_path / "remote.sqlite3")
    remote.import_file(set_export)
    for root in roots:
        remote.map_drive(root)
    remote.close()
    monkeypatch.setattr("dsync.cli._registry", lambda: CloneRegistry(tmp_path / "remote.sqlite3"))
    declined = runner.invoke(app, ["clones", "delete-import", str(job_export)])
    assert declined.exit_code == 1 and "explicitly accept" in declined.output
    accepted = runner.invoke(app, ["clones", "delete-import", str(job_export), "--accept-cancellation"])
    assert accepted.exit_code == 0, accepted.output
    assert "no files were deleted" in accepted.output
    assert all((root / name).exists() for root in roots)


def test_reconcile_missing_pending_target_requires_all_names_absent(deletion_environment):
    registry, roots, name = deletion_environment
    job = clone_delete.queue_deletion(registry, "Photos", 1, name)
    target = clone_delete.targets(registry, job)[0]["id"]
    with pytest.raises(CloneError, match="still exists"):
        clone_delete.reconcile_missing(registry, job, target)
    (roots[0] / name).unlink()
    clone_delete.reconcile_missing(registry, job, target)
    assert clone_delete.targets(registry, job)[0]["status"] == "completed"
    assert clone_delete.apply_deletion(registry, job) == 0


def test_reconcile_rejects_cancelled_job(deletion_environment):
    registry, roots, name = deletion_environment
    job = clone_delete.queue_deletion(registry, "Photos", 1, name)
    target = clone_delete.targets(registry, job)[0]["id"]
    clone_delete.cancel_deletion(registry, job)
    (roots[0] / name).unlink()
    with pytest.raises(CloneError, match="cancelled"):
        clone_delete.reconcile_missing(registry, job, target)
