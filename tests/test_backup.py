"""Synthetic backup guards, ledger capture and archive coverage."""

import builtins
import fcntl
import io
import json
import multiprocessing
import os
import secrets
import sqlite3
import stat
import tomllib
from contextlib import closing
from dataclasses import replace
from datetime import date
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from payrun_helpers import add_invoice, add_statement

from pipeline import backup, evidence, ingest
from pipeline.archive import ArchiveWriter
from pipeline.documents import ExtractionResult
from pipeline.ledger import Ledger

CANARY = "CANARY-INV"
MARKER = ".invoice-backup-target"


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, default=str) + "\n", encoding="utf-8")


def update(path, **changes):
    write_json(path, {**json.loads(path.read_bytes()), **changes})


def drop(path, key):
    data = json.loads(path.read_bytes())
    data.pop(key, None)
    write_json(path, data)


def expect_config_invalid(world, path=None):
    with pytest.raises(ingest.ConfigError, match="^config_invalid$"):
        backup.load_config(path or world.config_path)


def status_record(world):
    return json.loads(world.status_file.read_text(encoding="utf-8"))


def live(world):
    """Materialize the real ledger and archive the configs point at."""
    with closing(Ledger(world.ledger_db, world.archive_dir)) as ledger:
        add_invoice(ledger, CANARY, 1234, date(2026, 12, 1))


def refused(world, category, operation="run"):
    with pytest.raises(backup.BackupError) as exc, backup.attempt(world.config_path, operation):
        pytest.fail("guard allowed the operation")
    assert exc.value.category == category


def hold_directory_lock(directory, conn):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    conn.send("locked")
    conn.recv()
    # No explicit close: process exit releases the flock.


@pytest.fixture
def world(tmp_path):
    w = SimpleNamespace(
        tmp_path=tmp_path, live=tmp_path / "live", ledger_db=tmp_path / "live/ledger.db",
        archive_dir=tmp_path / "archive", target=tmp_path / "target",
        marker=tmp_path / "target" / MARKER, status_dir=tmp_path / "status",
        status_file=tmp_path / "status/status.json", secrets_path=tmp_path / "secrets.json",
        inputs=tmp_path / "inputs", ingest_path=tmp_path / "inputs/ingest.json",
        config_path=tmp_path / "inputs/backup.json",
    )
    for directory in (w.live, w.target, w.status_dir, w.inputs):
        directory.mkdir()
    w.marker.write_bytes(b"target")
    write_json(w.secrets_path, {"app_password": secrets.token_hex(16)})
    w.secrets_path.chmod(0o600)
    write_json(w.ingest_path, {
        "username": "invoices@example.invalid", "secrets_file": w.secrets_path,
        "ledger_db": w.ledger_db, "archive_dir": w.archive_dir, "entities": [],
    })
    w.ingest_raw = w.ingest_path.read_bytes()
    write_json(w.config_path, {
        "ingest_config": w.ingest_path, "backup_dir": w.target, "status_file": w.status_file,
    })
    return w


@pytest.fixture
def separate_disks(monkeypatch):
    """Simulate the backup target living on a different device than the ledger."""
    monkeypatch.setattr(backup, "_same_device", lambda target, ledger: False)


@pytest.fixture
def secrets_guard(monkeypatch, world):
    opens = []

    def guard(opener):
        def checked(path, *args, **kwargs):
            if not isinstance(path, int):
                name = os.fsdecode(path)
                if os.path.abspath(name) == str(world.secrets_path) or (
                    kwargs.get("dir_fd") is not None and name == world.secrets_path.name
                ):
                    pytest.fail("the secrets file must never be opened")
                opens.append(os.path.abspath(name))
            return opener(path, *args, **kwargs)

        return checked

    for module in (os, io, builtins):
        monkeypatch.setattr(module, "open", guard(module.open))
    return opens


def test_attempt_run_success_yields_config_and_records_status(world, separate_disks):
    live(world)
    with backup.attempt(world.config_path, "run") as config:
        assert config.ingest_config == world.ingest_path
        assert config.backup_dir == world.target
        assert config.status_file == world.status_file
        assert config.ledger_db == world.ledger_db
        assert config.archive_dir == world.archive_dir
        assert config.ingest_bytes == world.ingest_raw
    assert stat.S_IMODE(world.status_file.stat().st_mode) == 0o600
    record = status_record(world)["run"]
    assert record["category"] == "success"
    assert record["last_success"] == record["last_attempt"]
    assert record["last_attempt"].endswith("+00:00")
    assert sorted(entry.name for entry in world.target.iterdir()) == [MARKER]


def test_attempt_accepts_relative_config_path(world, separate_disks, monkeypatch):
    live(world)
    monkeypatch.chdir(world.inputs)
    with backup.attempt("backup.json", "run"):
        pass
    assert status_record(world)["run"]["category"] == "success"


def test_invalid_operation_rejected_before_any_work(world):
    with pytest.raises(ValueError), backup.attempt(world.config_path, "bogus"):
        pass
    assert not world.status_file.exists()


@pytest.mark.parametrize("state", ["present", "missing", "unconfigured"])
def test_secrets_never_opened_and_ingest_read_once(world, secrets_guard, separate_disks, state):
    live(world)
    if state == "missing":
        world.secrets_path.unlink()
    elif state == "unconfigured":
        data = json.loads(world.ingest_path.read_bytes())
        data.pop("secrets_file", None)
        write_json(world.ingest_path, data)
    secrets_guard.clear()
    with backup.attempt(world.config_path, "run"):
        pass
    ingest_key = os.path.abspath(world.ingest_path)
    assert sum(1 for path in secrets_guard if path == ingest_key) == 1
    assert status_record(world)["run"]["category"] == "success"


def test_attempt_surfaces_config_invalid_without_writes(world):
    update(world.config_path, backup_dir="relative-name")
    with pytest.raises(ingest.ConfigError, match="^config_invalid$"), backup.attempt(
        world.config_path, "run"
    ):
        pytest.fail("guard allowed the operation")
    assert not world.status_file.exists()


