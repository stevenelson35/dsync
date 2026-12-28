import os
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from dsync import clone_copy, clone_queue
from dsync.cli import app
from dsync.clones import CloneError, CloneRegistry
from dsync.inventory import initialize


@pytest.fixture
def copy_environment(tmp_path):
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    roots = [tmp_path / name for name in ("a", "b", "c")]
    for root in roots:
        root.mkdir()
        (root / "photos").mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root / "photos")
    source = tmp_path / "external.jpg"
    source.write_bytes(b"photo data")
    yield registry, roots, source
    registry.close()


def test_copy_into_clone_automatically_queues_offline_members(copy_environment, tmp_path):
    registry, roots, source = copy_environment
    os.rename(roots[2], tmp_path / "offline")
    copy_id = clone_copy.start_copy(registry, "Photos", 1, source, "trip/photo.jpg")
    assert not (roots[0] / "photos" / "trip" / "photo.jpg").exists()
    assert clone_copy.finish_copy(registry, copy_id) == copy_id
    assert source.read_bytes() == b"photo data"
    assert (roots[0] / "photos" / "trip" / "photo.jpg").read_bytes() == b"photo data"
    assert [row["status"] for row in clone_queue.targets(registry, copy_id)] == ["pending", "pending"]
    assert not (roots[1] / "photos" / "trip" / "photo.jpg").exists()
    assert clone_copy.copies(registry)[0]["status"] == "queued"
    assert clone_queue.apply_job(registry, copy_id) == 1
    assert (roots[1] / "photos" / "trip" / "photo.jpg").read_bytes() == b"photo data"
    os.rename(tmp_path / "offline", roots[2])
    assert clone_queue.apply_job(registry, copy_id) == 0
    assert (roots[2] / "photos" / "trip" / "photo.jpg").read_bytes() == b"photo data"


@pytest.mark.parametrize("completed", [False, True])
def test_cancelled_propagation_does_not_resume_or_requeue_copy(copy_environment, completed):
    registry, roots, source = copy_environment
    copy_id = clone_copy.start_copy(registry, "Photos", 1, source, "photo.jpg")
    if completed:
        clone_copy.finish_copy(registry, copy_id)
        clone_queue.cancel_job(registry, copy_id)
    else:
        with registry.conn:
            registry.conn.execute("INSERT INTO clone_job_cancellations VALUES (?)", (copy_id,))
    with pytest.raises(CloneError, match="propagation job was cancelled"):
        clone_copy.finish_copy(registry, copy_id)
    assert source.read_bytes() == b"photo data"
    assert (roots[0] / "photos" / "photo.jpg").exists() == completed


