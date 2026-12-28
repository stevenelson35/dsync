import os
import json
import shutil

import pytest
from typer.testing import CliRunner

from dsync import clone_directory_delete, clone_queue
from dsync.cli import app
from dsync.clones import CloneError, CloneRegistry
from dsync.inventory import initialize


@pytest.fixture
def directory_deletion_environment(tmp_path):
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b", "c")]
    name = ".dsync-quarantine-" + "a" * 32 + "--event"
    for root in roots:
        root.mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root)
        tree = root / name
        (tree / "empty").mkdir(parents=True)
        (tree / "raw").mkdir()
        (tree / "photo.jpg").write_bytes(b"photo data")
        (tree / "raw" / "image.bin").write_bytes(b"raw data")
    yield registry, roots, name
    registry.close()


def test_directory_deletion_queues_without_changes_and_deletes_matching_trees(directory_deletion_environment):
    registry, roots, name = directory_deletion_environment
    job = clone_directory_delete.queue_directory_deletion(registry, "Photos", 1, name)
    assert all((root / name / "photo.jpg").read_bytes() == b"photo data" for root in roots)
    assert [row["status"] for row in clone_directory_delete.directory_deletion_targets(registry, job)] == [
        "pending"
    ] * 3
    assert clone_directory_delete.apply_directory_deletion(registry, job) == 0
    assert all(not (root / name).exists() for root in roots)
    assert [row["status"] for row in clone_directory_delete.directory_deletion_targets(registry, job)] == [
        "completed"
    ] * 3
    assert clone_directory_delete.apply_directory_deletion(registry, job) == 0


def test_directory_deletion_refuses_changed_tree_and_preserves_mismatch(directory_deletion_environment):
    registry, roots, name = directory_deletion_environment
    job = clone_directory_delete.queue_directory_deletion(registry, "Photos", 1, name)
    (roots[1] / name / "photo.jpg").write_bytes(b"changed")
    with pytest.raises(CloneError, match="differs from the queued operation"):
        clone_directory_delete.apply_directory_deletion(registry, job)
    assert not (roots[0] / name).exists()
    assert (roots[1] / name / "photo.jpg").read_bytes() == b"changed"
    assert (roots[2] / name).exists()
    targets = clone_directory_delete.directory_deletion_targets(registry, job)
    assert [target["status"] for target in targets] == ["completed", "pending", "pending"]


def test_directory_deletion_rejects_symlinks_and_recreated_original(directory_deletion_environment):
    registry, roots, name = directory_deletion_environment
    job = clone_directory_delete.queue_directory_deletion(registry, "Photos", 1, name)
    (roots[0] / name / "link").symlink_to(roots[0] / "outside")
    with pytest.raises(CloneError):
        clone_directory_delete.apply_directory_deletion(registry, job)
    assert (roots[0] / name / "link").is_symlink()
    (roots[0] / name / "link").unlink()
    (roots[0] / "event").mkdir()
    with pytest.raises(CloneError, match="original directory name exists"):
        clone_directory_delete.apply_directory_deletion(registry, job)
    assert (roots[0] / name / "photo.jpg").exists()


def test_directory_deletion_recovers_after_unjournaled_stage_rename(directory_deletion_environment, monkeypatch):
    registry, roots, name = directory_deletion_environment
    job = clone_directory_delete.queue_directory_deletion(registry, "Photos", 1, name)
    staged = clone_directory_delete.describe_directory_deletion(registry, job)["staging_path"]
    rename = clone_directory_delete.rename_noreplace

    def interrupt(*args, **kwargs):
        rename(*args, **kwargs)
        raise OSError("interrupted after stage")

    with monkeypatch.context() as patch:
        patch.setattr(clone_directory_delete, "rename_noreplace", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            clone_directory_delete.apply_directory_deletion(registry, job)
    assert (roots[0] / staged / "photo.jpg").read_bytes() == b"photo data"
    assert clone_directory_delete.directory_deletion_targets(registry, job)[0]["status"] == "pending"
    assert clone_directory_delete.apply_directory_deletion(registry, job) == 0
    assert not (roots[0] / staged).exists()


def test_directory_deletion_resumes_partial_staged_tree(directory_deletion_environment, monkeypatch):
    registry, roots, name = directory_deletion_environment
    job = clone_directory_delete.queue_directory_deletion(registry, "Photos", 1, name)
    staged = clone_directory_delete.describe_directory_deletion(registry, job)["staging_path"]
    unlink = os.unlink
    interrupted = False

    def interrupt_once(path, *args, **kwargs):
        nonlocal interrupted
        unlink(path, *args, **kwargs)
        if kwargs.get("dir_fd") is not None and not interrupted:
            interrupted = True
            raise OSError("interrupted during tree removal")

    with monkeypatch.context() as patch:
        patch.setattr("dsync.tui_local_delete.os.unlink", interrupt_once)
        patch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {interrupt_once})
        with pytest.raises(OSError, match="interrupted"):
            clone_directory_delete.apply_directory_deletion(registry, job)
    assert (roots[0] / staged).is_dir()
    assert clone_directory_delete.directory_deletion_targets(registry, job)[0]["status"] == "staged"
    with pytest.raises(CloneError, match="unstaged"):
        clone_directory_delete.cancel_directory_deletion(registry, job)
    assert clone_directory_delete.apply_directory_deletion(registry, job) == 0
    assert not (roots[0] / staged).exists()
    assert not (roots[0] / name).exists()


