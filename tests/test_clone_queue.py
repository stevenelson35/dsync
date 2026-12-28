import errno
import os
import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from dsync import clone_queue
from dsync.cli import app
from dsync.clones import CloneError, CloneRegistry
from dsync.inventory import initialize


@pytest.fixture
def clone_set(tmp_path):
    roots = [tmp_path / name for name in ("a", "b", "c")]
    registry = CloneRegistry(tmp_path / "state.sqlite3")
    registry.create("Photos")
    for root in roots:
        root.mkdir()
        (root / "photos").mkdir()
        initialize(root, root.name)
        registry.add_member("Photos", root, root / "photos")
    (roots[0] / "photos" / "new.bin").write_bytes(b"example contents")
    yield registry, roots
    registry.close()


def test_queue_copy_skips_offline_then_resumes(clone_set, tmp_path):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    shutil.move(roots[2], tmp_path / "offline")
    messages = []
    assert clone_queue.apply_job(registry, job, messages.append) == 1
    assert (roots[1] / "photos" / "new.bin").read_bytes() == b"example contents"
    assert any("Pending c:" in message for message in messages)
    shutil.move(tmp_path / "offline", roots[2])
    assert clone_queue.apply_job(registry, job) == 0
    assert (roots[2] / "photos" / "new.bin").read_bytes() == b"example contents"
    assert all(row["status"] == "completed" for row in clone_queue.targets(registry, job))


def test_queue_never_overwrites_different_target(clone_set):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    (roots[1] / "photos" / "new.bin").write_text("keep this")
    with pytest.raises(CloneError, match="different contents"):
        clone_queue.apply_job(registry, job)
    assert (roots[1] / "photos" / "new.bin").read_text() == "keep this"
    assert clone_queue.targets(registry, job)[0]["status"] == "pending"


def test_queue_rejects_source_or_member_changed_since_comparison(clone_set):
    registry, roots = clone_set
    member = registry.members("Photos")[0]
    with pytest.raises(CloneError, match="membership changed"):
        clone_queue.add_file(registry, "Photos", 1, "new.bin", expected_member=("other", "."))
    with pytest.raises(CloneError, match="changed since comparison"):
        clone_queue.add_file(registry, "Photos", 1, "new.bin",
                             expected_member=(member["drive_id"], member["relative_path"]),
                             expected_digest="0" * 64)
    assert clone_queue.jobs(registry) == []
    assert not (roots[1] / "photos" / "new.bin").exists()


def test_queue_rechecks_expected_members_inside_write_transaction(clone_set, tmp_path):
    registry, roots = clone_set
    expected = tuple((member["drive_id"], member["relative_path"]) for member in registry.members("Photos"))
    extra = tmp_path / "extra"
    extra.mkdir()
    initialize(extra, "extra")
    changed = False

    def add_member():
        nonlocal changed
        if not changed:
            registry.add_member("Photos", extra, extra)
            changed = True

    with pytest.raises(CloneError, match="membership changed"):
        clone_queue.add_file(registry, "Photos", 1, "new.bin", progress=add_member, expected_members=expected)
    assert changed
    assert clone_queue.jobs(registry) == []
    assert not (roots[1] / "photos" / "new.bin").exists()


def test_queue_refuses_changed_source(clone_set):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    (roots[0] / "photos" / "new.bin").write_bytes(b"changed contents")
    with pytest.raises(CloneError, match="Source file changed"):
        clone_queue.apply_job(registry, job)
    assert not (roots[1] / "photos" / "new.bin").exists()


def test_queue_refuses_changed_source_even_if_targets_match(clone_set):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    for root in roots[1:]:
        (root / "photos" / "new.bin").write_bytes(b"example contents")
    (roots[0] / "photos" / "new.bin").write_bytes(b"changed contents")
    with pytest.raises(CloneError, match="Source file changed"):
        clone_queue.apply_job(registry, job)
    assert all(row["status"] == "pending" for row in clone_queue.targets(registry, job))


def test_queue_resumes_partial_copy(clone_set):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    target = clone_queue.targets(registry, job)[0]
    directory = roots[1] / ".dsync" / "partials"
    directory.mkdir()
    (directory / (target["id"] + ".partial")).write_bytes(b"example")
    assert clone_queue.apply_job(registry, job) == 0
    assert (roots[1] / "photos" / "new.bin").read_bytes() == b"example contents"
    assert not (directory / (target["id"] + ".partial")).exists()


def test_queue_recovers_after_publish_before_journal_update(clone_set, monkeypatch):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    original_link = os.link

    def interrupt(*args, **kwargs):
        original_link(*args, **kwargs)
        raise OSError("simulated interruption")

    monkeypatch.setattr(clone_queue.os, "link", interrupt)
    with pytest.raises(CloneError, match="simulated interruption"):
        clone_queue.apply_job(registry, job)
    assert (roots[1] / "photos" / "new.bin").read_bytes() == b"example contents"
    assert clone_queue.targets(registry, job)[0]["status"] == "pending"
    monkeypatch.setattr(clone_queue.os, "link", original_link)
    assert clone_queue.apply_job(registry, job) == 0
    assert list((roots[1] / ".dsync" / "partials").iterdir()) == []


def test_queue_keeps_partial_if_target_cannot_publish_atomically(clone_set, monkeypatch):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    original_link = os.link

    def unsupported(*args, **kwargs):
        raise OSError(errno.EOPNOTSUPP, "Hard links unsupported")

    monkeypatch.setattr(clone_queue.os, "link", unsupported)
    with pytest.raises(CloneError, match="Hard links unsupported"):
        clone_queue.apply_job(registry, job)
    assert not (roots[1] / "photos" / "new.bin").exists()
    assert clone_queue.targets(registry, job)[0]["status"] == "pending"
    monkeypatch.setattr(clone_queue.os, "link", original_link)
    assert clone_queue.apply_job(registry, job) == 0