@pytest.mark.parametrize("which", ["backup", "ingest"])
@pytest.mark.parametrize("case", ["missing", "malformed", "non_object"])
def test_config_file_unreadable_rejected(world, which, case):
    path = world.config_path if which == "backup" else world.ingest_path
    if case == "missing":
        path.unlink()
    elif case == "malformed":
        path.write_text("{ nope", encoding="utf-8")
    else:
        write_json(path, ["not", "object"])
    expect_config_invalid(world)


_FIELD_CASES = [
    *[
        (which, key, bad)
        for which, keys in (
            ("backup", ("ingest_config", "backup_dir", "status_file")),
            ("ingest", ("ledger_db", "archive_dir", "secrets_file")),
        )
        for key in keys
        for bad in ("relative-name", 123, None)
    ],
    *[
        (which, key, "missing")
        for which, keys in (
            ("backup", ("ingest_config", "backup_dir", "status_file")),
            ("ingest", ("ledger_db", "archive_dir")),
        )
        for key in keys
    ],
]


@pytest.mark.parametrize("which,key,bad", _FIELD_CASES)
def test_config_field_rejected(world, which, key, bad):
    path = world.config_path if which == "backup" else world.ingest_path
    if bad == "missing":
        drop(path, key)
    else:
        update(path, **{key: bad})
    expect_config_invalid(world)


def test_backup_config_extra_key_rejected(world):
    update(world.config_path, extra="yes")
    expect_config_invalid(world)


@pytest.mark.parametrize("key", ["backup_dir", "status_file"])
def test_backup_config_noncanonical_field_rejected(world, key):
    update(world.config_path, **{key: world.tmp_path / "x" / ".." / "target"})
    expect_config_invalid(world)


def test_backup_config_nul_field_rejected(world):
    update(world.config_path, status_file=str(world.status_file) + "\x00tail")
    expect_config_invalid(world)


def test_backup_config_nonregular_rejected(world):
    world.config_path.unlink()
    world.config_path.mkdir()
    expect_config_invalid(world)


def test_ingest_config_oversized_number_rejected(world):
    text = json.dumps(json.loads(world.ingest_path.read_bytes()), indent=2)
    world.ingest_path.write_text(text[:-1] + ',\n  "huge": ' + "9" * 5000 + "\n}\n")
    expect_config_invalid(world)


@pytest.mark.parametrize("which", ["backup_dir", "status_file"])
def test_checkout_target_paths_rejected(world, which):
    repo = world.tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    update(world.config_path, **{which: repo / "payload"})
    expect_config_invalid(world)


def test_checkout_inputs_allowed(world):
    (world.inputs / ".git").mkdir()
    config = backup.load_config(world.config_path)
    assert config.backup_dir == world.target
    assert config.status_file == world.status_file


@pytest.mark.parametrize(
    "target",
    ["live", "live/nested", "live/ledger.db", "archive", "archive/nested", "inputs",
     "status/status.json", "secrets.json", "."],
)
def test_target_overlap_rejected(world, target):
    update(world.config_path, backup_dir=world.tmp_path / target)
    expect_config_invalid(world)


@pytest.mark.parametrize(
    "field,path",
    [("ledger_db", "target/live/ledger.db"), ("archive_dir", "target/archive"),
     ("secrets_file", "target/secrets.json")],
)
def test_inputs_inside_target_rejected(world, field, path):
    update(world.ingest_path, **{field: world.tmp_path / path})
    expect_config_invalid(world)


@pytest.mark.parametrize("which", ["config", "ingest"])
def test_input_config_inside_target_rejected(world, which):
    if which == "config":
        inside = world.target / "backup.json"
        inside.write_bytes(world.config_path.read_bytes())
        path = inside
    else:
        inside = world.target / "ingest.json"
        inside.write_bytes(world.ingest_path.read_bytes())
        update(world.config_path, ingest_config=inside)
        path = world.config_path
    expect_config_invalid(world, path)


@pytest.mark.parametrize(
    "status",
    ["target", "target/status.json", "archive", "archive/status.json", "live/ledger.db",
     "live/ledger.db-journal", "live/ledger.db-shm", "live/ledger.db-wal", "live/ledger.db.lock",
     "inputs/ingest.json", "inputs/backup.json", "secrets.json", "inputs", "."],
)
def test_status_overlap_rejected(world, status):
    update(world.config_path, status_file=world.tmp_path / status)
    expect_config_invalid(world)


@pytest.mark.parametrize(
    "path",
    ["live/ledger.db", "archive/nested/secrets.json", "inputs/ingest.json", "inputs/backup.json"],
)
def test_secrets_aliasing_rejected(world, path):
    update(world.ingest_path, secrets_file=world.tmp_path / path)
    expect_config_invalid(world)


@pytest.mark.parametrize(
    "which,key,target",
    [
        ("backup", "backup_dir", "target"),
        ("backup", "status_file", "inputs/backup.json"),
        ("backup", "ingest_config", "inputs/ingest.json"),
        ("ingest", "ledger_db", "live/ledger.db"),
        ("ingest", "archive_dir", "archive"),
        ("ingest", "secrets_file", "secrets.json"),
    ],
)
def test_symlinked_input_rejected(world, which, key, target):
    path = world.config_path if which == "backup" else world.ingest_path
    alias = world.tmp_path / "alias"
    alias.symlink_to(world.tmp_path / target)
    update(path, **{key: alias})
    expect_config_invalid(world)


def test_symlinked_status_parent_rejected(world):
    alias = world.tmp_path / "status-alias"
    alias.symlink_to(world.status_dir, target_is_directory=True)
    update(world.config_path, status_file=alias / "status.json")
    expect_config_invalid(world)


def test_symlinked_config_arg_rejected(world):
    alias = world.tmp_path / "backup-alias.json"
    alias.symlink_to(world.config_path)
    expect_config_invalid(world, alias)


def test_hardlinked_status_rejected(world):
    world.status_file.write_text("{}", encoding="utf-8")
    os.link(world.status_file, world.tmp_path / "status-alias.json")
    expect_config_invalid(world)
    assert world.status_file.read_text(encoding="utf-8") == "{}"


