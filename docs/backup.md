# Back up and recover your ledger

The backup contains the ledger, archived documents and screenshots, and the ingest configuration. It excludes the mailbox app password, pay-run workbooks and `fixtures/redacted/`. Keep the last two separately until Step 9c covers them. Treat the disk and every restored copy as private.

## Set up once

1. Prepare an encrypted external USB disk. **Keep its encryption password somewhere other than this computer.** Unlock and mount the disk yourself. Check that you can create a folder there and that it supports private file permissions and hard links.
2. Create a dedicated backup folder on the mounted disk. Inside it, create an empty regular file named exactly `.invoice-backup-target`. Never create the marker on the computer to get past a missing-disk warning.
3. Copy [backup.example.json](../backup.example.json) to a private local file. Replace the three placeholders with full, absolute paths. Use ordinary files and folders without symbolic links. Keep everything outside Git checkouts.

| Setting | What to enter |
| --- | --- |
| `ingest_config` | Your ingest JSON file. Its `ledger_db` and `archive_dir` locate the live data. Keep passwords in the separate secrets file. |
| `backup_dir` | The folder containing the marker, separate from the archive and the ledger's folder. |
| `status_file` | A new local filename in an existing private, writable folder separate from the backup and live data. The command creates the file. |

## Run the nightly backup

Replace each placeholder, including its angle brackets. Check that the disk is mounted before each run. Automatic scheduling comes in Step 9c.

```sh
invoice-backup --config "<backup-config-file>" run
```

Wait for one line with `"status": "success"` and a UTC snapshot name. Exit code 0 means success, 2 means the operation failed and 3 means the arguments or configuration need correction. The status file tracks attempts and last successes separately for backup and restore. Check results locally. Email is deferred.

The disk keeps the newest 30 complete snapshots plus the last complete one of every UTC calendar month indefinitely. All snapshots share archive objects. Never delete those objects to free space.

## Test recovery at least quarterly

Choose a new private folder on the computer, with an existing parent, or an empty folder. Keep it separate from the live ledger folder, archive and backup. Leave enough space for the complete restored archive.

```sh
invoice-backup --config "<backup-config-file>" restore --to "<empty-folder>"
```

This selects the newest complete snapshot with a valid manifest. Success means the command verified the files, database, row counts and archive references, including screenshots, then opened the recovered ledger. Record the date, snapshot name and result in a private log. After Step 9a merges, run both commands with the real disk and record both successes before go-live (NU-18).

To test an older copy, use the exact UTC folder name under `snapshots` and another empty destination.

```sh
invoice-backup --config "<backup-config-file>" restore --to "<another-empty-folder>" --snapshot "<YYYYMMDDTHHMMSSZ>"
```

An explicitly named incomplete snapshot can recover available files but always reports failure. A failed restore can leave partial files. Keep them separate and retry in a fresh folder.

## If a command fails

Read `error_category` in the output. Keep the last working copy while investigating.

| Category | What to do |
| --- | --- |
| `config_invalid` | Check the command spelling, both JSON files, absolute paths and folder separation. Remove links from the configured paths. |
| `backup_target_missing` | Check the USB connection, unlock and mount the correct disk, then check the folder, marker and read permissions. |
| `backup_target_same_disk` | The target is on the ledger's device. Point it at the mounted external disk. |
| `backup_ledger_missing` | Check the configured ledger location and permissions. Do not create a blank ledger. If lost, follow recovery below. |
| `backup_already_running` | Wait for the other operation to finish and retry. This attempt leaves status unchanged. |
| `backup_status_failed` | Check the local status folder, permissions, free space and existing status JSON. Preserve damaged status for review. Check whether a snapshot or restored files were already written before retrying. |
| `backup_failed` | Check space, permissions and disk health. A same-second name collision needs a later retry. Check for missing or damaged archive files and an incomplete snapshot. For restore, check the name and empty folder, then try an earlier complete snapshot. Seek help if verification keeps failing. |

## Recover on a new computer

1. Install the pipeline and keep polling stopped. Unlock and mount the original backup disk. Keep its marker and contents intact.
2. Recreate the local backup settings from the example. If the original ingest file is unavailable, point `ingest_config` to a temporary local JSON file containing only `{"ledger_db":"<absolute-future-ledger-file>","archive_dir":"<absolute-future-archive-folder>"}`. Replace both placeholders. These live locations can be missing and must be separate from the recovery folder. Restore needs neither the old database nor a password for the mailbox.
3. Run the quarterly restore command. Only after success, place the recovered `ledger.db` and entire `archive/` in their new private locations without overwriting existing data. Use the recovered `ingest.json` as the full configuration. Update its paths for this computer and point `ingest_config` at it.
4. **Create a new mailbox app password.** It is absent from the backup. Save it in the owner-only secrets file referenced by the full ingest configuration. Check the settings before resuming polling and reconcile messages received since the snapshot.
