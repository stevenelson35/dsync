# dsync

Safe, checksum-backed synchronization for removable drives.

dsync stores an identity marker and a SQLite inventory in `.dsync/` on every registered drive.
It uses `rsync` for transfer, but keeps its own persistent SHA-256 inventory for fast incremental
rescans and strong later verification. It does not stage a laptop copy.

## Requirements

- Python 3.12+
- [`uv`](https://docs.astral.sh/uv/)
- `rsync`

## Install

```sh
git clone git@github.com:stevenelson35/dsync.git
cd dsync
uv sync
```

## Register drives

Register each physical drive once. The root should be the top of the dataset, not necessarily the
drive's filesystem root.

```sh
uv run dsync init /mnt/e/archive --name archive-a
uv run dsync init /mnt/f/archive --name archive-b
uv run dsync init /mnt/g/archive --name archive-c
```

Registering a copy from a cloned `.dsync` marker is unsafe. Mount each drive and initialize it
independently so every drive has a unique identity.

## Scan

```sh
uv run dsync scan /mnt/e/archive
uv run dsync scan /mnt/f/archive
```

Normal scans reuse SHA-256 values when a file's size and nanosecond modification time are unchanged.
Use `--full` periodically or after suspected corruption:

```sh
uv run dsync scan /mnt/e/archive --full
uv run dsync scan /mnt/f/archive --full
```

## Compare

```sh
uv run dsync compare /mnt/e/archive /mnt/f/archive
uv run dsync compare /mnt/e/archive /mnt/g/archive --paths
```

Exit status `2` means the inventories differ.

## Synchronize

Synchronization is always a dry run unless `--apply` is present:

```sh
uv run dsync sync /mnt/e/archive /mnt/f/archive
uv run dsync sync /mnt/e/archive /mnt/f/archive --apply
```

Add `--checksum` for content-based transfer comparison:

```sh
uv run dsync sync /mnt/e/archive /mnt/f/archive --checksum
```

Deletion requires `--delete` and confirmation of the target drive's registered name:

```sh
uv run dsync sync /mnt/e/archive /mnt/f/archive --apply --delete
```

For a deliberate unattended operation:

```sh
uv run dsync sync /mnt/e/archive /mnt/f/archive --apply --delete --yes-delete
```

After an applied sync, dsync performs a full target scan and refuses to report success unless every
source file exists with the expected SHA-256. If extras are allowed, the source and target are not
required to match target-only files.

## Batch inbox synchronization

The repository's inbox helper registers missing markers, dry-runs each inbox from `E:` to `D:` and
`F:`, and waits for confirmation before applying those copies:

```sh
scripts/sync_inboxes.sh
```

It processes `psort_inbox` followed by `psort_inbox_2` through `psort_inbox_13`. Use `--start` or
`--end` to process a subset. For a deliberate unattended run, add `--yes-apply`; this still performs
and displays both dry runs before applying:

```sh
scripts/sync_inboxes.sh --start 5 --end 8 --yes-apply
```

The helper never passes `--delete`, so files present only on `D:` or `F:` are retained.

Each run writes its output to a new file under `~/dsync-logs/` and prints the log path at startup.
During each sync, it reports completed file counts for source and target inventory scans and target
verification, and streams rsync's progress during its file-checking and transfer phase. File totals
are unknown until each inventory scan finishes. Rsync's progress estimates apply to its own phase,
not the entire batch, and can change as files are discovered. A separate 30-second heartbeat reports
the current operation and elapsed time even when it makes no progress; it does not prove that the
underlying command is advancing. The final log line records exit status and total elapsed time. After
a reboot, a log without that line indicates the run did not exit normally.

For the same progress output when syncing a single pair directly, add `--progress` to `dsync sync`.

## Portable clone-set definitions

The `clones` commands manage definitions, compare members, and queue individual files for copying.
Register each root with `dsync init`, then create a set and add directories within those roots:

```sh
uv run dsync clones create Photos
uv run dsync clones add Photos /mnt/e/archive /mnt/e/archive/photos
uv run dsync clones add Photos /mnt/f/archive /mnt/f/archive/photos
uv run dsync clones list
uv run dsync clones compare Photos --paths
uv run dsync clones export ~/photos-clones.json
```

Adding a member records its directory; it does not scan or copy files or add the member to existing
jobs. Use **Remove member** in the dashboard or `uv run dsync clones remove Photos 2` (using the
number from `clones list`) to review and confirm a records-only removal, even when the drive is
offline. The member's files are never deleted; its cached comparison entries are removed. Compare
again after changing membership. Removal refuses members with unfinished, pending, staged, or
local-pending job work. Fully completed or cancelled references are pruned from local history;
it does not discard or cancel active jobs or change member files.

Membership changes are local to the registry: update other computers separately. Old clone-set
exports and exports from a differently configured registry are rejected rather than updating an
existing definition, and existing jobs on other computers are not modified.

For an interactive view, run `uv run dsync tui`. The initial dashboard lists clone sets, member
availability, and pending propagation-job counts. Create sets and add members by typing paths or
using **Browse** to choose a previously registered root and a directory inside it. The picker omits
directory symlinks and `.dsync`; use **Add + another** to add multiple members. Roots must first be
registered with `dsync init`. Select a set to compare it or open a two-pane
file browser. Comparison scans and updates the local comparison index; it does not change
the files being compared. For a differing regular file, select a member's version and queue it for
propagation. Queueing asks for confirmation and rechecks the selected source; it does not copy files.

Use **Groups** on the dashboard to create a named group of existing clone sets, such as the
13 psort inbox sets. Choose **New**, enter a name, check its sets, and save; **Edit** changes the
group definition. Selecting a group checks all its sets by default. Uncheck individual sets or use
**Select all** and **Clear all**, then choose **Compare selected**. The checked sets are compared
sequentially; **Full rehash** reads every file instead of reusing cached checksums. Results identify
matching sets, differing paths (up to five examples), and errors; a failed set does not prevent
subsequent sets from being compared. For complete details or to queue copies, compare an individual
set from the dashboard. Comparison changes the local comparison index, not the compared files.

Clone-set exports include group definitions when groups exist; these exports use format version 2,
which older dsync versions cannot import. The current version still imports version 1 exports.
Imports do not overwrite conflicting group definitions, and group membership changes are not
automatically synchronized between computers.

In either browser path field, type a directory prefix to see a suggested directory. Press the
right-arrow key at the end of the field to accept it, then Enter or **Open** to browse it.
Suggestions are case-sensitive; type `.` to include hidden directories. Tab still moves focus.
To queue several differences, select the desired source version for each file and use **Mark**.
Marks persist across result pages, but not after leaving the results screen; choose **Queue marked**
to review them and their clone membership.
Queueing stops on the first error: earlier jobs remain queued and unqueued files stay marked for retry.
**Suggest missing** reviews the current results page for regular files that had one scanned version
but were missing from at least one member. It excludes existing marks and paths with pending
propagation jobs at the time of the check, and selects one matching copy as the proposed source. Review the
suggestions before marking them; marking creates no jobs. A missing file may have been intentionally
deleted, so these suggestions restore copies rather than propagate deletions. Queueing and applying
still require separate confirmations, and changed or conflicting files are not overwritten.
Select **Jobs** on the dashboard to review and apply jobs, or use
`dsync clones queue-apply <job-id>`. Applying requires a separate confirmation showing the source
and pending targets. Conflicting files are not overwritten; directory jobs refuse symlinks and
non-directory conflicts while preserving existing directories. Offline targets remain pending.
Interrupted jobs can be retried.
In **Jobs**, **Apply pending jobs** previews every currently pending propagation job and its targets
for one confirmation. Only the jobs shown are applied. The batch stops on the first error; earlier
copies, created directories, and any partial progress remain, while offline targets stay pending for
a later retry.
To abandon a propagation job, select it under **Jobs** and choose **Cancel job**, or use
`dsync clones queue-cancel <job-id>`. Review the targets and confirm. Remaining targets are
cancelled; completed copies, created directories, and partial files are left untouched. Cancellation
does not undo prior operations.

The browser can create a directory tree after preview and confirmation. It creates directories only
in the selected location; they are not automatically queued for other clones. Existing final
destinations are not replaced, and interruption or failure can leave newly created parent directories.
The browser can also rename regular files and directories outside clone sets after preview and
confirmation. It does not overwrite existing destinations, follow symlinks, or rename paths used by
pending copies. Use **Clone rename** for a regular file in the selected clone set; it previews and
renames that copy, then queues other members for separate confirmation under **Renames**.
The local **Rename** action blocks clone members and their parents; directory renames are also
blocked while clone drives are unavailable or unmapped. The active local registry and its parent
directories cannot be renamed. Safe renaming requires Linux or WSL and
filesystem support for atomic no-replace renames and directory fsync. Avoid changing files or
remounting drives during these operations.

To rename several unrelated local files or directories, mark them and choose **Rename marked**.
Enter a prefix and/or suffix (the suffix is appended after the complete name), then preview the
exact names before confirming. The entire selection is rechecked before starting, and each entry
is rechecked before its rename. Existing destinations are never overwritten. The batch stops at
the first error without undoing earlier renames and is not journaled or resumable; inspect the
reported paths before retrying. Clone paths and other protected paths cannot be renamed this way.
For several regular files in one clone member, **Rename clone marks** previews a prefix and/or
suffix for every marked file and journals each selected-source rename. Other members are not
renamed until separately reviewed and confirmed under **Renames**. The batch stops at the first
error without undoing earlier renames; if the current source rename was journaled but interrupted,
review and resume it under **Renames**. Marked directories can also be renamed this way, in a
directory-only batch. Their journaled target moves require separate confirmation under
**Directory moves**; mixed file and directory batches are refused.

For paths outside clone sets, **Local move >** previews and moves one file or directory
to the directory open in the other pane. It never overwrites a destination and does not create clone
jobs. Same-filesystem moves use an atomic rename. Across filesystems, one regular file at a time
is copied and verified before its source is removed; cross-filesystem directory moves are not
supported for local paths outside clone sets. Clone members, active registry files, symlinks, and
conflicting pending jobs remain protected. A failure after a same-filesystem move may require
checking both paths.

Cross-filesystem file moves are journaled in the local registry before copying or removal starts.
They retain the source until a verified destination is published and rechecked, and use exclusive
hidden staging names. Ordinary permission bits and modification time are preserved when supported;
ownership, ACLs, extended attributes, and other metadata are not guaranteed. During a move,
**Pause** requests a stop at a safe checkpoint. On the dashboard, **Local moves** lists journaled
moves and provides separately confirmed resume, pause, cancellation, and reconciliation. The CLI
offers `dsync local-move-list`, `local-move-resume ID`, `local-move-cancel ID`, and
`local-move-reconcile ID`. Cancellation retains the verified original source and any partial or
published destination; it is refused if the source has been staged. If interruption leaves a
missing staged source, inspect both source names and the destination before reconciling; this
records a resolution, not proof of removal. A crash during partial-file creation can leave a
partial that must be inspected; cancel the job before manually handling it. A changed directory
identity or remount prevents automatic resumption. Do not copy the live registry between
computers or change files and mounts while a move is running.

To move several unrelated entries, select each in one pane and use **Mark**, then choose
**Move marked** to review their exact paths in the other pane. Marks survive pagination and
refreshes, but are cleared when changing directories. All entries are checked before confirmation
and rechecked before the batch starts; each move is checked again individually. The batch stops at
the first error without undoing earlier moves. Successfully moved entries are unmarked; after a
failure, inspect both paths for the failed entry before retrying. **Clear marks** removes the
remaining selection. No clone job is created. Same-filesystem batches are not journaled or
resumable. Across filesystems, the batch accepts regular files only and journals each file
individually; **Pause** requests a safe stop, and interrupted file moves can be reviewed and
resumed under **Local moves**.
For several regular files within one clone member, **Move clone marks** previews the selected
files and the other pane's destination, then journals each source move. Other members require
separate confirmation under **Renames**. The batch stops at the first error; an interrupted
journaled source move can be reviewed and resumed under **Renames**. The source and destination
may be on different filesystems; the destination is copied and verified before the source is removed.

The same **Move clone marks** action also supports marked directories, but a batch must contain
only files or only directories. Each selected directory is independently tree-verified and journaled;
the destination parent must already exist inside the same clone member. Only the selected member moves
initially. Review and confirm other members separately under **Directory moves**. Earlier directory
moves remain completed if a later one fails; an interrupted current move can be resumed under
**Directory moves**. Cross-filesystem directory moves copy and verify the full tree before removing
the source. **Pause** stops at a safe checkpoint; review any journaled current move there,
then select remaining directories again. A failed partial copy may leave a hidden
`.dsync-move-<id>.partial` tree at the destination; inspect it before retrying. If source cleanup
was interrupted, the verified destination and hidden `.dsync-move-<id>.source` tree remain
reviewable through **Directory moves**.

For an existing directory inside a clone member, **Queue tree** verifies the tree and previews its
directories and regular files, then queues them atomically for separate confirmation under **Jobs**.
Directory jobs create missing directories without following symlinks or replacing files. This does
not copy into the selected member, overwrite different files, or delete extras on targets. Copying
an outside directory into a clone member, use **Copy to other pane**. It copies regular files and
directories (including empty-directory-only trees), refuses symlinks, and queues propagation for
both files and directories. **Pause** stops the copy/queue operation at a safe checkpoint. Tree
queueing stops at a safe checkpoint; a stopped batch queues no jobs.

For a file or directory outside clone sets, **Local copy >** previews and copies it to the
other pane, including across filesystems. It retains the source, never overwrites a destination,
and creates no clone job. Directory copies include only regular files and directories; symlinks,
special files, and `.dsync` metadata are refused. Contents are verified before publishing the
destination. Nested files and directories use ordinary permission bits filtered by the process umask;
the top-level copied directory remains private (`0700`). Timestamps and other metadata are not
preserved. An interrupted or failed copy may leave a hidden
`.dsync-local-copy-*.partial` file or directory, or a completed destination. Check the reported
paths before retrying; partial copies are not automatically resumed or deleted.

For several files or directories outside clone sets, use **Mark** and **Copy marked** to review and
confirm copies into the other pane, including across filesystems. A batch must contain only regular
files or only directories; mixed selections are refused. Each directory tree is checked for regular
files and directories only, then verified before publishing. All marked entries are checked before
confirmation and again before copying begins. The batch stops at the first error, retains sources
and earlier copies, and unmarks successful copies. Inspect any reported
partial or completed destination before retrying. Like local bulk moves, this batch creates no
clone job and is not journaled or resumable.

For a regular file or directory tree outside clone sets, **Local delete...** previews permanent
deletion and requires typing `DELETE`. It has no recycle bin or undo and creates no clone job.
Before staging, the entire tree is checked; symlinks, special files, mount points, and `.dsync`
metadata are refused. A tree changed after preview must be reviewed again. The entry is renamed
to the displayed hidden staging name, then its contents are unlinked
without following links. If interrupted or a failure occurs, inspect the original and staging paths;
the staged tree may be intact, partly deleted, or fully removed. Clone paths, the registry, pending
copy sources, and directory paths that cannot be checked safely remain protected. Avoid changing
files or directories during deletion.

For several unrelated local files or directory trees, use **Mark** and **Delete marked** to
review every original and staging path, then type `DELETE` to confirm permanent deletion. The
entire selection is checked before confirmation and again before deletion starts, and each entry
is rechecked before it is deleted. The batch stops at the first error without undoing earlier
deletions. Successfully deleted entries are unmarked; inspect the reported original and staging
paths for a failed entry before retrying, since a staged directory tree may be partly deleted.
This local-only batch creates no clone job and is not journaled or resumable.

For a regular file in the selected clone set, **Quarantine** previews and renames only that
copy to a hidden sibling whose name preserves its original filename. It does not delete the file,
free space, change other members, or create a propagation job. Select the quarantined file in
the browser and choose **Restore** to preview a rename back to its original name; an existing
destination is never overwritten. Quarantined files remain visible in dsync comparisons, and
missing-copy suggestions can still propose restoring the original from another member.
Pending conflicting jobs block both actions. A filename that is too long to preserve is rejected.
If the operation is interrupted, check both displayed names before retrying; the quarantine name
itself retains the original name. This is not deletion or deletion propagation.

For a regular clone file, **Quarantine clones** previews a journaled quarantine using the same
hidden name on each member. Confirming it quarantines the selected copy and queues the other
members; review and confirm those targets separately under **Renames**. Only matching contents
are renamed, existing names are never overwritten, and missing or offline targets remain pending.
Interrupted source or target renames can be resumed under **Renames**. This is reversible
preparation, not permanent or propagated deletion; no file is deleted by this action.

Select a quarantined clone file and choose **Restore clones** to preview a journaled return to
its original name. Confirming restores the selected copy and queues the others for separate
confirmation under **Renames**. Only matching files with the exact same quarantine name are
eligible; independently quarantined copies with different names remain pending and are not
guessed. Existing originals are never overwritten, and a pending conflicting quarantine must
be resolved first. Interrupted source and target renames can be resumed under **Renames**.

For clone directories, **Quarantine clones** and **Restore clones** use the directory-move journal
instead. The selected tree is renamed first; separately review and confirm matching trees under
**Directory moves**. Empty directories are retained; these move operations do not delete data.
Permanent propagated directory deletion can be queued from the browser or CLI.

To permanently delete a quarantined regular file locally, select it and choose **Delete...**. Review the
exact path and type `DELETE` to confirm. This removes only the selected copy, with no recycle bin
or undo; it does not queue or propagate deletion to other members. The file is first renamed to
another quarantine name and verified; if interrupted, check both displayed quarantine names before
retrying. A failure during or after unlink can leave the outcome uncertain. Pending conflicting jobs
block deletion. This requires Linux or WSL with atomic no-replace rename and directory-fsync support.
Avoid changing files or remounting drives while deletion is running.

To propagate deletion of an ordinary file, select it in the browser and choose **Delete...**.
Type `QUEUE` to record a journaled deletion for all clone members without changing any files.
The selected file must exist in each member with matching content when the job is applied. For
quarantined files, first use **Quarantine clones** and apply that rename to the desired members;
then select the quarantined file and queue it the same way. On the dashboard, **Deletions** shows
each job, its source, staging name, and per-target state. **Apply...** requires typing `DELETE`;
**Cancel job...** and **Reconcile...** each have their own confirmation. Reconciliation also
requires the target ID shown in the job details. During application, **Pause** requests a stop
at a safe checkpoint; review the target states and confirm again to resume. A file being verified
may already have been staged when the pause takes effect.

To queue several quarantined clone files, mark them, choose **Queue clone deletes**, review the
files and members, and type `QUEUE`. This creates individual deletion jobs without deleting files.
Under **Deletions**, **Apply pending jobs...** previews the exact pending jobs and targets and
requires typing `DELETE`. Only those reviewed jobs are applied; jobs created later are excluded.
The batch stops on the first error without undoing earlier deletions. Missing or offline targets
remain pending, and **Pause** stops at a safe checkpoint. Review target states before resuming.

Alternatively, use the CLI to preview and queue the exact quarantined name:

```sh
uv run dsync clones delete-queue SET MEMBER_NUMBER RELATIVE_QUARANTINE_PATH
uv run dsync clones delete-queue SET MEMBER_NUMBER RELATIVE_QUARANTINE_PATH --queue
uv run dsync clones delete-list
uv run dsync clones delete-apply DELETION_ID
```

Queueing changes no files. Applying is irreversible and requires typing `DELETE`; it includes
the selected member and deletes only exact-name, content-matching ordinary or quarantined regular
files. Different contents, recreated paths, and conflicting jobs stop the operation.
Unavailable or missing copies remain pending. A target is journaled as staged before unlink;
after interruption, review the target states and all displayed names before retrying. If a staged
file is missing, its outcome is uncertain: inspect it and use `delete-reconcile DELETION_ID
TARGET_ID` only after deciding to record that pending or staged target as resolved. This does not prove or perform
deletion. `delete-cancel DELETION_ID` cancels remaining targets without restoring earlier deletions;
all remaining members must be online and have no staging file. While a job is pending, related
operations and adding members to the set are blocked.

To permanently delete a quarantined directory tree across clone members, use the separate
directory-deletion journal. Preview and queue it with:

```sh
uv run dsync clones directory-delete-queue SET MEMBER_NUMBER RELATIVE_QUARANTINE_DIRECTORY
uv run dsync clones directory-delete-queue SET MEMBER_NUMBER RELATIVE_QUARANTINE_DIRECTORY --queue
uv run dsync clones directory-delete-list
uv run dsync clones directory-delete-apply DIRECTORY_DELETION_ID
```

In the browser, select a quarantined directory and choose **Delete clone tree...**. Type `QUEUE`
to create the job without changing files. The Deletions screen lists file and directory jobs
together and provides the same separately confirmed apply, cancel, and reconcile actions.

The CLI requires typing `DELETE` before applying. Every available target must have the exact
queued tree manifest; changed content, symlinks, special files, mount points, or a recreated
original name stop deletion of that target. Targets are staged and journaled independently;
interrupted partial tree removal can be resumed safely. Missing staged directories require
inspection and explicit resolution with
`directory-delete-reconcile DIRECTORY_DELETION_ID TARGET_ID`. Remaining unstaged targets can be
cancelled with `directory-delete-cancel DIRECTORY_DELETION_ID`; completed targets are not restored.
While the job is pending, conflicting clone operations, member additions, and removal of affected
members are blocked. Requires Linux or WSL with safe directory-relative deletion support.

File and directory deletion jobs are not included in clone-set or rename exports. To move a
deletion definition between computers, first export and import the matching clone set, then run
the matching file or directory commands:

```sh
uv run dsync clones delete-export DELETION_ID deletion.json
uv run dsync clones delete-import deletion.json
uv run dsync clones directory-delete-export DIRECTORY_DELETION_ID directory-deletion.json
uv run dsync clones directory-delete-import directory-deletion.json
```

Newly imported jobs record targets as pending and do not trust completion from another computer;
reimporting an existing job preserves its local state. Missing files therefore remain pending even if deleted elsewhere; inspect
them rather than assuming the job can prove deletion. Imported jobs still need confirmation.
An export containing a cancellation requires `--accept-cancellation` on import after review;
remaining local members must be mapped and accessible with no staging files. A cancelled job
cannot be reactivated by importing an older active export. Exports require matching current
membership; export a job before changing membership. Do not copy the live registry between
machines. Use Linux or WSL with atomic no-replace rename and directory-fsync support, and avoid
changing files or remounting drives while the job runs.

Directory-deletion exports also omit per-target completion. A new import starts every target as
pending and requires separate confirmation before deletion. Importing an export with a cancellation
requires `--accept-cancellation` after reviewing local staging directories; an existing active
job is cancelled only if all remaining targets are unstaged and safe to cancel.

To copy a regular file into a clone, select it in one pane, open the destination directory in the
other pane, and choose **Copy to other pane**. The destination must be inside a member of the
selected clone set. Review and confirm the copy; the source remains in place and propagation is
queued for separate confirmation under **Jobs**. Interrupted copies can be reviewed and resumed
under **Copies** on the dashboard. Resuming shows the current destination mapping and members for
review. **Pause** stops the copy at a safe checkpoint; review **Copies** and **Jobs** before resuming.
Different destination files are not overwritten.

For several regular files, mark them and choose **Copy clone marks**. The batch reviews each source,
destination, and clone member, then journals each confirmed copy independently. Target propagation
still requires separate confirmation under **Jobs**. The batch stops at the first error; earlier copies
remain and an interrupted copy can be resumed under **Copies**. **Pause** stops at a safe checkpoint;
review any interrupted copy under **Copies**, then select remaining entries again. Marked directories are copied as complete trees, and file and directory jobs are queued for
separate confirmation. Empty directories are preserved on other clone members when those jobs are
applied.

To move a regular file, select it in one pane, open a directory in the same clone member in the other,
and choose **Move to other pane**. Review and confirm the move; the selected file is moved, not copied,
and the other members are queued for separate confirmation under **Renames**. Interrupted moves can
be reviewed and resumed there. Ordinary-file deletion propagation can be queued from **Delete...**
in the browser and is reviewed separately under **Deletions**.
Press Escape in the browser or comparison results to return to the dashboard.

Definitions and local path mappings are stored in `~/.local/share/dsync/clones.sqlite3`. Keep this
live SQLite database on local storage, not in OneDrive. Copy the exported JSON to the other computer,
then run `uv run dsync clones import <file>` and `uv run dsync clones map <registered-root>` for
each connected root. The export contains drive identities and relative paths, not local mount paths.
Import refuses conflicting definitions instead of overwriting them. This export contains clone-set
and group definitions, not inventories or jobs.

To locate known drives after their mount paths change, search a directory containing the mount points:

```sh
uv run dsync clones discover /mnt --depth 2
uv run dsync clones discover /mnt --depth 2 --apply
```

The first command previews mappings; the second searches again and applies the displayed mappings.
Depth counts directory levels below the search path: depth 2 finds `/mnt/e/archive`. Discovery checks
drive markers, not file contents; it skips directory symlinks and stops if a directory cannot be read.
Search deeply enough to include all registered roots: duplicate markers in the searched paths, or at
an existing mapping, cause discovery to refuse to choose. A stale mapping whose path now belongs to
another discovered drive is shown and removed; other mappings are left unchanged. Do not disconnect
or remount drives during discovery or other clone operations.

Comparison requires every member to be mapped and accessible. It checks relative paths, directories
(including empty ones), and regular-file contents, and refuses symlinks or other special files rather
than silently reporting equality. It reports differences with exit status 2. Scans are sequential, not
an atomic snapshot: avoid changing files or disconnecting drives during a comparison. The local
inventory reuses hashes when size, timestamps, device and inode match; run `clones compare Photos --full`
to rehash every file. Initial and full scans of large drives can take a long time.

### Queue a known file

If a file is already present in one member, record its relative path without rescanning the entire
set. Use the member number printed by `clones list`:

```sh
uv run dsync clones queue-add Photos 1 'trip/image.jpg'
uv run dsync clones queue-list
uv run dsync clones queue-apply <job-id>
```

Adding a job hashes the source but does not copy files. Applying displays the source and pending
targets and asks for confirmation. It checks the source again, copies to available targets, and
verifies each copy. Existing files are never overwritten: identical files are verified; conflicting
files stop the job. Offline or unmapped members stay pending; reconnect or remap them and apply again.
Jobs and per-target completion are stored in the local database. A retry can reuse a matching partial
file in the target root's `.dsync/partials/` directory. A mismatched partial stops the job and must be
reviewed before removing it. Copies are reread twice before publishing, which adds I/O for large files.
Avoid changing source or target files during a job. Copying currently requires Linux or WSL, plus target
filesystem support for hard links and directory fsync; failures are reported without marking the target
complete.

To move job definitions between computers, export a new file to OneDrive, wait for it to finish
syncing, and import it after importing the clone-set definitions:

```sh
uv run dsync clones queue-export ~/jobs-export.json
uv run dsync clones queue-import ~/jobs-export.json
```

Job exports contain no local mount paths or completion states. Imported targets start pending and
are rechecked when applied; reimporting an existing job does not undo its local completion state.
Import rejects a job if its clone-set membership no longer matches the export; create a new job when
members have been added or removed.
Keep the live SQLite database on local storage and do not run jobs against the same drives from
multiple computers at once. Exports are explicit snapshots, not automatic two-way synchronization.
Adding a file to a clone by other means does not automatically queue it; use `queue-add`.
Job exports also include cancellation records. Review them before importing with
`dsync clones queue-import <file> --accept-cancellations`; this cancels matching local jobs without
removing files. Other computers retain their previous jobs until they import that newer snapshot.
An older snapshot cannot reactivate a job cancelled in the local registry. Use a dsync version
supporting version 2 job snapshots on both computers; older versions reject the new exports.

### Copy a file into a clone

`copy-to` previews by default. `--apply` copies a single regular file into the selected member and
automatically queues that file for the other members. It never removes the original or overwrites a
different destination file. Propagation remains a separate, confirmed operation:

```sh
uv run dsync clones copy-to Photos 1 ~/incoming/image.jpg 'trip/image.jpg'
uv run dsync clones copy-to Photos 1 ~/incoming/image.jpg 'trip/image.jpg' --apply
uv run dsync clones queue-list
uv run dsync clones queue-apply <job-id>
```

The copy is journaled before destination writes. If interrupted, inspect `dsync clones copy-list`
and use `dsync clones copy-resume <copy-id>`, or select **Copies** in the TUI; either asks before
proceeding. The verified copy and
its propagation job are recorded together, so retrying does not duplicate the job. Pending copy
journals contain a local source path and are not included in portable job exports. Finish the copy
on its original computer, then export its propagation job for use elsewhere. If the file was copied
but the original computer is unavailable, remap the destination drive on the other computer and use
`queue-add` on the copied file. If the original file is unavailable when resuming on the original
computer, a fully written partial can still be verified and published; an incomplete or mismatched
partial is kept for review.
If clone membership or mappings change during a copy, the copied file may already exist but
propagation is not queued; review and resume the pending copy with the current members.
In **Copies**, **Resume pending copies** previews all resumable pending copies together; cancelled
copies are excluded. Only the displayed copies are resumed, and the batch stops on the first error.
Earlier copies and any partial progress remain. **Pause** stops a single or batch recovery at a safe
checkpoint; review **Copies** and **Jobs** before resuming. Each verified copy queues propagation, which still
requires separate review and confirmation under **Jobs**.

### Rename or move a clone file

The CLI can rename one regular file and queue the same rename for other members:

```sh
uv run dsync clones rename-file Photos 1 'trip/image.jpg' 'new-name.jpg'
uv run dsync clones rename-file Photos 1 'trip/image.jpg' 'new-name.jpg' --apply
uv run dsync clones rename-list
uv run dsync clones rename-apply <rename-id>
```

The first command previews; `--apply` renames only the selected copy and records pending targets.
Applying targets asks for separate confirmation. It checks each file against the original content,
does not overwrite either name, and leaves missing or offline targets pending. If interrupted before
the source rename is recorded as complete, review `rename-list` and use `rename-resume <rename-id>`.
The TUI dashboard's **Renames** button can also review, resume, and apply these jobs with confirmation.

## Reconcile a clone set or group

For a set with missing copies, preview and apply a consolidated reconciliation:

```sh
uv run dsync clones reconcile "psort inbox 1"
uv run dsync clones reconcile "psort inbox 1" --apply
```

The preview reports differing paths, missing-copy actions, and differences that require
manual review. `--apply` queues and applies only missing regular-file copies, does not
delete files, leaves conflicts unchanged, and performs a final full verification.

To reconcile every set in a named clone-set group:

```sh
uv run dsync clones reconcile-group "psort inboxes"
uv run dsync clones reconcile-group "psort inboxes" --apply
```

The TUI group screen provides the same flow as **Check and restore missing**. It displays
frequently updated set and file progress, previews all missing-copy actions and conflicts,
then requires one confirmation before copying. **Pause** requests a stop at a safe
checkpoint. Earlier completed copies remain, pending jobs remain retryable, and rerunning
the reconciliation resumes from the remaining differences.
Pending renames block conflicting copy and propagation jobs.

To rename or move a directory within a clone member, browse to its parent and select the directory.
Choose **Clone dir move**, enter the destination path relative to that clone member, and preview before
confirming. The selected directory tree is hashed and journaled before it is renamed. Parent directories
must already exist, symlinks and dsync metadata inside the selected tree are rejected, and existing
destinations are never overwritten. Other members are checked against the recorded tree and moved only
after separate confirmation. Missing, offline, or different target trees remain pending. Use the dashboard's
**Directory moves** button to review and resume source moves or apply pending targets. A partially completed
source move can be resumed from its journal; if a tree changes after a move, inspect both names before retrying.
The screen also offers separately confirmed batches for pending sources and queued targets. It rechecks
the reviewed job list before starting, stops on the first error, and leaves offline targets pending.
**Pause** requests a stop at a safe checkpoint; the current move may need recovery and its two paths
should be inspected before resuming.

To move one regular file to a different directory within the same clone member, use paths relative to
that member. The destination directory must already exist, and its path may not contain symlinks. The first
command previews; the second moves only the selected copy and queues the other members:

```sh
uv run dsync clones move-file Photos 1 'trip/image.jpg' 'archive/image.jpg'
uv run dsync clones move-file Photos 1 'trip/image.jpg' 'archive/image.jpg' --apply
uv run dsync clones rename-list
uv run dsync clones rename-apply <rename-id>
```

Moves use the same journal, recovery, confirmation, and conflict checks as renames. A missing target
directory leaves that target pending; dsync does not create it. File and directory moves may cross
filesystems by copying and verifying before removing the source; existing destinations are never
overwritten. Renames and moves require
Linux or WSL with atomic no-replace rename and directory-fsync support. Avoid changing files or
remounting drives during operations.

To transfer queued renames between computers, finish the source rename and export a new snapshot:

```sh
uv run dsync clones rename-export ~/renames-export.json
uv run dsync clones rename-import ~/renames-export.json
```

Import clone-set definitions first. Use a dsync version supporting moves on both computers when the
snapshot contains moves; older versions reject those jobs. Imported targets start pending, and applying them still requires
confirmation. Reimporting does not reset local completion. Snapshots do not synchronize automatically;
keep the live database local and do not operate on the same drives from multiple computers at once.

In **Renames**, **Apply queued targets** previews all queued rename and move jobs with pending
targets for one confirmation. Source operations that still need recovery are excluded; use
**Resume pending sources** to review and resume them as a separate batch. Source recovery never
applies the other members' targets automatically. Only the displayed jobs are applied, and the
batch stops on the first error.
Earlier changes remain, and an interrupted job may have completed some targets. Missing or offline
targets remain pending for a later retry.

**Queue deletions** reviews destinations from fully applied rename and move jobs whose files still
match the recorded content, then queues one deletion job per file. Only the latest history entry
for a destination is used; superseded entries and missing destinations are listed as excluded.
Changed files stop the review. Queueing changes no files, does not remove rename history, and
permanent deletion still requires a separate review and `DELETE` confirmation under **Deletions**.
If queueing stops partway through, earlier deletion jobs remain queued.

## Verify

```sh
uv run dsync verify /mnt/f/archive
uv run dsync verify /mnt/f/archive --full
uv run dsync verify /mnt/f/archive --full --json ~/dsync-reports/archive-b.json
```

Exit status `2` means a file was changed or disappeared since the previous inventory.

## Safety model

- A source drive is never modified by `sync`.
- `.dsync/` metadata is excluded from rsync.
- rsync dry-run is the default.
- `--apply` is required for copies.
- Deletion requires an explicit target-name confirmation or `--yes-delete`.
- A full SHA-256 scan verifies copied files after an applied sync.
- Each drive gets its own UUID marker; dsync refuses to synchronize roots whose markers are identical.
- Symlinks and other non-regular files are skipped by both inventory and rsync.
- Source and target must currently be on different filesystems.
- On WSL DrvFS/Windows targets, dsync omits timestamp preservation and forces checksum comparison.
  Windows drives do not always permit rsync to set file times, while content hashing remains reliable.

For recovery, keep at least one drive offline/offsite, back up the psort state separately, and copy
small `.dsync` inventories into cloud storage periodically.