def test_hardlinked_ledger_rejected(world):
    world.ledger_db.write_bytes(b"synthetic-ledger-bytes")
    os.link(world.ledger_db, world.tmp_path / "ledger-alias.db")
    expect_config_invalid(world)


def test_missing_target_dir_fails_and_records(world):
    world.marker.unlink()
    world.target.rmdir()
    refused(world, "backup_target_missing")
    record = status_record(world)["run"]
    assert record["category"] == "backup_target_missing"
    assert record["last_success"] is None
    assert not world.target.exists()


@pytest.mark.parametrize("kind", ["absent", "directory", "symlink"])
def test_bad_marker_rejected(world, kind):
    world.marker.unlink()
    if kind == "directory":
        world.marker.mkdir()
    elif kind == "symlink":
        world.marker.symlink_to(world.config_path)
    refused(world, "backup_target_missing")
    assert status_record(world)["run"]["category"] == "backup_target_missing"
    names = sorted(entry.name for entry in world.target.iterdir())
    assert names == ([] if kind == "absent" else [MARKER])


@pytest.mark.parametrize("kind", ["absent", "directory"])
def test_run_requires_existing_regular_ledger(world, separate_disks, kind):
    if kind == "directory":
        ledger_dir = world.live / "ledgerdir"
        ledger_dir.mkdir()
        update(world.ingest_path, ledger_db=ledger_dir)
    refused(world, "backup_ledger_missing")
    assert status_record(world)["run"]["category"] == "backup_ledger_missing"
    if kind == "absent":
        assert not world.ledger_db.exists()


def test_run_refuses_same_device(world):
    live(world)
    refused(world, "backup_target_same_disk")
    assert status_record(world)["run"]["category"] == "backup_target_same_disk"
    assert sorted(entry.name for entry in world.target.iterdir()) == [MARKER]


def test_restore_needs_marker_but_no_live_ledger(world):
    with backup.attempt(world.config_path, "restore") as config:
        assert config.ledger_db == world.ledger_db
    assert status_record(world)["restore"]["category"] == "success"


def test_restore_still_requires_marker(world):
    world.marker.unlink()
    refused(world, "backup_target_missing", "restore")
    assert status_record(world)["restore"]["category"] == "backup_target_missing"


def test_missing_status_parent_fails(world):
    update(world.config_path, status_file=world.tmp_path / "no-such-dir" / "status.json")
    refused(world, "backup_status_failed")
    assert not (world.tmp_path / "no-such-dir").exists()


def test_status_parent_that_is_a_file_fails(world):
    blocker = world.tmp_path / "blocker"
    blocker.write_text("not a directory\n", encoding="utf-8")
    update(world.config_path, status_file=blocker / "status.json")
    refused(world, "backup_status_failed")
    assert blocker.is_file()


def test_status_path_that_is_a_directory_fails(world):
    update(world.config_path, status_file=world.status_dir)
    refused(world, "backup_status_failed")
    assert world.status_dir.is_dir()
    assert list(world.status_dir.iterdir()) == []


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores mode bits")
def test_unwritable_status_dir_fails(world, separate_disks):
    live(world)
    world.status_dir.chmod(0o500)
    try:
        # The attempt body succeeds; publication at exit must fail instead.
        with pytest.raises(backup.BackupError) as exc, backup.attempt(world.config_path, "run"):
            pass
        assert exc.value.category == "backup_status_failed"
    finally:
        world.status_dir.chmod(0o700)


@pytest.mark.parametrize(
    "payload",
    [
        "not json", "[]", "{}", '{"run": {}}', '{"run":' + "9" * 5000 + "}",
        '{"run": {"last_attempt": "2026-01-01T00:00:00+00:00", "last_success": null, "category": "success", "extra": 1}}',
        '{"run": {"last_attempt": "2026-01-01T00:00:00+00:00", "last_success": null, "category": "bogus"}}',
        '{"run": {"last_attempt": "2026-01-01T00:00:00+00:00", "last_success": null, "category": []}}',
        '{"run": {"last_attempt": "2026-01-01T00:00:00+00:00", "last_success": null, "category": {}}}',
        '{"run": {"last_attempt": "2026-01-01T00:00:00+00:00", "last_success": null, "category": "backup_already_running"}}',
        '{"run": {"last_attempt": "not-a-time", "last_success": null, "category": "success"}}',
        '{"run": {"last_attempt": "2026-01-01T00:00:00", "last_success": null, "category": "success"}}',
        '{"run": {"last_attempt": "2026-01-01T00:00:00+01:00", "last_success": null, "category": "success"}}',
        '{"run": {"last_attempt": "2026-01-01 00:00:00+00:00", "last_success": null, "category": "success"}}',
        '{"run": {"last_attempt": "2026-01-01T00:00:00+00:00", "last_success": 42, "category": "success"}}',
        '{"run": {"last_attempt": "2026-01-01T00:00:00+00:00", "last_success": null, "category": "success"}, "extra": {}}',
        '{"bogus": {"last_attempt": "2026-01-01T00:00:00+00:00", "last_success": null, "category": "success"}}',
    ],
)
def test_malformed_status_fails_without_replacing(world, payload):
    world.status_file.write_text(payload, encoding="utf-8")
    before = world.status_file.read_bytes()
    refused(world, "backup_status_failed")
    assert world.status_file.read_bytes() == before


@pytest.mark.parametrize("which", ["status_parent", "backup_target"])
def test_held_directory_lock_blocks_attempt(world, separate_disks, which):
    live(world)
    with backup.attempt(world.config_path, "run"):
        pass
    status_before = world.status_file.read_bytes()
    marker_before = world.marker.read_bytes()
    lock_dir = world.status_dir if which == "status_parent" else world.target
    context = multiprocessing.get_context("spawn")
    parent_conn, child_conn = context.Pipe(duplex=True)
    process = context.Process(target=hold_directory_lock, args=(str(lock_dir), child_conn))
    process.start()
    child_conn.close()
    try:
        assert parent_conn.poll(10)
        assert parent_conn.recv() == "locked"
        refused(world, "backup_already_running")
        assert world.status_file.read_bytes() == status_before
        assert sorted(entry.name for entry in world.target.iterdir()) == [MARKER]
        assert world.marker.read_bytes() == marker_before
    finally:
        parent_conn.send("release")
        process.join(timeout=30)
    assert process.exitcode == 0
    with backup.attempt(world.config_path, "run"):
        pass
    assert status_record(world)["run"]["category"] == "success"