def test_queue_survives_database_reopen(clone_set, tmp_path):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    reopened = CloneRegistry(tmp_path / "state.sqlite3")
    try:
        assert clone_queue.apply_job(reopened, job) == 0
        assert (roots[2] / "photos" / "new.bin").read_bytes() == b"example contents"
    finally:
        reopened.close()


def test_queue_rejects_destination_created_during_copy(clone_set, monkeypatch):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    original_link = os.link

    def competing_file(source, destination, **kwargs):
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=kwargs["dst_dir_fd"])
        with os.fdopen(fd, "w") as stream:
            stream.write("keep")
        original_link(source, destination, **kwargs)

    monkeypatch.setattr(clone_queue.os, "link", competing_file)
    with pytest.raises(CloneError, match="nothing was overwritten"):
        clone_queue.apply_job(registry, job)
    assert (roots[1] / "photos" / "new.bin").read_text() == "keep"


def test_queue_rejects_partial_changed_during_verification(clone_set, monkeypatch):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    original_digest = clone_queue._digest_stream

    def change_after_read(stream, total, progress):
        digest = original_digest(stream, total, progress)
        stream.seek(0)
        stream.write(b"X")
        stream.flush()
        return digest

    monkeypatch.setattr(clone_queue, "_digest_stream", change_after_read)
    with pytest.raises(CloneError, match="Destination verification failed"):
        clone_queue.apply_job(registry, job)
    assert not (roots[1] / "photos" / "new.bin").exists()


def test_queue_prevents_concurrent_local_execution(clone_set, tmp_path):
    registry, _ = clone_set
    other = CloneRegistry(tmp_path / "state.sqlite3")
    try:
        with clone_queue.job_lock(registry):
            with pytest.raises(CloneError, match="Another clone job"):
                with clone_queue.job_lock(other):
                    pass
    finally:
        other.close()


def test_queue_rejects_traversal_and_symlinked_destination(clone_set, tmp_path):
    registry, roots = clone_set
    with pytest.raises(CloneError, match="Unsafe file path"):
        clone_queue.add_file(registry, "Photos", 1, "../outside")
    (roots[0] / "photos" / "nested").mkdir()
    (roots[0] / "photos" / "nested" / "file").write_text("data")
    job = clone_queue.add_file(registry, "Photos", 1, "nested/file")
    outside = tmp_path / "outside"
    outside.mkdir()
    (roots[1] / "photos" / "nested").symlink_to(outside, target_is_directory=True)
    with pytest.raises(CloneError, match="Cannot copy"):
        clone_queue.apply_job(registry, job)
    assert not (outside / "file").exists()


def test_queue_cli_requires_confirmation(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    roots = [tmp_path / "a", tmp_path / "b"]
    runner = CliRunner()
    assert runner.invoke(app, ["clones", "create", "Photos"]).exit_code == 0
    for root in roots:
        root.mkdir()
        (root / "photos").mkdir()
        initialize(root, root.name)
        assert runner.invoke(app, ["clones", "add", "Photos", str(root), str(root / "photos")]).exit_code == 0
    (roots[0] / "photos" / "new.bin").write_text("data")
    added = runner.invoke(app, ["clones", "queue-add", "Photos", "1", "new.bin"])
    assert added.exit_code == 0, added.output
    assert not (roots[1] / "photos" / "new.bin").exists()
    registry = CloneRegistry(Path.home() / ".local/share/dsync/clones.sqlite3")
    job = clone_queue.jobs(registry)[0]["id"]
    registry.close()
    declined = runner.invoke(app, ["clones", "queue-apply", job], input="n\n")
    assert declined.exit_code == 0
    assert not (roots[1] / "photos" / "new.bin").exists()
    accepted = runner.invoke(app, ["clones", "queue-apply", job], input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert (roots[1] / "photos" / "new.bin").read_text() == "data"


def test_queue_export_import_remaps_and_rechecks_completed_targets(clone_set, tmp_path):
    registry, roots = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    assert clone_queue.apply_job(registry, job) == 0
    definitions = tmp_path / "sets.json"
    portable = tmp_path / "jobs.json"
    registry.export_file(definitions)
    clone_queue.export_jobs(registry, portable)
    assert str(roots[0]) not in portable.read_text()
    other = CloneRegistry(tmp_path / "other" / "state.sqlite3")
    other.import_file(definitions)
    clone_queue.import_jobs(other, portable)
    assert all(row["status"] == "pending" for row in clone_queue.targets(other, job))
    for root in roots:
        other.map_drive(root)
    assert clone_queue.apply_job(other, job) == 0
    clone_queue.import_jobs(other, portable)
    assert all(row["status"] == "completed" for row in clone_queue.targets(other, job))
    other.close()


def test_queue_import_rejects_bad_paths_and_conflicts_atomically(clone_set, tmp_path):
    registry, _ = clone_set
    job = clone_queue.add_file(registry, "Photos", 1, "new.bin")
    portable = tmp_path / "jobs.json"
    clone_queue.export_jobs(registry, portable)
    data = json.loads(portable.read_text())
    data["jobs"][0]["path"] = "../outside"
    portable.write_text(json.dumps(data))
    with pytest.raises(CloneError, match="Unsafe file path"):
        clone_queue.import_jobs(registry, portable)
    assert clone_queue.jobs(registry)[0]["id"] == job
