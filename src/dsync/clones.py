"""Local clone-set registry, independent of computer-specific mount paths."""

import json
import os
import sqlite3
import uuid
from pathlib import Path, PurePosixPath

from .inventory import marker


class CloneError(Exception):
    pass


def _check_registry_path(registry: "CloneRegistry", source: Path, is_directory: bool) -> None:
    db_path = Path(registry.conn.execute("PRAGMA database_list").fetchone()["file"]).resolve()
    protected = [db_path, *(Path(str(db_path) + suffix) for suffix in ("-wal", "-shm", "-journal", ".jobs.lock"))]
    if any(source == path or (is_directory and source in path.parents) for path in protected):
        raise CloneError("Cannot rename the active dsync registry, its lock files, or their parent directories.")


class CloneRegistry:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS clone_sets (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS members (
                set_id TEXT NOT NULL REFERENCES clone_sets(id),
                drive_id TEXT NOT NULL,
                drive_name TEXT NOT NULL,
                relative_path TEXT NOT NULL,
                PRIMARY KEY (set_id, drive_id, relative_path)
            );
            CREATE TABLE IF NOT EXISTS mounts (
                drive_id TEXT PRIMARY KEY,
                root TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS clone_groups (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS clone_group_sets (
                group_id TEXT NOT NULL REFERENCES clone_groups(id),
                set_id TEXT NOT NULL REFERENCES clone_sets(id),
                PRIMARY KEY (group_id, set_id)
            );
        """)

    def close(self) -> None:
        self.conn.close()

    def create(self, name: str) -> str:
        name = name.strip()
        if not name:
            raise CloneError("A clone set must have a name.")
        set_id = uuid.uuid4().hex
        try:
            with self.conn:
                self.conn.execute("INSERT INTO clone_sets VALUES (?, ?)", (set_id, name))
        except sqlite3.IntegrityError as exc:
            raise CloneError(f"Clone set {name!r} already exists.") from exc
        return set_id

    def get_set(self, name: str) -> sqlite3.Row:
        row = self.conn.execute("SELECT id, name FROM clone_sets WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise CloneError(f"Clone set {name!r} does not exist.")
        return row

    def map_drive(self, root: Path) -> str:
        root = root.expanduser().resolve(strict=True)
        info = marker(root)
        with self.conn:
            existing = self.conn.execute(
                "SELECT root FROM mounts WHERE drive_id = ?", (info["id"],)
            ).fetchone()
            if existing and Path(existing["root"]) != root:
                old_root = Path(existing["root"])
                old_marker = old_root / ".dsync" / "drive.json"
                if os.path.lexists(old_marker) and marker(old_root)["id"] == info["id"]:
                    raise CloneError(
                        f"Both {old_root} and {root} have the same drive marker; refusing to guess."
                    )
            try:
                self.conn.execute(
                    "INSERT INTO mounts VALUES (?, ?) ON CONFLICT(drive_id) DO UPDATE SET root=excluded.root",
                    (info["id"], str(root)),
                )
            except sqlite3.IntegrityError as exc:
                raise CloneError(f"Path {root} is already mapped to a different drive.") from exc
        return info["id"]

    def add_member(self, name: str, root: Path, directory: Path) -> None:
        row = self.get_set(name)
        root, directory = root.expanduser().resolve(strict=True), directory.expanduser().resolve(strict=True)
        if not directory.is_dir():
            raise CloneError(f"Not a directory: {directory}")
        try:
            relative = directory.relative_to(root)
        except ValueError as exc:
            raise CloneError(f"{directory} is not inside registered root {root}.") from exc
        if relative.parts and relative.parts[0] == ".dsync":
            raise CloneError("The dsync metadata directory cannot be a clone member.")
        info = marker(root)
        for existing in self.members(name):
            if existing["drive_id"] == info["id"]:
                other = root / existing["relative_path"]
            elif existing["root"]:
                other = Path(existing["root"]) / existing["relative_path"]
            else:
                continue
            other = other.resolve()
            if directory == other or directory in other.parents or other in directory.parents:
                raise CloneError("Clone members must not overlap.")
        self.map_drive(root)
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            from .clone_conflicts import check_pending_local_moves
            check_pending_local_moves(self, directory, is_directory=True)
            if self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='clone_deletions'"
            ).fetchone() and self.conn.execute(
                """SELECT 1 FROM clone_deletions d WHERE d.set_id=? AND EXISTS
                   (SELECT 1 FROM clone_deletion_targets t WHERE t.deletion_id=d.id AND t.status!='completed')
                   AND NOT EXISTS
                   (SELECT 1 FROM clone_deletion_cancellations c WHERE c.deletion_id=d.id) LIMIT 1""",
                (row["id"],),
            ).fetchone():
                raise CloneError("A pending deletion prevents adding a member; resolve or cancel it first.")
            if self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='clone_directory_renames'"
            ).fetchone() and self.conn.execute(
                """SELECT 1 FROM clone_directory_renames r WHERE r.set_id=? AND
                   (r.status='local_pending' OR EXISTS
                    (SELECT 1 FROM clone_directory_rename_targets t
                     WHERE t.rename_id=r.id AND t.status='pending')) LIMIT 1""",
                (row["id"],),
            ).fetchone():
                raise CloneError("A pending directory move prevents adding a member; resolve it first.")
            if self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='clone_directory_deletions'"
            ).fetchone() and self.conn.execute(
                """SELECT 1 FROM clone_directory_deletions d WHERE d.set_id=? AND EXISTS
                   (SELECT 1 FROM clone_directory_deletion_targets t
                    WHERE t.deletion_id=d.id AND t.status!='completed')
                   AND NOT EXISTS
                   (SELECT 1 FROM clone_directory_deletion_cancellations c WHERE c.deletion_id=d.id)
                   LIMIT 1""",
                (row["id"],),
            ).fetchone():
                raise CloneError("A pending directory deletion prevents adding a member; resolve or cancel it.")
            self.conn.execute(
                "INSERT INTO members VALUES (?, ?, ?, ?)",
                (row["id"], info["id"], info["name"], relative.as_posix()),
            )

    def sets(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT id, name FROM clone_sets ORDER BY name").fetchall()

    def groups(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT id, name FROM clone_groups ORDER BY name").fetchall()

    def group_sets(self, group_id: str) -> list[sqlite3.Row]:
        if not self.conn.execute("SELECT 1 FROM clone_groups WHERE id=?", (group_id,)).fetchone():
            raise CloneError("Clone group no longer exists.")
        return self.conn.execute(
            """SELECT s.id, s.name FROM clone_sets s JOIN clone_group_sets g ON g.set_id=s.id
               WHERE g.group_id=? ORDER BY s.name""", (group_id,)
        ).fetchall()

    def save_group(self, name: str, set_ids: tuple[str, ...], *, group_id: str | None = None) -> str:
        name = name.strip()
        if not name or not set_ids or len(set(set_ids)) != len(set_ids):
            raise CloneError("A group needs a name and at least one distinct clone set.")
        try:
            with self.conn:
                self.conn.execute("BEGIN IMMEDIATE")
                if group_id is None:
                    group_id = uuid.uuid4().hex
                    self.conn.execute("INSERT INTO clone_groups VALUES (?, ?)", (group_id, name))
                else:
                    result = self.conn.execute("UPDATE clone_groups SET name=? WHERE id=?", (name, group_id))
                    if not result.rowcount:
                        raise CloneError("Clone group no longer exists.")
                    self.conn.execute("DELETE FROM clone_group_sets WHERE group_id=?", (group_id,))
                self.conn.executemany(
                    "INSERT INTO clone_group_sets VALUES (?, ?)", [(group_id, set_id) for set_id in set_ids]
                )
        except sqlite3.IntegrityError as exc:
            raise CloneError(f"Cannot save clone group; its name or selected sets are invalid: {exc}") from exc
        return group_id

    def members(self, name: str) -> list[sqlite3.Row]:
        row = self.get_set(name)
        return self.conn.execute(
            """SELECT m.drive_id, m.drive_name, m.relative_path, p.root
               FROM members m LEFT JOIN mounts p ON p.drive_id=m.drive_id
               WHERE m.set_id=? ORDER BY m.drive_name, m.relative_path""", (row["id"],)
        ).fetchall()

    def check_member_removal(self, name: str, drive_id: str, relative_path: str) -> sqlite3.Row:
        """Check whether a member can be removed without orphaning job history."""
        set_id = self.get_set(name)["id"]
        member = next(
            (row for row in self.members(name)
             if (row["drive_id"], row["relative_path"]) == (drive_id, relative_path)),
            None,
        )
        if member is None:
            raise CloneError("The selected clone member no longer exists.")
        tables = {row["name"] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        references = []
        if "clone_jobs" in tables and self.conn.execute(
            """SELECT 1 FROM clone_jobs j WHERE j.set_id=? AND
               (
                 ((j.source_drive=? AND j.source_member=?)
                  AND EXISTS (
                    SELECT 1 FROM clone_job_targets t
                    WHERE t.job_id=j.id AND t.status='pending'
                    AND NOT EXISTS (
                      SELECT 1 FROM clone_job_cancellations c WHERE c.job_id=j.id
                    )
                  ))
                 OR EXISTS (
                   SELECT 1 FROM clone_job_targets t
                   WHERE t.job_id=j.id AND t.drive_id=? AND t.member_path=? AND t.status='pending'
                   AND NOT EXISTS (
                     SELECT 1 FROM clone_job_cancellations c WHERE c.job_id=j.id
                   )
                 )
               ) LIMIT 1""",
            (set_id, drive_id, relative_path, drive_id, relative_path),
        ).fetchone():
            references.append("propagation")
        if "clone_copies" in tables and self.conn.execute(
            """SELECT 1 FROM clone_copies WHERE set_id=? AND
               status='pending' AND drive_id=? AND member_path=? LIMIT 1""",
            (set_id, drive_id, relative_path),
        ).fetchone():
            references.append("copy")
        if "clone_file_renames" in tables and self.conn.execute(
            """SELECT 1 FROM clone_file_renames r WHERE r.set_id=? AND (
               (r.status='local_pending' AND r.source_drive=? AND r.source_member=?)
               OR EXISTS (
                 SELECT 1 FROM clone_file_rename_targets t
                 WHERE t.rename_id=r.id AND t.status='pending'
                 AND (t.drive_id=? AND t.member_path=?)
               )
               OR (r.status='local_pending' AND r.source_drive=? AND r.source_member=?)
               OR (r.status='queued' AND r.source_drive=? AND r.source_member=? AND EXISTS (
                 SELECT 1 FROM clone_file_rename_targets t
                 WHERE t.rename_id=r.id AND t.status='pending'
               ))
               ) LIMIT 1""",
            (set_id, drive_id, relative_path, drive_id, relative_path,
             drive_id, relative_path, drive_id, relative_path),
        ).fetchone():
            references.append("rename/move")
        if "clone_directory_renames" in tables and self.conn.execute(
            """SELECT 1 FROM clone_directory_renames r WHERE r.set_id=? AND (
               (r.status='local_pending' AND r.source_drive=? AND r.source_member=?)
               OR EXISTS (
                 SELECT 1 FROM clone_directory_rename_targets t
                 WHERE t.rename_id=r.id AND t.status='pending'
                 AND t.drive_id=? AND t.member_path=?
               )
               OR (r.status='queued' AND r.source_drive=? AND r.source_member=? AND EXISTS (
                 SELECT 1 FROM clone_directory_rename_targets t
                 WHERE t.rename_id=r.id AND t.status='pending'
               ))
               ) LIMIT 1""",
            (set_id, drive_id, relative_path, drive_id, relative_path,
             drive_id, relative_path),
        ).fetchone():
            references.append("directory rename/move")
        if "clone_deletions" in tables and self.conn.execute(
            """SELECT 1 FROM clone_deletions d JOIN clone_deletion_targets t ON t.deletion_id=d.id
               WHERE d.set_id=? AND t.drive_id=? AND t.member_path=? AND t.status!='completed'
               LIMIT 1""",
            (set_id, drive_id, relative_path),
        ).fetchone():
            references.append("deletion")
        if "clone_directory_deletions" in tables and self.conn.execute(
            """SELECT 1 FROM clone_directory_deletions d JOIN clone_directory_deletion_targets t
               ON t.deletion_id=d.id
               WHERE d.set_id=? AND t.drive_id=? AND t.member_path=? AND t.status!='completed'
               LIMIT 1""",
            (set_id, drive_id, relative_path),
        ).fetchone():
            references.append("directory deletion")
        if references:
            raise CloneError(
                f"Existing {', '.join(references)} job history or unfinished work prevents removal. "
                "Removing members with related job history is not supported yet."
            )
        return member

    def remove_member(self, name: str, drive_id: str, relative_path: str, *,
                      expected_members: tuple[tuple[str, str, str, str | None], ...] | None = None) -> None:
        """Remove one membership and its cached index entries; never change drive files."""
        from .clone_queue import job_lock

        with job_lock(self), self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            members = self.members(name)
            current = tuple((m["drive_id"], m["drive_name"], m["relative_path"], m["root"]) for m in members)
            if expected_members is not None and current != expected_members:
                raise CloneError("Clone membership or mappings changed; review again.")
            self.check_member_removal(name, drive_id, relative_path)
            set_id = self.get_set(name)["id"]
            if self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='clone_entries'"
            ).fetchone():
                self.conn.execute(
                    "DELETE FROM clone_entries WHERE set_id=? AND drive_id=? AND member_path=?",
                    (set_id, drive_id, relative_path),
                )
            tables = {row["name"] for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            if "clone_job_targets" in tables:
                self.conn.execute(
                    "DELETE FROM clone_job_targets WHERE drive_id=? AND member_path=? AND EXISTS "
                    "(SELECT 1 FROM clone_jobs j WHERE j.id=clone_job_targets.job_id AND j.set_id=?)",
                    (drive_id, relative_path, set_id),
                )
                orphan_jobs = self.conn.execute(
                    """SELECT j.id FROM clone_jobs j WHERE j.set_id=? AND NOT EXISTS
                       (SELECT 1 FROM clone_job_targets t WHERE t.job_id=j.id)""",
                    (set_id,),
                ).fetchall()
                for job in orphan_jobs:
                    if "clone_job_cancellations" in tables:
                        self.conn.execute(
                            "DELETE FROM clone_job_cancellations WHERE job_id=?", (job["id"],)
                        )
                    self.conn.execute("DELETE FROM clone_jobs WHERE id=?", (job["id"],))
                if "clone_jobs" in tables:
                    self.conn.execute(
                        """DELETE FROM clone_jobs WHERE set_id=? AND source_drive=? AND source_member=?""",
                        (set_id, drive_id, relative_path),
                    )
                    remaining = self.conn.execute(
                        """SELECT j.id FROM clone_jobs j WHERE j.set_id=?""", (set_id,)
                    ).fetchall()
                    for job in remaining:
                        if not self.conn.execute(
                            "SELECT 1 FROM clone_job_targets WHERE job_id=?", (job["id"],)
                        ).fetchone():
                            if "clone_job_cancellations" in tables:
                                self.conn.execute(
                                    "DELETE FROM clone_job_cancellations WHERE job_id=?", (job["id"],)
                                )
                            self.conn.execute("DELETE FROM clone_jobs WHERE id=?", (job["id"],))
            if "clone_copies" in tables:
                copy_ids = [row["id"] for row in self.conn.execute(
                    "SELECT id FROM clone_copies WHERE set_id=? AND drive_id=? AND member_path=?",
                    (set_id, drive_id, relative_path),
                ).fetchall()]
                for copy_id in copy_ids:
                    self.conn.execute("DELETE FROM clone_copies WHERE id=?", (copy_id,))
                    self.conn.execute("DELETE FROM clone_job_targets WHERE job_id=?", (copy_id,))
                    self.conn.execute("DELETE FROM clone_job_cancellations WHERE job_id=?", (copy_id,))
                    self.conn.execute("DELETE FROM clone_jobs WHERE id=?", (copy_id,))
            if "clone_file_rename_targets" in tables:
                self.conn.execute(
                    "DELETE FROM clone_file_rename_targets WHERE drive_id=? AND member_path=?",
                    (drive_id, relative_path),
                )
                for row in self.conn.execute(
                    """SELECT r.id FROM clone_file_renames r WHERE r.set_id=? AND
                       r.source_drive=? AND r.source_member=?""",
                    (set_id, drive_id, relative_path),
                ).fetchall():
                    self.conn.execute("DELETE FROM clone_file_rename_targets WHERE rename_id=?", (row["id"],))
                    self.conn.execute("DELETE FROM clone_file_renames WHERE id=?", (row["id"],))
                for row in self.conn.execute(
                    """SELECT r.id FROM clone_file_renames r WHERE r.set_id=? AND NOT EXISTS
                       (SELECT 1 FROM clone_file_rename_targets t WHERE t.rename_id=r.id)""",
                    (set_id,),
                ).fetchall():
                    self.conn.execute("DELETE FROM clone_file_renames WHERE id=?", (row["id"],))
            if "clone_directory_rename_targets" in tables:
                self.conn.execute(
                    "DELETE FROM clone_directory_rename_targets WHERE drive_id=? AND member_path=?",
                    (drive_id, relative_path),
                )
                for row in self.conn.execute(
                    """SELECT r.id FROM clone_directory_renames r WHERE r.set_id=? AND
                       r.source_drive=? AND r.source_member=?""",
                    (set_id, drive_id, relative_path),
                ).fetchall():
                    self.conn.execute(
                        "DELETE FROM clone_directory_rename_targets WHERE rename_id=?", (row["id"],)
                    )
                    self.conn.execute("DELETE FROM clone_directory_renames WHERE id=?", (row["id"],))
                for row in self.conn.execute(
                    """SELECT r.id FROM clone_directory_renames r WHERE r.set_id=? AND NOT EXISTS
                       (SELECT 1 FROM clone_directory_rename_targets t WHERE t.rename_id=r.id)""",
                    (set_id,),
                ).fetchall():
                    self.conn.execute("DELETE FROM clone_directory_renames WHERE id=?", (row["id"],))
            if "clone_deletion_targets" in tables:
                self.conn.execute(
                    "DELETE FROM clone_deletion_targets WHERE drive_id=? AND member_path=?",
                    (drive_id, relative_path),
                )
                for row in self.conn.execute(
                    """SELECT d.id FROM clone_deletions d JOIN clone_sets s ON s.id=d.set_id
                       WHERE d.set_id=? AND NOT EXISTS
                       (SELECT 1 FROM clone_deletion_targets t WHERE t.deletion_id=d.id)""",
                    (set_id,),
                ).fetchall():
                    self.conn.execute("DELETE FROM clone_deletion_cancellations WHERE deletion_id=?", (row["id"],))
                    self.conn.execute("DELETE FROM clone_deletions WHERE id=?", (row["id"],))
            if "clone_directory_deletion_targets" in tables:
                self.conn.execute(
                    "DELETE FROM clone_directory_deletion_targets WHERE drive_id=? AND member_path=?",
                    (drive_id, relative_path),
                )
                for row in self.conn.execute(
                    """SELECT d.id FROM clone_directory_deletions d WHERE d.set_id=? AND NOT EXISTS
                       (SELECT 1 FROM clone_directory_deletion_targets t WHERE t.deletion_id=d.id)""",
                    (set_id,),
                ).fetchall():
                    self.conn.execute(
                        "DELETE FROM clone_directory_deletion_cancellations WHERE deletion_id=?", (row["id"],)
                    )
                    self.conn.execute("DELETE FROM clone_directory_deletions WHERE id=?", (row["id"],))
            self.conn.execute(
                "DELETE FROM members WHERE set_id=? AND drive_id=? AND relative_path=?",
                (set_id, drive_id, relative_path),
            )

    def export_file(self, path: Path) -> None:
        groups = self.groups()
        data = {
            "version": 2 if groups else 1,
            "sets": [
                {"id": row["id"], "name": row["name"],
                 "members": [
                     {key: member[key] for key in ("drive_id", "drive_name", "relative_path")}
                     for member in self.members(row["name"])
                 ]}
                for row in self.sets()
            ],
        }
        if groups:
            data["groups"] = [
                {"id": row["id"], "name": row["name"],
                 "set_ids": [item["id"] for item in self.group_sets(row["id"])]}
                for row in groups
            ]
        with path.expanduser().open("x", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())

    def import_file(self, path: Path) -> None:
        try:
            data = json.loads(path.expanduser().read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CloneError(f"Cannot read clone-set export {path}: {exc}") from exc
        if not isinstance(data, dict) or data.get("version") not in (1, 2) or not isinstance(data.get("sets"), list):
            raise CloneError("Invalid or unsupported clone-set export.")
        validated = []
        for item in data["sets"]:
            if not isinstance(item, dict):
                raise CloneError("Invalid clone set in export.")
            set_id, name, members = item.get("id"), item.get("name"), item.get("members")
            if not isinstance(set_id, str) or not set_id or not isinstance(name, str) or not name.strip():
                raise CloneError("Invalid clone-set ID or name in export.")
            if not isinstance(members, list):
                raise CloneError("Invalid clone-set members in export.")
            entries = []
            for entry in members:
                if not isinstance(entry, dict):
                    raise CloneError("Invalid clone-set member in export.")
                drive_id, drive_name, relative = (entry.get(k) for k in ("drive_id", "drive_name", "relative_path"))
                if not all(isinstance(value, str) and value for value in (drive_id, drive_name, relative)):
                    raise CloneError("Invalid drive or path in export.")
                relative_path = PurePosixPath(relative)
                if relative_path.is_absolute() or ".." in relative_path.parts or (
                    relative_path.parts and relative_path.parts[0] == ".dsync"
                ):
                    raise CloneError(f"Unsafe clone-set path in export: {relative}")
                for _, other_id, _, other_relative in entries:
                    other = PurePosixPath(other_relative)
                    if drive_id == other_id and (
                        relative_path == other or relative_path in other.parents or other in relative_path.parents
                    ):
                        raise CloneError("Clone members on the same drive must not overlap.")
                entries.append((set_id, drive_id, drive_name, relative_path.as_posix()))
            validated.append((set_id, name, entries))
        groups = data.get("groups") if data["version"] == 2 else []
        if not isinstance(groups, list):
            raise CloneError("Invalid clone groups in export.")
        exported_ids = {item[0] for item in validated}
        validated_groups = []
        for group in groups:
            if not isinstance(group, dict):
                raise CloneError("Invalid clone group in export.")
            group_id, name, set_ids = group.get("id"), group.get("name"), group.get("set_ids")
            if (not isinstance(group_id, str) or not group_id or not isinstance(name, str) or not name.strip()
                    or not isinstance(set_ids, list) or not set_ids
                    or any(not isinstance(item, str) or item not in exported_ids for item in set_ids)
                    or len(set(set_ids)) != len(set_ids)):
                raise CloneError("Invalid clone group definition in export.")
            validated_groups.append((group_id, name, set_ids))
        try:
            with self.conn:
                for set_id, name, entries in validated:
                    old = self.conn.execute("SELECT id, name FROM clone_sets WHERE id=? OR name=?",
                                            (set_id, name)).fetchall()
                    if old:
                        if len(old) != 1 or old[0]["id"] != set_id or old[0]["name"] != name:
                            raise CloneError(f"Conflicting clone-set identity or name: {name!r}.")
                        saved = self.conn.execute(
                            "SELECT set_id, drive_id, drive_name, relative_path FROM members WHERE set_id=?",
                            (set_id,),
                        ).fetchall()
                        if {tuple(row) for row in saved} != set(entries):
                            raise CloneError(f"Clone set {name!r} differs from the local definition.")
                        continue
                    self.conn.execute("INSERT INTO clone_sets VALUES (?, ?)", (set_id, name))
                    self.conn.executemany("INSERT INTO members VALUES (?, ?, ?, ?)", entries)
                for group_id, name, set_ids in validated_groups:
                    old = self.conn.execute(
                        "SELECT id, name FROM clone_groups WHERE id=? OR name=?", (group_id, name)
                    ).fetchall()
                    if old:
                        if len(old) != 1 or old[0]["id"] != group_id or old[0]["name"] != name:
                            raise CloneError(f"Conflicting clone-group identity or name: {name!r}.")
                        saved = self.group_sets(group_id)
                        if {row["id"] for row in saved} != set(set_ids):
                            raise CloneError(f"Clone group {name!r} differs from the local definition.")
                        continue
                    self.conn.execute("INSERT INTO clone_groups VALUES (?, ?)", (group_id, name))
                    self.conn.executemany(
                        "INSERT INTO clone_group_sets VALUES (?, ?)", [(group_id, set_id) for set_id in set_ids]
                    )
        except sqlite3.IntegrityError as exc:
            raise CloneError(f"Invalid or duplicate entries in clone-set export: {exc}") from exc