def test_ingest_poll_lock_does_not_block_backup(world, separate_disks):
    live(world)
    with (
        closing(Ledger(world.ledger_db, world.archive_dir)) as ledger,
        ingest._poll_lock(ledger.connection),
        backup.attempt(world.config_path, "run"),
    ):
        pass
    assert status_record(world)["run"]["category"] == "success"


def test_status_publication_is_atomic(world, separate_disks):
    live(world)
    with backup.attempt(world.config_path, "run"):
        pass
    before = world.status_file.read_bytes()
    with world.status_file.open("rb") as prior:
        with backup.attempt(world.config_path, "restore"):
            pass
        assert prior.read() == before
    after = status_record(world)
    assert set(after) == {"run", "restore"}


def test_run_and_restore_histories_are_independent(world, separate_disks):
    live(world)
    with backup.attempt(world.config_path, "run"):
        pass
    with pytest.raises(backup.BackupError, match="^backup_failed$"), backup.attempt(
        world.config_path, "restore"
    ):
        raise RuntimeError("synthetic operation failure")
    status = status_record(world)
    assert status["run"]["category"] == "success"
    assert status["run"]["last_success"] == status["run"]["last_attempt"]
    assert status["restore"]["category"] == "backup_failed"
    assert status["restore"]["last_success"] is None
    with backup.attempt(world.config_path, "restore"):
        pass
    status = status_record(world)
    assert status["run"]["category"] == "success"
    assert status["restore"]["category"] == "success"
    assert status["restore"]["last_success"] == status["restore"]["last_attempt"]


def test_failed_attempt_preserves_previous_success(world, separate_disks):
    live(world)
    with backup.attempt(world.config_path, "run"):
        pass
    first = status_record(world)["run"]
    with pytest.raises(backup.BackupError, match="^backup_failed$"), backup.attempt(
        world.config_path, "run"
    ):
        raise OSError("synthetic operation failure")
    record = status_record(world)["run"]
    assert record["category"] == "backup_failed"
    assert record["last_success"] == first["last_success"]


def test_operation_error_exposes_only_safe_category(world, separate_disks):
    live(world)
    canary = "CANARY-SECRET-VALUE-7f3d9a"
    with pytest.raises(backup.BackupError) as exc, backup.attempt(world.config_path, "run"):
        raise OSError(canary)
    assert exc.value.category == "backup_failed"
    assert canary not in str(exc.value)
    assert canary not in repr(exc.value)
    raw = world.status_file.read_bytes()
    assert canary.encode() not in raw
    assert json.loads(raw)["run"]["category"] == "backup_failed"


def test_blocking_io_error_is_not_already_running(world, separate_disks):
    live(world)
    with pytest.raises(backup.BackupError, match="^backup_failed$"), backup.attempt(
        world.config_path, "run"
    ):
        raise BlockingIOError("synthetic busy signal")


@pytest.fixture
def populated(world, separate_disks):
    with closing(Ledger(world.ledger_db, world.archive_dir)) as ledger:
        add_invoice(ledger, "A", 300, date(2026, 12, 1))
        add_statement(ledger, [("A", 300, "debit")])
        ledger.record_unarchived_source("unavailable", category="source_unavailable")
        world.image = ledger.archive.write(b"screenshot")
        data = evidence.manifest_bytes("mail", evidence.Evidence("acme", 300, None, "A"), [b"screenshot"])
        paid = ledger.process(ExtractionResult(True, "payment_evidence"), data, source_identity="mail")
        assert paid.state == "non_ledger"
        world.manifest = paid.archive_reference
        world.extra = ledger.archive.write(b"unlinked")
    return world


def capture(world, name="stage"):
    with backup.attempt(world.config_path, "run") as config:
        return backup._capture(config, world.target / name)


def test_capture_cannot_replace_concurrently_created_object(populated, monkeypatch):
    w = populated
    link = os.link
    destination = w.target / "archive" / w.extra.reference

    def publish(src, dst, **kwargs):
        if dst == w.extra.content_hash:
            destination.write_bytes(b"concurrent")
        return link(src, dst, **kwargs)

    monkeypatch.setattr(os, "link", publish)
    result = capture(w)
    assert not result.complete and w.extra.content_hash not in result.objects
    assert destination.read_bytes() == b"concurrent"
    assert not list(destination.parent.glob(".invoice-backup-*"))


def test_capture_inventory_and_private_incremental_copy(populated):
    w = populated
    source = ArchiveWriter(w.archive_dir)
    pool = ArchiveWriter(w.target / "archive")
    files = {p.name: p for p in source.objects.glob("*/*")}
    assert len(files) == 5
    temporary = source.path_for(w.image.reference).with_name(f".{w.image.content_hash}.pending")
    temporary.write_bytes(b"unfinished")
    first = capture(w)
    assert first.complete
    assert first.objects == tuple(sorted(files))
    assert first.ledger_sha256 == sha256((w.target / "stage/ledger.db").read_bytes()).hexdigest()
    assert {name: first.row_counts[name] for name in (
        "Processing", "Invoices", "Statements", "Payments", "Exceptions", "PayRuns"
    )} == {"Processing": 4, "Invoices": 1, "Statements": 1, "Payments": 1, "Exceptions": 1, "PayRuns": 0}
    with closing(sqlite3.connect(w.ledger_db)) as db:
        assert set(first.row_counts) == {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )}
    for digest, path in files.items():
        assert pool.read(ArchiveWriter.reference_for(digest)) == path.read_bytes()
    assert not pool.path_for(w.image.reference).with_name(temporary.name).exists()
    before = {p: p.stat() for p in pool.objects.glob("*/*")}
    added = source.write(b"later")
    second = capture(w, "later")
    assert second.complete and set(second.objects) == {*files, added.content_hash}
    assert pool.read(added.reference) == b"later"
    for path, old in before.items():
        assert (path.stat().st_ino, path.stat().st_ctime_ns) == (old.st_ino, old.st_ctime_ns)
    for path in w.target.rglob("*"):
        if path != w.marker:
            assert stat.S_IMODE(path.stat().st_mode) == (0o700 if path.is_dir() else 0o600)