def test_copy_resume_after_publish_does_not_duplicate_job(copy_environment, tmp_path, monkeypatch):
    registry, roots, source = copy_environment
    copy_id = clone_copy.start_copy(registry, "Photos", 1, source, "photo.jpg")
    original = clone_queue._copy_verified

    def interrupt(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError("simulated interruption")

    monkeypatch.setattr(clone_queue, "_copy_verified", interrupt)
    with pytest.raises(CloneError, match="simulated interruption"):
        clone_copy.finish_copy(registry, copy_id)
    assert (roots[0] / "photos" / "photo.jpg").read_bytes() == b"photo data"
    assert clone_copy.copies(registry)[0]["status"] == "pending"
    assert clone_queue.jobs(registry) == []
    monkeypatch.setattr(clone_queue, "_copy_verified", original)
    source.unlink()
    reopened = CloneRegistry(tmp_path / "state.sqlite3")
    try:
        assert clone_copy.finish_copy(reopened, copy_id) == copy_id
        assert clone_copy.finish_copy(reopened, copy_id) == copy_id
        assert len(clone_queue.jobs(reopened)) == 1
    finally:
        reopened.close()


@pytest.mark.parametrize("partial_contents", [b"photo data", b"photo datX", b"photo"])
def test_copy_resume_from_partial_when_source_missing(copy_environment, monkeypatch, partial_contents):
    registry, roots, source = copy_environment
    copy_id = clone_copy.start_copy(registry, "Photos", 1, source, "photo.jpg")
    link = os.link

    def interrupt(*args, **kwargs):
        raise OSError("simulated interruption before publish")

    monkeypatch.setattr(os, "link", interrupt)
    with pytest.raises(CloneError, match="simulated interruption"):
        clone_copy.finish_copy(registry, copy_id)
    monkeypatch.setattr(os, "link", link)
    partial = roots[0] / ".dsync" / "partials" / f"{copy_id}.partial"
    partial.write_bytes(partial_contents)
    source.unlink()
    destination = roots[0] / "photos" / "photo.jpg"

    if partial_contents == b"photo data":
        assert clone_copy.finish_copy(registry, copy_id) == copy_id
        assert destination.read_bytes() == b"photo data"
        assert len(clone_queue.jobs(registry)) == 1
    else:
        with pytest.raises(CloneError, match="incomplete or unsafe|verification failed"):
            clone_copy.finish_copy(registry, copy_id)
        assert not destination.exists()
        assert clone_queue.jobs(registry) == []
        assert partial.exists()


def test_copy_and_queue_transition_rolls_back_together(copy_environment, monkeypatch):
    registry, roots, source = copy_environment
    copy_id = clone_copy.start_copy(registry, "Photos", 1, source, "photo.jpg")
    insert = clone_queue._insert_job

    def fail_after_insert(*args, **kwargs):
        insert(*args, **kwargs)
        raise sqlite3.IntegrityError("simulated database failure")

    monkeypatch.setattr(clone_queue, "_insert_job", fail_after_insert)
    with pytest.raises(sqlite3.IntegrityError, match="simulated"):
        clone_copy.finish_copy(registry, copy_id)
    assert (roots[0] / "photos" / "photo.jpg").exists()
    assert clone_copy.copies(registry)[0]["status"] == "pending"
    assert clone_queue.jobs(registry) == []
    monkeypatch.setattr(clone_queue, "_insert_job", insert)
    assert clone_copy.finish_copy(registry, copy_id) == copy_id
    assert len(clone_queue.jobs(registry)) == 1


def test_copy_refuses_conflicts_and_changed_source(copy_environment):
    registry, roots, source = copy_environment
    copy_id = clone_copy.start_copy(registry, "Photos", 1, source, "photo.jpg")
    destination = roots[0] / "photos" / "photo.jpg"
    destination.write_text("keep")
    with pytest.raises(CloneError, match="different contents"):
        clone_copy.finish_copy(registry, copy_id)
    assert destination.read_text() == "keep"
    assert clone_queue.jobs(registry) == []
    destination.unlink()
    source.write_text("different contents")
    with pytest.raises(CloneError, match="Source file changed"):
        clone_copy.finish_copy(registry, copy_id)
    assert not destination.exists()
    assert clone_queue.jobs(registry) == []


def test_copy_cli_defaults_to_preview_and_queues_only_after_apply(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    runner = CliRunner()
    assert runner.invoke(app, ["clones", "create", "Photos"]).exit_code == 0
    roots = [tmp_path / "a", tmp_path / "b"]
    for root in roots:
        root.mkdir()
        (root / "photos").mkdir()
        initialize(root, root.name)
        result = runner.invoke(app, ["clones", "add", "Photos", str(root), str(root / "photos")])
        assert result.exit_code == 0, result.output
    source = tmp_path / "photo.jpg"
    source.write_text("photo")
    args = ["clones", "copy-to", "Photos", "1", str(source), "trip/photo.jpg"]
    preview = runner.invoke(app, args)
    assert preview.exit_code == 0, preview.output
    assert "Preview only" in preview.output
    assert "Other members to queue:" in preview.output
    assert not (roots[0] / "photos" / "trip").exists()
    applied = runner.invoke(app, [*args, "--apply"])
    assert applied.exit_code == 0, applied.output
    assert "queued propagation job" in applied.output
    assert source.read_text() == "photo"
    assert (roots[0] / "photos" / "trip" / "photo.jpg").read_text() == "photo"
    assert not (roots[1] / "photos" / "trip").exists()
    assert "1/1 pending" in runner.invoke(app, ["clones", "queue-list"]).output


def test_copy_resume_cli_requires_confirmation(copy_environment, tmp_path, monkeypatch):
    registry, roots, source = copy_environment
    copy_id = clone_copy.start_copy(registry, "Photos", 1, source, "photo.jpg")
    monkeypatch.setattr("dsync.cli._registry", lambda: CloneRegistry(tmp_path / "state.sqlite3"))
    runner = CliRunner()
    declined = runner.invoke(app, ["clones", "copy-resume", copy_id], input="n\n")
    assert declined.exit_code == 0, declined.output
    assert "Other members to queue:" in declined.output
    assert not (roots[0] / "photos" / "photo.jpg").exists()
    accepted = runner.invoke(app, ["clones", "copy-resume", copy_id], input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert (roots[0] / "photos" / "photo.jpg").read_bytes() == b"photo data"
    assert len(clone_queue.jobs(registry)) == 1


def test_copy_rejects_membership_changed_since_preview(copy_environment):
    registry, _, source = copy_environment
    with pytest.raises(CloneError, match="membership changed"):
        clone_copy.start_copy(
            registry, "Photos", 1, source, "photo.jpg", expected_member=("another-drive", "."),
        )
    assert clone_copy.copies(registry) == []


def test_copy_rejects_source_or_target_mapping_changed_since_preview(copy_environment, tmp_path):
    registry, roots, source = copy_environment
    member, _, _, info = clone_copy.inspect_copy(registry, "Photos", 1, source, "photo.jpg")
    members = tuple((m["drive_id"], m["relative_path"], m["root"]) for m in registry.members("Photos"))
    source.write_bytes(b"changed")
    with pytest.raises(CloneError, match="source.*changed"):
        clone_copy.start_copy(registry, "Photos", 1, source, "photo.jpg", expected_stat=info)
    source.write_bytes(b"photo data")
    info = source.stat()
    moved = tmp_path / "remounted"
    roots[1].rename(moved)
    registry.map_drive(moved)
    with pytest.raises(CloneError, match="membership or mappings changed"):
        clone_copy.start_copy(
            registry, "Photos", 1, source, "photo.jpg",
            expected_member=(member["drive_id"], member["relative_path"]),
            expected_stat=info, expected_members=members,
        )
    assert clone_copy.copies(registry) == []


def test_copy_does_not_queue_changed_membership_after_publication(copy_environment, tmp_path, monkeypatch):
    registry, roots, source = copy_environment
    members = tuple((m["drive_id"], m["relative_path"], m["root"]) for m in registry.members("Photos"))
    copy_id = clone_copy.start_copy(registry, "Photos", 1, source, "photo.jpg", expected_members=members)
    original = clone_queue._copy_verified

    def copy_then_remap(*args, **kwargs):
        original(*args, **kwargs)
        roots[1].rename(tmp_path / "moved")
        other = CloneRegistry(tmp_path / "state.sqlite3")
        try:
            other.map_drive(tmp_path / "moved")
        finally:
            other.close()

    monkeypatch.setattr(clone_queue, "_copy_verified", copy_then_remap)
    with pytest.raises(CloneError, match="membership or mappings changed"):
        clone_copy.finish_copy(registry, copy_id, expected_members=members)
    assert (roots[0] / "photos" / "photo.jpg").read_bytes() == b"photo data"
    assert source.exists()
    assert clone_copy.copies(registry)[0]["status"] == "pending"
    assert clone_queue.jobs(registry) == []


def test_copy_rechecks_mapping_after_hashing_before_journaling(copy_environment, tmp_path):
    registry, roots, source = copy_environment
    members = tuple((m["drive_id"], m["relative_path"], m["root"]) for m in registry.members("Photos"))
    changed = False

    def remap():
        nonlocal changed
        if not changed:
            roots[1].rename(tmp_path / "moved")
            other = CloneRegistry(tmp_path / "state.sqlite3")
            try:
                other.map_drive(tmp_path / "moved")
            finally:
                other.close()
            changed = True

    with pytest.raises(CloneError, match="membership or mappings changed"):
        clone_copy.start_copy(registry, "Photos", 1, source, "photo.jpg", progress=remap, expected_members=members)
    assert clone_copy.copies(registry) == []


def test_copy_refuses_replaced_selected_destination_directory(copy_environment):
    registry, roots, source = copy_environment
    destination = roots[0] / "photos" / "trip"
    destination.mkdir()
    info = destination.stat()
    copy_id = clone_copy.start_copy(registry, "Photos", 1, source, "trip/photo.jpg")
    destination.rename(roots[0] / "photos" / "old-trip")
    destination.mkdir()
    with pytest.raises(CloneError, match="destination directory changed"):
        clone_copy.finish_copy(registry, copy_id, expected_directory=(info.st_dev, info.st_ino))
    assert source.exists()
    assert not (destination / "photo.jpg").exists()
    assert not (roots[0] / "photos" / "old-trip" / "photo.jpg").exists()


def test_copy_does_not_recreate_removed_selected_directory(copy_environment):
    registry, roots, source = copy_environment
    destination = roots[0] / "photos" / "trip"
    destination.mkdir()
    info = destination.stat()
    copy_id = clone_copy.start_copy(registry, "Photos", 1, source, "trip/photo.jpg")
    destination.rmdir()
    with pytest.raises(CloneError):
        clone_copy.finish_copy(registry, copy_id, expected_directory=(info.st_dev, info.st_ino))
    assert not destination.exists()
    assert source.exists()


@pytest.mark.parametrize("path", ["../outside", "/absolute", ".dsync/data"])
def test_copy_rejects_unsafe_destination(copy_environment, path):
    registry, _, source = copy_environment
    with pytest.raises(CloneError, match="Unsafe"):
        clone_copy.start_copy(registry, "Photos", 1, source, path)
    assert clone_copy.copies(registry) == []