def test_pending_directory_deletion_blocks_conflicts_and_can_be_cancelled(directory_deletion_environment):
    registry, roots, name = directory_deletion_environment
    job = clone_directory_delete.queue_directory_deletion(registry, "Photos", 1, name)
    with pytest.raises(CloneError, match="pending clone-directory deletion"):
        clone_queue.add_file(registry, "Photos", 1, f"{name}/photo.jpg")
    member = registry.members("Photos")[0]
    with pytest.raises(CloneError, match="directory deletion"):
        registry.check_member_removal("Photos", member["drive_id"], member["relative_path"])
    extra = roots[0].parent / "extra"
    extra.mkdir()
    initialize(extra, "extra")
    with pytest.raises(CloneError, match="pending directory deletion"):
        registry.add_member("Photos", extra, extra)
    clone_directory_delete.cancel_directory_deletion(registry, job)
    assert clone_directory_delete.describe_directory_deletion(registry, job)["cancelled"]
    assert all((root / name / "photo.jpg").exists() for root in roots)


def test_directory_deletion_keeps_offline_members_pending(directory_deletion_environment, tmp_path):
    registry, roots, name = directory_deletion_environment
    job = clone_directory_delete.queue_directory_deletion(registry, "Photos", 1, name)
    offline = tmp_path / "offline"
    roots[2].rename(offline)
    assert clone_directory_delete.apply_directory_deletion(registry, job) == 1
    assert (offline / name / "photo.jpg").exists()
    offline.rename(roots[2])
    assert clone_directory_delete.apply_directory_deletion(registry, job) == 0
    assert not (roots[2] / name).exists()