def test_capture_missing_live_ledger_after_guard_is_not_created(world, separate_disks):
    live(world)
    with pytest.raises(backup.BackupError), backup.attempt(world.config_path, "run") as config:
        world.ledger_db.rename(world.live / "moved")
        backup._capture(config, world.target / "stage")
    assert not world.ledger_db.exists()
    assert not (world.target / "archive").exists()


@pytest.mark.parametrize("fault", ["invalid_file", "check_constraint"])
def test_capture_invalid_database_fails_before_copying_objects(world, separate_disks, fault):
    live(world)
    if fault == "invalid_file":
        world.ledger_db.write_bytes(b"not sqlite")
    else:
        with closing(sqlite3.connect(world.ledger_db)) as db, db:
            db.execute("PRAGMA ignore_check_constraints=ON")
            db.execute("UPDATE Invoices SET document_type='invalid'")
    with pytest.raises(backup.BackupError):
        capture(world)
    assert not (world.target / "archive").exists()


def test_capture_committed_wal_only_without_live_schema_changes(world, separate_disks, monkeypatch):
    world.ledger_db = world.live / "ledger #1?mode=ro%.db"
    update(world.ingest_path, ledger_db=world.ledger_db)
    live(world)
    monkeypatch.setattr(Ledger, "__init__", lambda *_a, **_kw: pytest.fail("live Ledger opened"))
    with closing(sqlite3.connect(world.ledger_db)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("DROP INDEX idx_invoice_source")
        writer.execute("UPDATE Invoices SET invoice_number='committed'")
        writer.commit()
        writer.execute("UPDATE Invoices SET invoice_number='pending'")
        assert capture(world).complete
        assert writer.execute("SELECT invoice_number FROM Invoices").fetchone() == ("pending",)
        assert not writer.execute("SELECT 1 FROM sqlite_schema WHERE name='idx_invoice_source'").fetchone()
    with closing(sqlite3.connect(world.target / "stage/ledger.db")) as copied:
        assert copied.execute("SELECT invoice_number FROM Invoices").fetchone() == ("committed",)


def leave_hot_journal(path):
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=DELETE")
    db.execute("PRAGMA cache_size=2")
    db.execute("BEGIN IMMEDIATE")
    db.execute("UPDATE Invoices SET invoice_number='uncommitted'")
    db.execute("CREATE TABLE dirty(data BLOB)")
    db.execute("INSERT INTO dirty VALUES (zeroblob(1000000))")
    os._exit(0)  # Leave spilled pages behind without SQLite's normal rollback.


def test_capture_recovers_hot_rollback_journal(world, separate_disks):
    live(world)
    process = multiprocessing.get_context("spawn").Process(target=leave_hot_journal, args=(world.ledger_db,))
    process.start()
    process.join(30)
    assert process.exitcode == 0
    journal = world.live / "ledger.db-journal"
    assert journal.read_bytes()[:8] == bytes.fromhex("d9d505f920a163d7")
    assert capture(world).complete
    assert not journal.exists()
    with closing(sqlite3.connect(world.target / "stage/ledger.db")) as db:
        assert db.execute("SELECT invoice_number FROM Invoices").fetchone() == (CANARY,)
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='dirty'").fetchone()


@pytest.mark.parametrize("table", ["Processing", "Invoices", "Statements", "Payments", "Exceptions"])
def test_capture_requires_references_in_each_table(populated, table):
    w = populated
    missing = ArchiveWriter.reference_for("a" * 64)
    with closing(sqlite3.connect(w.ledger_db)) as db, db:
        db.execute(f"UPDATE {table} SET archive_reference=?", (missing,))
    result = capture(w)
    assert not result.complete and "a" * 64 not in result.objects
    assert w.extra.content_hash in result.objects


@pytest.mark.parametrize("fault", ["identity", "malformed", "wrong_shard", "traversal"])
def test_capture_rejects_invalid_evidence_and_references(populated, fault):
    w = populated
    with closing(sqlite3.connect(w.ledger_db)) as db, db:
        if fault == "identity":
            db.execute("UPDATE Processing SET source_identity='other' WHERE kind='payment_evidence'")
        elif fault == "malformed":
            bad = ArchiveWriter(w.archive_dir).write(b"{}")
            db.execute("UPDATE Processing SET archive_reference=?, content_hash=? WHERE kind='payment_evidence'",
                       (bad.reference, bad.content_hash))
        else:
            prefix = "objects/zz/" if fault == "wrong_shard" else "../"
            db.execute("UPDATE Invoices SET archive_reference=?", (prefix + w.extra.content_hash,))
    result = capture(w)
    assert not result.complete and w.extra.content_hash in result.objects


@pytest.mark.parametrize("entry", ["image", "extra", "manifest"])
@pytest.mark.parametrize("previous", [False, True])
def test_capture_salvages_verified_older_copy_but_reports_source_damage(populated, entry, previous):
    w = populated
    ref = w.manifest if entry == "manifest" else getattr(w, entry).reference
    path = w.archive_dir / ref
    original = path.read_bytes()
    if previous:
        assert capture(w, "older").complete
    if entry == "extra":
        path.write_bytes(b"x" * len(original))
    else:
        path.unlink()
    neighbor = ArchiveWriter(w.archive_dir).write(b"still accessible")
    result = capture(w)
    assert not result.complete and neighbor.content_hash in result.objects
    assert (path.name in result.objects) is previous
    assert (w.target / "stage/ledger.db").is_file()
    backed = w.target / "archive" / ref
    if previous:
        assert backed.read_bytes() == original
    else:
        assert not backed.exists()


@pytest.mark.parametrize("bad", [b"XXXXXXXXXX", b"short"])
def test_capture_never_replaces_corrupt_backup_objects(populated, bad):
    w = populated
    assert capture(w, "older").complete
    path = w.target / "archive" / w.image.reference
    path.write_bytes(bad)
    later = ArchiveWriter(w.archive_dir).write(b"later")
    result = capture(w)
    assert not result.complete and w.image.content_hash not in result.objects
    assert later.content_hash in result.objects and path.read_bytes() == bad


@pytest.mark.parametrize("side", ["source", "backup"])
@pytest.mark.parametrize("kind", ["object", "shard", "objects"])
def test_capture_refuses_archive_symlinks(populated, side, kind):
    w = populated
    root = w.archive_dir
    if side == "backup":
        assert capture(w, "older").complete
        root = w.target / "archive"
    path = root / w.image.reference
    linked = {"object": path, "shard": path.parent, "objects": root / "objects"}[kind]
    outside = w.tmp_path / "outside"
    linked.rename(outside)
    linked.symlink_to(outside)
    result = capture(w)
    assert not result.complete and w.image.content_hash not in result.objects
    assert linked.is_symlink() and path.read_bytes() == b"screenshot"
    if kind != "objects":
        assert w.extra.content_hash in result.objects


@pytest.fixture
def nightly(populated, monkeypatch):
    w = populated
    w.name = "20261231T235959Z"
    w.snapshots = w.target / "snapshots"
    monkeypatch.setattr(backup, "_snapshot_name", lambda: w.name, raising=False)
    return w


@pytest.mark.parametrize("missing", [".", "objects"])
def test_empty_archive_backup(world, separate_disks, missing):
    with closing(Ledger(world.ledger_db, world.archive_dir)):
        pass
    if missing == "objects":
        world.archive_dir.mkdir(exist_ok=True)
    assert not (world.archive_dir / missing).exists()
    name = backup.run(world.config_path)
    manifest = json.loads((world.target / "snapshots" / name / "manifest.json").read_bytes())
    assert manifest["complete"] is True
    assert manifest["objects"] == []


@pytest.mark.parametrize("missing", [".", "objects"])
def test_missing_archive_with_references(nightly, missing):
    (nightly.archive_dir / missing).rename(nightly.tmp_path / "moved")
    with pytest.raises(backup.BackupError, match="backup_failed"):
        backup.run(nightly.config_path)
    manifest = nightly.snapshots / nightly.name / "manifest.json"
    assert json.loads(manifest.read_bytes())["complete"] is False


@pytest.mark.parametrize("link", [".", "objects"])
def test_empty_archive_symlink(world, link):
    if link == "objects":
        world.archive_dir.mkdir()
    (world.archive_dir / link).symlink_to(world.tmp_path / "absent")
    inventory = backup._Inventory(world.target, world.archive_dir)
    inventory.scan()
    assert inventory.complete is False


@pytest.mark.parametrize("error", [PermissionError, OSError, FileNotFoundError])
def test_archive_listing_error(world, monkeypatch, error):
    (world.archive_dir / "objects").mkdir(parents=True)

    def fail_listing(fd):
        raise error

    monkeypatch.setattr(os, "listdir", fail_listing)
    inventory = backup._Inventory(world.target, world.archive_dir)
    inventory.scan()
    assert inventory.complete is False


def test_nightly_layout_and_collision(nightly):
    w = nightly
    assert backup.run(w.config_path) == w.name
    folder = w.snapshots / w.name
    assert {p.name for p in folder.iterdir()} == {"manifest.json", "ledger.db", "ingest.json"}
    assert (folder / "ingest.json").read_bytes() == w.ingest_raw
    assert folder.stat().st_mode & 0o777 == 0o700
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in folder.iterdir())
    raw = (folder / "manifest.json").read_bytes()
    with closing(sqlite3.connect(w.ledger_db)) as db:
        counts = {name: db.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
                  for name, in db.execute("SELECT name FROM sqlite_schema WHERE type='table' "
                                          "AND name NOT GLOB 'sqlite_*'")}
    assert json.loads(raw) == {
        "version": 1, "time": w.name, "complete": True, "row_counts": counts,
        "ledger_sha256": sha256((folder / "ledger.db").read_bytes()).hexdigest(),
        "ingest_sha256": sha256(w.ingest_raw).hexdigest(),
        "objects": sorted(p.name for p in w.archive_dir.glob("objects/*/*")),
    }
    assert all(value not in raw for value in (b"acme", b"example.invalid", bytes(w.tmp_path)))
    with pytest.raises(backup.BackupError, match="backup_failed"):
        backup.run(w.config_path)
    assert (folder / "manifest.json").read_bytes() == raw


@pytest.mark.parametrize("missing", [True, False])
def test_nightly_incomplete(nightly, missing, monkeypatch):
    w = nightly
    backup.run(w.config_path)
    success = status_record(w)["run"]["last_success"]
    w.name = "20270101T000000Z"
    source = w.archive_dir / w.image.reference
    if missing:
        source.unlink()
    else:
        source.write_bytes(b"broken")
    monkeypatch.setattr(backup, "_retain", lambda *_: pytest.fail("pruned on failure"))
    with pytest.raises(backup.BackupError, match="backup_failed"):
        backup.run(w.config_path)
    folder = w.snapshots / w.name
    data = json.loads((folder / "manifest.json").read_bytes())
    assert data["complete"] is False and w.image.content_hash in data["objects"]
    assert status_record(w)["run"]["last_success"] == success
    with closing(sqlite3.connect(folder / "ledger.db")) as db:
        assert db.execute("SELECT count(*) FROM Invoices").fetchone() == (1,)


@pytest.mark.parametrize("point", [
    "stage", "ledger", "ingest.json", "object", "linked", "manifest.json", "rename", "retain",
])
def test_nightly_interruption(nightly, point, monkeypatch):
    w = nightly
    w.snapshots.mkdir()
    unrelated = w.snapshots / ".invoice-backup-mine"
    unrelated.mkdir()
    owner, attr = {
        "stage": (backup, "_copy_ledger"), "ledger": (backup, "_copy_ledger"),
        "object": (os, "link"), "linked": (os, "link"),
        "rename": (os, "rename"), "retain": (backup, "_retain"),
    }.get(point, (backup, "_write_snapshot_file"))
    original = getattr(owner, attr)

    def interrupt(*args, **kwargs):
        if point in ("stage", "object", "retain"):
            raise KeyboardInterrupt
        result = original(*args, **kwargs)
        if point in ("ledger", "linked", "rename") or args[0].name == point:
            raise KeyboardInterrupt
        return result

    with monkeypatch.context() as patch:
        patch.setattr(owner, attr, interrupt)
        with pytest.raises(KeyboardInterrupt):
            backup.run(w.config_path)
    first = w.snapshots / w.name
    assert first.exists() == (point in ("rename", "retain"))
    if first.exists():
        assert json.loads((first / "manifest.json").read_bytes())["complete"]
    w.name = "20270101T010101Z"
    backup.run(w.config_path)
    assert unrelated.is_dir()
    assert list(w.snapshots.glob(".*")) == [unrelated]
    assert (w.snapshots / w.name / "ledger.db").is_file()