def test_directory_deletion_reconcile_requires_all_names_missing(directory_deletion_environment, monkeypatch):
    registry, roots, name = directory_deletion_environment
    job = clone_directory_delete.queue_directory_deletion(registry, "Photos", 1, name)
    deletion = clone_directory_delete.describe_directory_deletion(registry, job)
    target = clone_directory_delete.directory_deletion_targets(registry, job)[0]
    rename = clone_directory_delete.rename_noreplace

    def interrupt(*args, **kwargs):
        rename(*args, **kwargs)
        raise OSError("interrupted after stage")

    with monkeypatch.context() as patch:
        patch.setattr(clone_directory_delete, "rename_noreplace", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            clone_directory_delete.apply_directory_deletion(registry, job)
    shutil.rmtree(roots[0] / deletion["staging_path"])
    (roots[0] / name).mkdir()
    with pytest.raises(CloneError, match="still exists"):
        clone_directory_delete.reconcile_missing_directory_deletion(registry, job, target["id"])
    (roots[0] / name).rmdir()
    clone_directory_delete.reconcile_missing_directory_deletion(registry, job, target["id"])
    assert clone_directory_delete.directory_deletion_targets(registry, job)[0]["status"] == "completed"


def test_directory_delete_cli_requires_queue_and_apply_confirmations(
    directory_deletion_environment, tmp_path, monkeypatch
):
    registry, roots, name = directory_deletion_environment
    monkeypatch.setattr("dsync.cli._registry", lambda: CloneRegistry(tmp_path / "state.sqlite3"))
    runner = CliRunner()
    args = ["clones", "directory-delete-queue", "Photos", "1", name]
    preview = runner.invoke(app, args)
    assert preview.exit_code == 0, preview.output
    assert "Preview only" in preview.output
    assert not clone_directory_delete.directory_deletions(registry)
    queued = runner.invoke(app, [*args, "--queue"])
    assert queued.exit_code == 0, queued.output
    job = clone_directory_delete.directory_deletions(registry)[0]["id"]
    assert all((root / name).exists() for root in roots)
    declined = runner.invoke(app, ["clones", "directory-delete-apply", job], input="NO\n")
    assert declined.exit_code == 0, declined.output
    assert all((root / name).exists() for root in roots)
    applied = runner.invoke(app, ["clones", "directory-delete-apply", job], input="DELETE\n")
    assert applied.exit_code == 0, applied.output
    assert all(not (root / name).exists() for root in roots)


def test_portable_directory_deletion_import_starts_targets_pending(
    directory_deletion_environment, tmp_path
):
    registry, roots, name = directory_deletion_environment
    job = clone_directory_delete.queue_directory_deletion(registry, "Photos", 1, name)
    set_export, job_export = tmp_path / "sets.json", tmp_path / "directory-deletion.json"
    registry.export_file(set_export)
    clone_directory_delete.export_directory_deletion(registry, job, job_export)
    remote = CloneRegistry(tmp_path / "remote.sqlite3")
    try:
        remote.import_file(set_export)
        for root in roots:
            remote.map_drive(root)
        assert clone_directory_delete.import_directory_deletion(remote, job_export) == job
        assert [target["status"] for target in
                clone_directory_delete.directory_deletion_targets(remote, job)] == ["pending"] * 3
        assert clone_directory_delete.apply_directory_deletion(remote, job) == 0
        assert [target["status"] for target in
                clone_directory_delete.directory_deletion_targets(remote, job)] == ["completed"] * 3
        assert clone_directory_delete.import_directory_deletion(remote, job_export) == job
        assert [target["status"] for target in
                clone_directory_delete.directory_deletion_targets(remote, job)] == ["completed"] * 3
        assert all(not (root / name).exists() for root in roots)
    finally:
        remote.close()


def test_portable_directory_cancellation_requires_acceptance_and_safe_staging(
    directory_deletion_environment, tmp_path
):
    registry, roots, name = directory_deletion_environment
    job = clone_directory_delete.queue_directory_deletion(registry, "Photos", 1, name)
    set_export = tmp_path / "sets.json"
    active_export, cancelled_export = tmp_path / "active.json", tmp_path / "cancelled.json"
    registry.export_file(set_export)
    clone_directory_delete.export_directory_deletion(registry, job, active_export)
    remote = CloneRegistry(tmp_path / "remote.sqlite3")
    try:
        remote.import_file(set_export)
        for root in roots:
            remote.map_drive(root)
        clone_directory_delete.import_directory_deletion(remote, active_export)
        clone_directory_delete.cancel_directory_deletion(registry, job)
        clone_directory_delete.export_directory_deletion(registry, job, cancelled_export)
        with pytest.raises(CloneError, match="explicitly accept"):
            clone_directory_delete.import_directory_deletion(remote, cancelled_export)
        stage = clone_directory_delete.describe_directory_deletion(remote, job)["staging_path"]
        (roots[0] / stage).mkdir()
        with pytest.raises(CloneError, match="staging directory exists"):
            clone_directory_delete.import_directory_deletion(
                remote, cancelled_export, accept_cancellation=True
            )
        assert not clone_directory_delete.describe_directory_deletion(remote, job)["cancelled"]
        (roots[0] / stage).rmdir()
        clone_directory_delete.import_directory_deletion(
            remote, cancelled_export, accept_cancellation=True
        )
        assert clone_directory_delete.describe_directory_deletion(remote, job)["cancelled"]
        with pytest.raises(CloneError, match="stale active export"):
            clone_directory_delete.import_directory_deletion(remote, active_export)
        assert all((root / name).exists() for root in roots)
    finally:
        remote.close()


def test_portable_directory_deletion_rejects_invalid_manifest_and_paths(
    directory_deletion_environment, tmp_path
):
    registry, roots, name = directory_deletion_environment
    job = clone_directory_delete.queue_directory_deletion(registry, "Photos", 1, name)
    job_export = tmp_path / "directory-deletion.json"
    clone_directory_delete.export_directory_deletion(registry, job, job_export)
    data = json.loads(job_export.read_text())
    data["directory_deletion"]["staging_path"] = "different"
    job_export.write_text(json.dumps(data))
    with pytest.raises(CloneError, match="Invalid quarantine, original, or staging"):
        clone_directory_delete.import_directory_deletion(registry, job_export)
    data["directory_deletion"]["staging_path"] = f"{name}/nested"
    data["directory_deletion"]["manifest"] = '[\"file\",\"../unsafe\",0,\"' + "0" * 64 + '\"]\n'
    import hashlib

    data["directory_deletion"]["digest"] = hashlib.sha256(
        data["directory_deletion"]["manifest"].encode()
    ).hexdigest()
    job_export.write_text(json.dumps(data))
    with pytest.raises(CloneError, match="Unsafe file path"):
        clone_directory_delete.import_directory_deletion(registry, job_export)
    assert all((root / name).exists() for root in roots)


def test_directory_deletion_export_import_cli(directory_deletion_environment, tmp_path, monkeypatch):
    registry, roots, name = directory_deletion_environment
    job = clone_directory_delete.queue_directory_deletion(registry, "Photos", 1, name)
    set_export, job_export = tmp_path / "sets.json", tmp_path / "directory-delete.json"
    registry.export_file(set_export)
    monkeypatch.setattr("dsync.cli._registry", lambda: CloneRegistry(tmp_path / "state.sqlite3"))
    runner = CliRunner()
    exported = runner.invoke(
        app, ["clones", "directory-delete-export", job, str(job_export)]
    )
    assert exported.exit_code == 0, exported.output
    remote = CloneRegistry(tmp_path / "remote.sqlite3")
    remote.import_file(set_export)
    for root in roots:
        remote.map_drive(root)
    remote.close()
    monkeypatch.setattr("dsync.cli._registry", lambda: CloneRegistry(tmp_path / "remote.sqlite3"))
    imported = runner.invoke(
        app, ["clones", "directory-delete-import", str(job_export)]
    )
    assert imported.exit_code == 0, imported.output
    assert "no files were deleted" in imported.output
    assert all((root / name).exists() for root in roots)