def test_nightly_retention(nightly, monkeypatch):
    w = nightly
    names = ["20261130T000000Z", "20261201T000000Z", w.name]
    names += [f"20270101T0000{i:02}Z" for i in range(32)]
    for w.name in names[:-1]:
        backup.run(w.config_path)
    w.name = names[-1]
    unlink = os.unlink

    def crash_during_pruning(name, **kwargs):
        unlink(name, **kwargs)
        if name in {"ledger.db", "manifest.json", "ingest.json"}:
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", crash_during_pruning)
        with pytest.raises(KeyboardInterrupt):
            backup.run(w.config_path)
    assert not (w.snapshots / names[4]).exists()
    assert len(list(w.snapshots.glob(".invoice-backup-*"))) == 1
    assert (w.snapshots / w.name / "manifest.json").exists()
    names.append("20270101T000032Z")
    w.name = names[-1]
    backup.run(w.config_path)
    assert {p.name for p in w.snapshots.iterdir()} == {names[0], names[2], *names[-30:]}
    assert ArchiveWriter(w.target / "archive").read(w.extra.reference) == b"unlinked"
    for name in ("20261232T000000Z", "notes", "20261202T000000Z"):
        (w.snapshots / name).mkdir()
    (w.snapshots / "20261203T000000Z").symlink_to(w.snapshots / names[0])
    (w.snapshots / names[6] / "unknown").touch()
    path = w.snapshots / names[7] / "manifest.json"
    write_json(path, dict(json.loads(path.read_bytes()), complete=False))
    before = set(w.snapshots.iterdir())
    w.name = "20270201T000000Z"
    backup.run(w.config_path)
    assert before <= set(w.snapshots.iterdir())


def test_nightly_bad_ledger_never_published(nightly):
    w = nightly
    original = w.ledger_db.read_bytes()
    w.ledger_db.write_bytes(b"damaged")
    with pytest.raises(backup.BackupError, match="backup_failed"):
        backup.run(w.config_path)
    assert not (w.snapshots / w.name).exists()
    w.ledger_db.write_bytes(original)
    backup.run(w.config_path)
    assert list(w.snapshots.iterdir()) == [w.snapshots / w.name]


def test_nightly_recover_only_owned_temps(nightly):
    w = nightly
    shard = w.target / "archive" / "objects" / "ff"
    shard.mkdir(parents=True)
    temp = shard / (".invoice-backup-" + "a" * 32)
    temp.touch()
    unrelated = temp.with_name(temp.name + ".keep")
    unrelated.touch()
    w.snapshots.mkdir()
    unknown = w.snapshots / temp.name
    unknown.mkdir()
    (unknown / "notes").touch()
    backup.run(w.config_path)
    assert not temp.exists() and unrelated.exists() and (unknown / "notes").exists()


def rows(path):
    with closing(sqlite3.connect(path)) as db:
        return {table: db.execute(f'SELECT * FROM "{table}"').fetchall()
                for table, in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}


def test_restore_fake_mail_round_trip(world, separate_disks, monkeypatch):
    from test_ingest import (
        FakeMailbox,
        _poll,
        make_config,
        paid_config,
        paid_mail,
        seed_paid,
    )

    from tests import synthetic

    w = world
    monkeypatch.setattr(ingest, "load_packs", lambda: [synthetic.pack()])
    config = replace(paid_config(make_config(w.tmp_path)), ledger_db=w.ledger_db)
    seed_paid(config, "A")
    assert _poll(config, FakeMailbox({1: paid_mail(images=(b"image",))})).non_ledger == 1
    expected = rows(w.ledger_db)
    original = ArchiveWriter(w.archive_dir)
    objects = {p.name: original.read(original.reference_for(p.name))
               for p in original.objects.glob("*/*")}
    assert b"image" in objects.values()
    secret = json.loads(w.secrets_path.read_bytes())["app_password"].encode()
    name = backup.run(w.config_path)
    w.secrets_path.unlink()
    w.live.rename(w.tmp_path / "offline")
    w.archive_dir.rename(w.tmp_path / "offline-archive")
    monkeypatch.setattr(backup, "_same_device", lambda *_: pytest.fail("device check"))
    out = w.tmp_path / "recovered"
    opened = []

    def open_copy(path, archive):
        assert path == out / "ledger.db" and archive == out / "archive"
        opened.append(path)
        return Ledger(path, archive)

    monkeypatch.setattr(backup, "Ledger", open_copy)
    assert backup.restore(w.config_path, out) == name
    assert opened == [out / "ledger.db"]
    assert rows(out / "ledger.db") == expected
    assert (out / "ingest.json").read_bytes() == w.ingest_raw
    recovered = ArchiveWriter(out / "archive")
    assert {p.name: recovered.read(recovered.reference_for(p.name))
            for p in recovered.objects.glob("*/*")} == objects
    for root in (out, w.target):
        for p in root.rglob("*"):
            if p.is_file():
                assert secret not in p.read_bytes()
            if root == out:
                assert stat.S_IMODE(p.stat().st_mode) == (0o700 if p.is_dir() else 0o600)


def test_restore_selection_and_salvage(nightly):
    w = nightly
    first = backup.run(w.config_path)
    later = ArchiveWriter(w.archive_dir).write(b"later")
    w.name = "20270101T000001Z"
    second = backup.run(w.config_path)
    w.name = "20270101T000002Z"
    (w.archive_dir / w.image.reference).unlink()
    (w.target / "archive" / w.image.reference).unlink()
    with pytest.raises(backup.BackupError):
        backup.run(w.config_path)
    (w.target / "archive" / w.image.reference).write_bytes(b"screenshot")
    for name in (first, second):
        out = w.tmp_path / name
        out.mkdir()
        assert backup.restore(w.config_path, out, first if name == first else None) == name
        assert (out / "archive" / later.reference).exists() == (name == second)
    success = status_record(w)["restore"]["last_success"]
    salvage = w.tmp_path / "salvage"
    with pytest.raises(backup.BackupError):
        backup.restore(w.config_path, salvage, w.name)
    assert rows(salvage / "ledger.db") == rows(w.ledger_db)
    assert (salvage / "archive" / later.reference).read_bytes() == b"later"
    assert not (salvage / "archive" / w.image.reference).exists()
    assert status_record(w)["restore"]["last_success"] == success


def test_restore_refusals(nightly):
    w = nightly
    out = w.tmp_path / "out"
    with pytest.raises(backup.BackupError):
        backup.restore(w.config_path, out)
    backup.run(w.config_path)
    for name in ("../" + w.name, "20270230T000000Z", "", "latest", "/" + w.name):
        with pytest.raises(backup.BackupError):
            backup.restore(w.config_path, out, name)
    assert not out.exists()
    link = w.tmp_path / "link"
    empty = w.tmp_path / "empty"
    empty.mkdir()
    link.symlink_to(empty)
    for destination in (link, link / "new"):
        with pytest.raises(backup.BackupError):
            backup.restore(w.config_path, destination)
        assert not list(empty.iterdir())
    for root in (w.target, w.live, w.archive_dir, w.tmp_path):
        for path in (root, root / "new"):
            if path == w.tmp_path / "new":
                continue
            with pytest.raises(backup.BackupError):
                backup.restore(w.config_path, path)
        assert not (root / "new").exists()
    (empty / "keep").write_bytes(b"keep")
    with pytest.raises(backup.BackupError):
        backup.restore(w.config_path, empty)
    assert list(empty.iterdir()) == [empty / "keep"]
    assert (empty / "keep").read_bytes() == b"keep"
    w.marker.unlink()
    with pytest.raises(backup.BackupError, match="backup_target_missing"):
        backup.restore(w.config_path, out)
    assert not out.exists()


def test_restore_skips_invalid_newest_manifest(nightly):
    w = nightly
    first = backup.run(w.config_path)
    w.name = "20270101T000001Z"
    path = w.snapshots / backup.run(w.config_path) / "manifest.json"
    path.write_bytes(b'{"version":1,' + path.read_bytes()[1:])
    with pytest.raises(backup.BackupError):
        backup.restore(w.config_path, w.tmp_path / "bad", w.name)
    assert backup.restore(w.config_path, w.tmp_path / "good") == first


@pytest.mark.parametrize("damage", [
    "ledger.db", "ingest.json", "object", "counts", "integrity", "image", "reference",
    "digest", "version", "duplicate", "symlink", "shard", "snapshot", "incomplete",
])
def test_restore_verifies_before_ledger(nightly, monkeypatch, damage):
    w = nightly
    folder = w.snapshots / backup.run(w.config_path)
    path = folder / "manifest.json"
    data = json.loads(path.read_bytes())
    image = w.target / "archive" / w.image.reference
    if damage in ("ledger.db", "ingest.json"):
        (folder / damage).write_bytes(b"bad")
    elif damage == "object":
        image.write_bytes(b"bad")
    elif damage == "counts":
        data["row_counts"]["Processing"] += 1
    elif damage == "integrity":
        (folder / "ledger.db").write_bytes(b"bad")
        data["ledger_sha256"] = sha256(b"bad").hexdigest()
    elif damage in ("image", "reference"):
        data["objects"].remove(w.image.content_hash if damage == "image" else w.manifest.split("/")[-1])
    elif damage == "digest":
        data["objects"] = ["../invalid"]
    elif damage == "version":
        data["version"] = True
    elif damage == "duplicate":
        data["objects"].append(data["objects"][-1])
    elif damage == "incomplete":
        data["complete"] = False
    write_json(path, data)
    if damage in ("symlink", "shard", "snapshot"):
        linked = {"symlink": folder / "ledger.db", "shard": image.parent, "snapshot": folder}[damage]
        linked.symlink_to(linked.rename(w.tmp_path / "external"))
    monkeypatch.setattr(backup, "Ledger", lambda *_: pytest.fail("premature open"))
    with pytest.raises(backup.BackupError):
        backup.restore(w.config_path, w.tmp_path / "out")


def test_backup_cli(nightly, capsys, monkeypatch):
    w = nightly
    scripts = tomllib.loads(Path("pyproject.toml").read_text())["project"]["scripts"]
    assert scripts["invoice-backup"] == "pipeline.backup:main"

    def invoke(code, *args):
        assert backup.main(["--config", str(w.config_path), *args]) == code
        output = capsys.readouterr()
        assert not output.err and len(output.out.splitlines()) == 1
        assert str(w.tmp_path) not in output.out and CANARY not in output.out
        return json.loads(output.out)

    assert invoke(0, "run")["status"] == "success"
    assert invoke(2, "run")["error_category"] == "backup_failed"
    invoke(0, "restore", "--to", str(w.tmp_path / "out"), "--snapshot", w.name)
    invoke(3, "run", "--skip-device-check")
    def deny_replace(*args, **kwargs):
        raise OSError(CANARY)

    monkeypatch.setattr(os, "replace", deny_replace)
    result = invoke(2, "restore", "--to", str(w.tmp_path / "second"))
    assert result["error_category"] == "backup_status_failed"
    w.config_path.write_bytes(b"invalid")
    invoke(3, "run")
