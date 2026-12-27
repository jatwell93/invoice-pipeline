"""Synthetic tests for ingest configuration and the durable poll contract."""

# The approved slice keeps configuration and poll tests in this file.

import fcntl
import gc
import hmac
import json
import logging
import math
import os
import re
import secrets
import shutil
import sqlite3
import sys
import tomllib
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import pytest
from openpyxl import load_workbook
from payrun_helpers import add_invoice

from pipeline import extract, ingest
from pipeline.archive import ArchiveEntry, ArchiveError, ArchiveWriter
from pipeline.documents import ExtractionResult
from pipeline.evidence import Evidence, manifest_bytes
from pipeline.ingest import (
    COUNT_KEYS,
    ConfigError,
    IngestConfig,
    PollReport,
    load_config,
    load_secrets,
    poll,
)
from pipeline.ledger import CrashSimulation, Ledger
from pipeline.mailbox import FetchedMessage, MailboxError
from pipeline.ocr import OCRBackend, OCRLine, OCRResult
from pipeline.views import generate_views
from tests import synthetic
from tests.scripted_imap import ScriptedServer, connect_mailbox

ENTITIES = [{"id": "store-a", "name": "Synthetic Store", "abn": "46138739580"}]
PASSWORD = secrets.token_hex(16)
USERNAME = "invoices@example.invalid"
SINCE_DATE = "2026-12-01"


def write_secrets(path: Path, mode: int = 0o600, value: object = {"app_password": PASSWORD}) -> Path:
    path.write_text(json.dumps(value), encoding="utf-8")
    path.chmod(mode)
    return path


def base_config(tmp_path: Path) -> dict:
    return {
        "username": USERNAME,
        "secrets_file": str(write_secrets(tmp_path / "secrets.json")),
        "since_date": SINCE_DATE,
        "ledger_db": str(tmp_path / "ledger.sqlite3"),
        "archive_dir": str(tmp_path / "archive"),
        "entities": list(ENTITIES),
    }


def test_load_config_applies_defaults_and_parses_since_date(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(base_config(tmp_path)), encoding="utf-8")

    config = load_config(config_path)

    assert config.host == "imap.gmail.com"
    assert config.port == 993
    assert config.folder is None
    assert config.timeout_seconds == 60.0
    assert config.since_date == date(2026, 12, 1)
    assert config.account == USERNAME
    assert re.fullmatch(r"[0-9a-f]{8}", config.account_tag)
    assert config.entities == tuple(ENTITIES)
    assert config.owner_allowlist == ()
    assert config.authserv_id is None
    assert hmac.compare_digest(config.password, PASSWORD)
    assert config.ledger_db == tmp_path / "ledger.sqlite3"
    assert config.archive_dir == tmp_path / "archive"

    observe = base_config(tmp_path)
    observe["entities"] = []
    observe_path = tmp_path / "observe.json"
    observe_path.write_text(json.dumps(observe), encoding="utf-8")
    assert load_config(observe_path).entities == ()


def test_evidence_settings(tmp_path):
    path = tmp_path / "config.json"
    data = base_config(tmp_path)
    data.update(owner_allowlist=["owner@example.invalid"], authserv_id="mx.invalid")
    path.write_text(json.dumps(data))
    config = load_config(path)
    assert config.owner_allowlist == ("owner@example.invalid",)
    assert config.authserv_id == "mx.invalid"
    assert "owner@example.invalid" not in repr(config)
    for bad in ({"owner_allowlist": USERNAME}, {"owner_allowlist": [None]},
                {"owner_allowlist": ["bad"]}, {"authserv_id": "mx; dmarc=pass"}):
        path.write_text(json.dumps(data | bad))
        with pytest.raises(ConfigError, match="config_invalid"):
            load_config(path)


BAD_ENTITIES = [
    pytest.param("missing_username", id="missing_username"),
    pytest.param("missing_since_date", id="missing_since_date"),
    pytest.param("bad_since_date", id="bad_since_date"),
    pytest.param("relative_ledger_db", id="relative_ledger_db"),
    pytest.param("relative_secrets_file", id="relative_secrets_file"),
    pytest.param("relative_archive_dir", id="relative_archive_dir"),
    pytest.param("port_as_string", id="port_as_string"),
    pytest.param("timeout_zero", id="timeout_zero"),
    pytest.param("entity_bad_abn", id="entity_bad_abn"),
    pytest.param("entity_missing_name", id="entity_missing_name"),
    pytest.param("non_ascii_folder", id="non_ascii_folder"),
    pytest.param("control_char_folder", id="control_char_folder"),
    pytest.param("del_char_folder", id="del_char_folder"),
    pytest.param("timeout_nan", id="timeout_nan"),
    pytest.param("timeout_infinity", id="timeout_infinity"),
    pytest.param("timeout_huge_positive", id="timeout_huge_positive"),
    pytest.param("timeout_huge_negative", id="timeout_huge_negative"),
]


@pytest.mark.parametrize("variant", BAD_ENTITIES)
def test_load_config_rejects_invalid_input(tmp_path, variant):
    config_path = tmp_path / "config.json"
    config = base_config(tmp_path)
    match variant:
        case "missing_username":
            del config["username"]
        case "missing_since_date":
            del config["since_date"]
        case "bad_since_date":
            config["since_date"] = "01/12/2026"
        case "relative_ledger_db":
            config["ledger_db"] = "ledger.sqlite3"
        case "relative_secrets_file":
            config["secrets_file"] = "secrets.json"
        case "relative_archive_dir":
            config["archive_dir"] = "archive"
        case "port_as_string":
            config["port"] = "993"
        case "timeout_zero":
            config["timeout_seconds"] = 0
        case "entity_bad_abn":
            config["entities"] = [{"id": "x", "name": "N", "abn": "12345678901"}]
        case "entity_missing_name":
            config["entities"] = [{"id": "x", "abn": "46138739580"}]
        case "non_ascii_folder":
            config["folder"] = "Boîte"
        case "control_char_folder":
            config["folder"] = "\x01[Gmail]/All Mail"
        case "del_char_folder":
            config["folder"] = "[Gmail]/All Mail\x7f"
        case "timeout_nan":
            config["timeout_seconds"] = math.nan
        case "timeout_infinity":
            config["timeout_seconds"] = math.inf
        case "timeout_huge_positive":
            config["timeout_seconds"] = 10**400
        case "timeout_huge_negative":
            config["timeout_seconds"] = -(10**400)
    config_path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ConfigError) as excinfo:
        load_config(config_path)
    assert excinfo.value.category == "config_invalid"
    assert str(excinfo.value) == "config_invalid"


def test_load_config_rejects_non_json_and_non_object_and_missing(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    for path in (bad, tmp_path / "missing.json"):
        with pytest.raises(ConfigError) as excinfo:
            load_config(path)
        assert excinfo.value.category == "config_invalid"
        assert str(excinfo.value) == "config_invalid"

    listed = tmp_path / "list.json"
    listed.write_text(json.dumps(["a"]), encoding="utf-8")
    with pytest.raises(ConfigError) as excinfo:
        load_config(listed)
    assert excinfo.value.category == "config_invalid"


def test_load_secrets_requires_an_owner_only_regular_file(tmp_path, monkeypatch):
    secrets = write_secrets(tmp_path / "secrets.json")
    assert hmac.compare_digest(load_secrets(secrets), PASSWORD)

    for mode in (0o640, 0o644, 0o700):
        secrets.chmod(mode)
        with pytest.raises(ConfigError) as excinfo:
            load_secrets(secrets)
        assert excinfo.value.category == "secrets_unsafe"
    secrets.chmod(0o600)

    with pytest.raises(ConfigError) as excinfo:
        load_secrets(tmp_path)
    assert excinfo.value.category == "secrets_unsafe"

    with pytest.raises(ConfigError) as excinfo:
        load_secrets(tmp_path / "missing.json")
    assert excinfo.value.category == "secrets_missing"

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"other": "x"}), encoding="utf-8")
    bad.chmod(0o600)
    with pytest.raises(ConfigError) as excinfo:
        load_secrets(bad)
    assert excinfo.value.category == "config_invalid"

    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"app_password": ""}), encoding="utf-8")
    empty.chmod(0o600)
    with pytest.raises(ConfigError) as excinfo:
        load_secrets(empty)
    assert excinfo.value.category == "config_invalid"

    # Synthetic checkout: a file inside it, and an outside symlink whose
    # resolved target lives inside it, are both unsafe even at mode 0600.
    checkout = tmp_path / "checkout"
    subdir = checkout / "sub" / "dir"
    subdir.mkdir(parents=True)
    (checkout / ".git").mkdir()
    inside = write_secrets(checkout / "secrets.json")
    with pytest.raises(ConfigError) as excinfo:
        load_secrets(inside)
    assert excinfo.value.category == "secrets_unsafe"

    outside_link = tmp_path / "linked.json"
    outside_link.symlink_to(inside)
    with pytest.raises(ConfigError) as excinfo:
        load_secrets(outside_link)
    assert excinfo.value.category == "secrets_unsafe"

    monkeypatch.chdir(subdir)
    with pytest.raises(ConfigError) as excinfo:
        load_secrets(inside)
    assert excinfo.value.category == "secrets_unsafe"
    assert hmac.compare_digest(load_secrets(secrets), PASSWORD)

    in_checkout_link = subdir / "link.json"
    in_checkout_link.symlink_to(secrets)
    with pytest.raises(ConfigError) as excinfo:
        load_secrets(in_checkout_link)
    assert excinfo.value.category == "secrets_unsafe"

    monkeypatch.chdir(tmp_path)
    broken = tmp_path / "broken.json"
    broken.write_text('{"app_password": ', encoding="utf-8")
    broken.chmod(0o600)
    unraisable = []
    original_hook = sys.unraisablehook
    sys.unraisablehook = unraisable.append
    try:
        try:
            load_secrets(broken)
        except ConfigError as error:
            assert error.category == "config_invalid"
        else:
            pytest.fail("malformed secrets accepted")
        gc.collect()
    finally:
        sys.unraisablehook = original_hook
    assert unraisable == []

    # A failed fdopen transfer must still release the raw descriptor once.
    veto = {"armed": False, "fds": []}

    def audit(event, args):
        if veto["armed"] and event == "open" and args and isinstance(args[0], int):
            veto["fds"].append(args[0])
            raise PermissionError("synthetic fdopen veto")

    sys.addaudithook(audit)
    veto["armed"] = True
    try:
        load_secrets(secrets)
    except ConfigError as error:
        assert error.category == "config_invalid"
    else:
        pytest.fail("fdopen veto did not fail the secrets load")
    finally:
        veto["armed"] = False
    assert veto["fds"]
    for descriptor in veto["fds"]:
        with pytest.raises(OSError):
            os.fstat(descriptor)
    gc.collect()
    assert unraisable == []


def test_config_repr_hides_the_password(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(base_config(tmp_path)), encoding="utf-8")
    config = load_config(config_path)
    assert PASSWORD not in repr(config)
    assert PASSWORD not in str(config)


INTERNAL_DATE = "03-Dec-2026 10:00:00 +1100"
INVOICE = synthetic.PDF_BYTES
SECOND_INVOICE = b"%PDF-1.4 synthetic second"
REMITTANCE = b"%PDF-1.4 synthetic remittance"
UNKNOWN = b"%PDF-1.4 synthetic unknown"


class FakeMailbox:
    """In-memory mailbox with controllable transport failures and UID range behavior."""

    def __init__(
        self,
        messages: dict[int, bytes] | None = None,
        uidvalidity: int = 7,
        folder: str = "[Gmail]/All Mail",
        fail_select: MailboxError | None = None,
        fail_fetch_call: int | None = None,
    ) -> None:
        self.messages = {} if messages is None else messages.copy()
        self.uidvalidity = uidvalidity
        self.folder = folder
        self.selected_folder: str | None = None
        self.fail_select = fail_select
        self.fail_fetch_call = fail_fetch_call
        self.omit_uids: set[int] = set()
        self.fetch_calls: list[list[int]] = []
        self.search_calls: list[str] = []
        self.exists_calls: list[int] = []
        self.select_calls = 0
        self.closed = False

    def select(self) -> int:
        self.select_calls += 1
        if self.fail_select is not None:
            raise self.fail_select
        self.selected_folder = self.folder
        return self.uidvalidity

    def search_since(self, since: date) -> list[int]:
        self.search_calls.append(f"SINCE {since.isoformat()}")
        return list(self.messages)

    def search_from(self, uid: int) -> list[int]:
        self.search_calls.append(f"UID {uid}:*")
        return [n for n in self.messages if n >= uid] or ([max(self.messages)] if self.messages else [])

    def uid_exists(self, uid: int) -> bool:
        self.exists_calls.append(uid)
        return uid in self.messages

    def fetch(self, uids: Sequence[int]) -> list[FetchedMessage]:
        self.fetch_calls.append(list(uids))
        if len(self.fetch_calls) == self.fail_fetch_call:
            raise MailboxError("connection_lost")
        return [
            FetchedMessage(uid, INTERNAL_DATE, self.messages[uid])
            for uid in uids if uid in self.messages and uid not in self.omit_uids
        ]

    def close(self) -> None:
        self.closed = True
        self.selected_folder = None


def make_config(tmp_path: Path, entities: tuple[dict[str, Any], ...] | None = None) -> IngestConfig:
    return IngestConfig(
        host="imap.example.invalid", port=993, username=USERNAME, password=PASSWORD,
        folder=None, timeout_seconds=60.0, since_date=date(2026, 12, 1),
        ledger_db=tmp_path / "ledger.db", archive_dir=tmp_path / "archive",
        entities=tuple(ENTITIES) if entities is None else entities,
    )


def fixed_clock() -> Callable[[], datetime]:
    instant = datetime(2026, 12, 4, 9, tzinfo=UTC)

    def now() -> datetime:
        nonlocal instant
        value = instant
        instant += timedelta(seconds=1)
        return value

    return now


def install_pdf_bodies(monkeypatch: pytest.MonkeyPatch, bodies: dict[bytes, str]) -> None:
    def inspect(path: str | Path) -> SimpleNamespace:
        return SimpleNamespace(markdown=bodies[Path(path).read_bytes()], pdf_type="text", confidence=0.98)

    monkeypatch.setitem(sys.modules, "pdf_inspector", SimpleNamespace(process_pdf=inspect))


def open_ledger(config: IngestConfig) -> Ledger:
    return Ledger(config.ledger_db, config.archive_dir)


@pytest.fixture
def configured_poll(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> IngestConfig:
    install_pdf_bodies(monkeypatch, {
        INVOICE: synthetic.invoice_text(),
        SECOND_INVOICE: synthetic.invoice_text().replace("INV-7", "INV-8"),
        REMITTANCE: "Remittance Advice",
        UNKNOWN: "Unclassified synthetic content",
    })
    monkeypatch.setattr(ingest, "load_packs", lambda: [synthetic.pack()])
    return make_config(tmp_path)


def paid_mail(subject="PAID Synthetic Office 1.00 A", *, images=(), pdf=False, auth="pass"):
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = "owner@example.invalid"
    message["Authentication-Results"] = f"mx.invalid; dmarc={auth}"
    message.set_content("private-body-canary")
    for index, image in enumerate(images):
        message.add_attachment(image, maintype="image", subtype="png",
                               disposition="attachment" if index else "inline")
    if pdf:
        message.add_attachment(INVOICE, maintype="application", subtype="pdf")
    return message.as_bytes()


def paid_config(config):
    return replace(config, owner_allowlist=("owner@example.invalid",), authserv_id="mx.invalid")


def seed_paid(config, *numbers):
    with closing(open_ledger(config)) as ledger:
        for number in numbers:
            add_invoice(ledger, number, 100, date(2026, 12, 1), supplier="synthetic-vendor")


def test_paid_observe_then_produce_balances_and_privacy(configured_poll, monkeypatch, caplog):
    config = paid_config(configured_poll)
    messages = {
        1: paid_mail(), 2: paid_mail("pAiD Synthetic Office 1 B", images=(b"one", b"two"), pdf=True),
        3: paid_mail("PAIDUP private-subject-canary", pdf=True), 4: paid_mail(auth="fail", pdf=True),
        5: b"Subject: PAID Synthetic Office 1 C\r\nFrom: owner@example.invalid\r\n"
           b"Authentication-Results: mx.invalid; dmarc=pass\r\nContent-Type: multipart/mixed; boundary=x\r\n\r\n",
    }
    monkeypatch.setattr(ingest, "_extraction_for", lambda *args: pytest.fail("unexpected extraction"))
    observed = _poll(replace(config, entities=()), FakeMailbox(messages))
    assert (observed.status, observed.eligible_attachments, observed.malformed_messages) == ("observed", 5, 0)
    for table in ("Processing", "Payments", "IngestMessages", "IngestAttachments", "Exceptions"):
        assert _rows(config, f"SELECT COUNT(*) FROM {table}") == [(0,)]
    assert not _objects(config)
    seed_paid(config, "A", "B", "C")
    with caplog.at_level(logging.INFO):
        report = _poll(config, FakeMailbox(messages))
    assert (report.non_ledger, report.exceptions, report.documents_archived, _partition(report)) == (2, 3, 5, (5, 5))
    assert _rows(config, "SELECT DISTINCT part_path, settled FROM IngestAttachments") == [("evidence", 1)]
    assert _rows(config, "SELECT category FROM Exceptions ORDER BY rowid") == [
        ("evidence_subject_documents_ignored",), ("evidence_auth_documents_ignored",), ("evidence_subject",),
    ]
    assert {b"one", b"two"} <= {path.read_bytes() for path in _objects(config)}
    diagnostics = caplog.text + str(_rows(config, "SELECT * FROM Exceptions"))
    for private in ("owner@example.invalid", "private-body-canary", "private-subject-canary"):
        assert private not in diagnostics


@pytest.mark.parametrize("paid_on", ["", " 2026-12-03"])
@pytest.mark.parametrize("resent_on", ["", " 2026-12-03"])
def test_same_epoch_resend_cannot_pay_unrelated_open_group(configured_poll, paid_on, resent_on):
    config = paid_config(configured_poll)
    with closing(open_ledger(config)) as ledger:
        add_invoice(ledger, "OLD", 200, date(2026, 12, 1), supplier="synthetic-vendor")
    original = paid_mail("PAID Synthetic Office 2" + paid_on)
    assert _poll(config, FakeMailbox({1: original})).non_ledger == 1
    seed_paid(config, "A", "B")
    resend = paid_mail("PAID Synthetic Office 2" + resent_on)
    report = _poll(config, FakeMailbox({2: resend}))
    assert (report.exceptions, report.non_ledger, _partition(report)) == (1, 0, (1, 1))
    assert _rows(config, "SELECT category FROM Exceptions") == [("evidence_duplicate",)]
    assert _rows(config, "SELECT payment_state FROM Payments") == [("owner-evidenced",)]
    assert _rows(config, "SELECT invoice_number FROM Invoices i JOIN PaymentAllocations a ON i.id=a.invoice_id") == [
        ("OLD",),
    ]


def test_reset_replay_does_not_consume_new_recurring_invoice(configured_poll):
    config = paid_config(configured_poll)
    seed_paid(config, "A")
    original = paid_mail("PAID Synthetic Office 1")
    assert _poll(config, FakeMailbox({1: original})).non_ledger == 1
    seed_paid(config, "B")
    replay = _poll(config, FakeMailbox({10: original}, uidvalidity=8))
    assert (replay.exceptions, replay.non_ledger) == (1, 0)
    assert _rows(config, "SELECT category FROM Exceptions") == [("evidence_duplicate",)]
    fresh = paid_mail("PAID Synthetic Office 1 2026-12-03")
    assert _poll(config, FakeMailbox({11: fresh}, uidvalidity=8)).non_ledger == 1
    assert _rows(config, "SELECT payment_state FROM Payments") == [("owner-evidenced",)] * 2


def test_paid_reset_and_ordinary_mail(configured_poll):
    config = paid_config(configured_poll)
    seed_paid(config, "A")
    messages = {11: paid_mail(images=(b"shared",)), 12: paid_mail("Fwd: PAID", pdf=True)}
    report = _poll(config, FakeMailbox(messages))
    assert (report.non_ledger, report.ledgered, _partition(report)) == (1, 1, (2, 2))
    assert _counts(_poll(config, FakeMailbox(messages))) == dict.fromkeys(COUNT_KEYS, 0)
    reset = _poll(config, FakeMailbox({11: messages[11]}, uidvalidity=8))
    assert (reset.exceptions, _partition(reset)) == (1, (1, 1))
    assert _rows(config, "SELECT category FROM Exceptions") == [("evidence_duplicate",)]
    assert _rows(config, "SELECT payment_state FROM Payments") == [("owner-evidenced",)]
    assert _rows(config, "SELECT COUNT(DISTINCT content_hash) FROM IngestAttachments WHERE part_path='evidence'") == [(2,)]
    assert sum(path.read_bytes() == b"shared" for path in _objects(config)) == 1


@pytest.mark.parametrize("window", ["after_record", "after_image", "after_archive", "after_ledger", "after_settle"])
def test_paid_occurrence_hash_and_restart(configured_poll, monkeypatch, window):
    config = paid_config(configured_poll)
    seed_paid(config, "A")
    mail = FakeMailbox({101: paid_mail(images=(b"opaque",))})
    identity = ingest.source_identity(config.account_tag, mail.folder, 7, 101, "evidence")
    data = manifest_bytes(identity, Evidence("synthetic-vendor", 100, None, "A"), (b"opaque",))
    digest = sha256(data).hexdigest()
    record = ingest.IngestStore.record_message
    recorded = []

    def capture(store, **kwargs):
        [(path, _, content_hash)] = kwargs["items"]
        recorded.append((path, content_hash))
        return record(store, **kwargs)

    monkeypatch.setattr(ingest.IngestStore, "record_message", capture)
    with monkeypatch.context() as patch:
        if window == "after_archive":
            process = Ledger.process

            def crash(ledger, *args, **kwargs):
                return process(ledger, *args, **kwargs, simulate_crash_after_archive=True)

            patch.setattr(Ledger, "process", crash)
        with pytest.raises(CrashSimulation):
            _poll(config, mail, _at(window))
    assert recorded == [("evidence", digest)]
    assert _rows(config, "SELECT content_hash FROM IngestAttachments") == [(digest,)]
    if window == "after_archive":
        assert _rows(config, "SELECT document_id FROM IngestAttachments") == [(None,)]
    retry = FakeMailbox(mail.messages if window in ("after_record", "after_image") else {})
    report = _poll(config, retry)
    assert report.pending_after_run == 0 and report.exceptions == 0
    assert report.non_ledger == int(window != "after_settle")
    assert bool(retry.fetch_calls) == (window in ("after_record", "after_image"))
    assert set(recorded) == {("evidence", digest)}
    assert _rows(config, "SELECT source_identity, content_hash FROM Processing WHERE kind='payment_evidence'") == [
        (identity, digest),
    ]
    assert ArchiveWriter(config.archive_dir).read(ArchiveWriter.reference_for(digest)) == data
    assert _counts(_poll(config, FakeMailbox(mail.messages))) == dict.fromkeys(COUNT_KEYS, 0)
    assert _rows(config, "SELECT payment_state FROM Payments") == [("owner-evidenced",)]


def test_paid_retry_cannot_replace_recorded_rejection(configured_poll):
    seed_paid(configured_poll, "A")
    messages = {1: paid_mail()}
    with pytest.raises(CrashSimulation):
        _poll(configured_poll, FakeMailbox(messages), _at("after_record"))
    recorded = _rows(configured_poll, "SELECT content_hash FROM IngestAttachments")
    report = _poll(paid_config(configured_poll), FakeMailbox(messages))
    assert (report.exceptions, _partition(report)) == (1, (1, 1))
    assert _rows(configured_poll, "SELECT content_hash FROM IngestAttachments") == recorded
    assert _rows(configured_poll, "SELECT category FROM Exceptions") == [("source_identity_changed",)]
    assert not _rows(configured_poll, "SELECT * FROM Payments")


def test_paid_image_failure_keeps_occurrence_retryable(configured_poll, monkeypatch):
    config = paid_config(configured_poll)
    seed_paid(config, "A")
    messages = {1: paid_mail(images=(b"image",))}
    with monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise ArchiveError("private-error-canary")

        patch.setattr(ArchiveWriter, "write", fail)
        report = _poll(config, FakeMailbox(messages))
    assert (report.retryable_failures, report.pending_after_run, _partition(report)) == (1, 1, (1, 1))
    assert not _rows(config, "SELECT * FROM Processing WHERE kind='payment_evidence'")
    assert _rows(config, "SELECT category, settled FROM IngestAttachments") == [("archive_write_failed", 0)]
    assert _poll(config, FakeMailbox(messages)).non_ledger == 1


def test_paid_vanished_before_manifest(configured_poll):
    config = paid_config(configured_poll)
    with pytest.raises(CrashSimulation):
        _poll(config, FakeMailbox({1: paid_mail(images=(b"image",))}), _at("after_image"))
    report = _poll(config, FakeMailbox())
    assert (report.exceptions, _partition(report)) == (1, (1, 1))
    assert _rows(config, "SELECT category FROM Exceptions") == [("source_unavailable",)]
    assert not _rows(config, "SELECT * FROM Payments")


def _mail(data: bytes = INVOICE) -> bytes:
    return synthetic.message(synthetic.part(data))


def _poll(config: IngestConfig, mailbox: FakeMailbox, crash: Callable[[str], None] | None = None) -> PollReport:
    with closing(open_ledger(config)) as ledger:
        return poll(config, ledger, mailbox, clock=fixed_clock(), crash=crash)


def _rows(config: IngestConfig, sql: str) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(config.ledger_db)) as reader:
        return reader.execute(sql).fetchall()


def _counts(report: PollReport) -> dict[str, int]:
    return {key: getattr(report, key) for key in COUNT_KEYS}


def _run_log_fields(caplog: pytest.LogCaptureFixture, run_id: int) -> list[tuple[int, dict[str, str]]]:
    events = []
    for record in caplog.records:
        if record.name == "pipeline.ingest":
            fields = dict(token.split("=", 1) for token in record.getMessage().split() if "=" in token)
            if fields.get("run_id") == str(run_id):
                events.append((record.levelno, fields))
    return events


def _logged_counts(**overrides: int) -> dict[str, str]:
    counts = dict.fromkeys((
        "messages_seen", "eligible_attachments", "malformed_messages", "documents_archived",
        "ledgered", "non_ledger", "exceptions", "retryable_failures", "recovered",
    ), 0)
    return {key: str(value) for key, value in (counts | overrides).items()}


def _objects(config: IngestConfig) -> list[Path]:
    return [path for path in config.archive_dir.rglob("*") if path.is_file()]


def _ocr_result(text: str) -> OCRResult:
    return OCRResult("fake", "1.2", tuple(OCRLine(line, 0.95) for line in text.splitlines()))


def test_poll_ocr_routes_and_balances(configured_poll, monkeypatch, caplog, capsys):
    config = configured_poll
    native, mixed, clean, misread, failed = (b"%PDF-1.4 synthetic " + tag for tag in (
        b"native", b"mixed", b"clean", b"misread", b"adapter failure",
    ))
    native_bodies = {
        native: ("text", synthetic.invoice_text().replace("INV-7", "INV-NATIVE")),
        mixed: ("mixed", synthetic.invoice_text().replace("INV-7", "INV-MIXED")),
    }
    rejected_number = "INV-OCR-REJECT-CANARY"
    raw_line = "OCR-RAW-LINE-CANARY"
    adapter_error = "OCR-ADAPTER-CANARY"
    ocr_bodies = {
        clean: synthetic.invoice_text(total="110.03").replace("INV-7", "INV-OCR")
        .replace("Ex GST: 100.00", "Ex GST: 100.01").replace("GST: 10.00", "GST: 10.02"),
        misread: synthetic.invoice_text(total="119.00").replace("INV-7", rejected_number) + raw_line + "\n",
    }

    def inspect(path):
        pdf_type, markdown = native_bodies.get(Path(path).read_bytes(), ("scanned", None))
        return SimpleNamespace(pdf_type=pdf_type, markdown=markdown, page_count=1, confidence=0.98)

    monkeypatch.setitem(sys.modules, "pdf_inspector", SimpleNamespace(
        process_pdf=inspect,
        process_pdf_with_ocr=lambda path, **kwargs: SimpleNamespace(pages=[]),
    ))
    rendered = []

    def render(path, index):
        assert index == 0
        data = path.read_bytes()
        rendered.append(data)
        return data

    def recognize(data):
        if data == failed:
            raise RuntimeError(adapter_error)
        return _ocr_result(ocr_bodies[data])

    backend = OCRBackend(render, recognize)
    messages = {uid: _mail(data) for uid, data in enumerate((native, mixed, clean, misread, failed), 101)}
    with closing(open_ledger(config)) as ledger:
        report = poll(config, ledger, FakeMailbox(messages), clock=fixed_clock(), ocr_backend=backend)

    assert (report.status, report.cursor_last_uid, _partition(report)) == ("completed", 105, (5, 5))
    assert (report.ledgered, report.exceptions, report.retryable_failures, report.documents_archived) == (3, 2, 0, 5)
    assert rendered == [clean, misread, failed]
    assert _rows(config, "SELECT invoice_number, text_source, ocr_engine, ocr_engine_version FROM Invoices ORDER BY rowid") == [
        ("INV-NATIVE", "native", None, None),
        ("INV-MIXED", "native", None, None),
        ("INV-OCR", "ocr", "fake", "1.2"),
    ]
    assert _rows(config, """
        SELECT subtotal_cents, gst_cents, total_cents, extraction_method, confidence, confidence_band, review_state
        FROM Invoices WHERE text_source = 'ocr'
    """) == [(10001, 1002, 11003, "pack", 79, "Medium", "unconfirmed")]
    assert _rows(config, "SELECT category FROM Exceptions ORDER BY rowid") == [
        ("validation_failed",), ("ocr_engine_failed",),
    ]
    assert [json.loads(row[0]) for row in _rows(config, "SELECT fields_json FROM Processing WHERE state = 'exception'")] == [
        {}, {},
    ]
    assert _partition(_poll(config, FakeMailbox(messages))) == (0, 0)

    identities = _rows(config, "SELECT document_id, state FROM Processing ORDER BY rowid")
    with closing(open_ledger(config)) as ledger:
        replay = poll(config, ledger, FakeMailbox(messages, uidvalidity=8), clock=fixed_clock(), ocr_backend=backend)
    assert (replay.status, replay.cursor_last_uid, _partition(replay)) == ("completed", 105, (5, 5))
    assert (replay.ledgered, replay.exceptions, replay.retryable_failures, replay.documents_archived) == (3, 2, 0, 0)
    assert _rows(config, "SELECT document_id, state FROM Processing ORDER BY rowid") == identities
    assert _rows(config, "SELECT COUNT(*) FROM Invoices") == [(3,)]
    assert _rows(config, "SELECT COUNT(*) FROM Exceptions") == [(2,)]

    output = capsys.readouterr()
    diagnostics = output.out + output.err + caplog.text + str(_ledger_text(config.ledger_db))
    diagnostics += json.dumps([report.to_dict(), replay.to_dict()])
    for canary in (rejected_number, raw_line, adapter_error):
        assert canary not in diagnostics


def test_poll_ocr_default_real_image(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    monkeypatch.setattr(ingest, "load_packs", lambda: [synthetic.pack()])
    data = synthetic.image_only_pdf()

    first = _poll(config, FakeMailbox({101: _mail(data)}))
    assert (first.status, first.cursor_last_uid, _partition(first)) == ("completed", 101, (1, 1))
    assert (first.exceptions, first.ledgered, first.documents_archived) == (1, 0, 1)

    replay = _poll(config, FakeMailbox({2: _mail(data)}, uidvalidity=3))
    assert (replay.status, replay.cursor_last_uid, _partition(replay)) == ("completed", 2, (1, 1))
    assert (replay.exceptions, replay.ledgered, replay.documents_archived) == (1, 0, 0)
    assert _rows(config, "SELECT category FROM Exceptions") == [("image_only_pdf",)]
    assert not _rows(config, "SELECT id FROM Invoices")


def test_poll_strip_invoice(tmp_path):
    config = make_config(tmp_path)
    mail = _mail(synthetic.strip_invoice_pdf())
    first = _poll(config, FakeMailbox({101: mail}))
    assert (first.status, _partition(first), first.ledgered, first.documents_archived) == ("completed", (1, 1), 1, 1)
    replay = _poll(config, FakeMailbox({2: mail}, uidvalidity=3))
    assert (replay.status, _partition(replay), replay.ledgered, replay.documents_archived) == ("completed", (1, 1), 1, 0)
    assert _rows(config, "SELECT total_cents, text_source, ocr_engine, ocr_engine_version, review_state FROM Invoices") == [
        (11000, "native", None, None, "unreviewed"),
    ]


def test_watched_folder_ocr(tmp_path):
    path = tmp_path / "synthetic.pdf"
    path.write_bytes(synthetic.image_only_pdf())
    backend = OCRBackend(lambda path, page: path.read_bytes(), lambda _: _ocr_result(synthetic.invoice_text()))
    options = {"packs": [synthetic.pack()], "entities": ENTITIES}

    [result] = extract.process_folder(tmp_path, **options, ocr_backend=backend).values()
    assert result.accepted and result.provenance["text_source"] == "ocr"
    [default] = extract.process_folder(tmp_path, **options).values()
    assert not default.accepted and default.exception.code == "image_only_pdf"


def test_first_poll_ledgers_an_invoice_and_records_its_identity(
    configured_poll: IngestConfig, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str],
) -> None:
    config = configured_poll
    display = "Synthetic Untrusted Display"
    raw = synthetic.message(
        synthetic.part(INVOICE, filename=f"../{synthetic.CANARY_FILENAME}"),
        subject=synthetic.CANARY_SUBJECT, sender=f"{display} <{synthetic.CANARY_SENDER}>",
        body=synthetic.CANARY_BODY,
    )
    mailbox = FakeMailbox({101: raw})

    report = _poll(config, mailbox)

    assert (report.status, report.cursor_uidvalidity, report.cursor_last_uid) == ("completed", 7, 101)
    assert _counts(report) == dict.fromkeys(COUNT_KEYS, 0) | {
        "messages_seen": 1, "eligible_attachments": 1, "documents_archived": 1, "ledgered": 1,
    }
    [(document_id,)] = _rows(config, "SELECT document_id FROM Invoices")
    assert _rows(config, "SELECT part_path, state, settled, content_hash, document_id FROM IngestAttachments") == [
        ("2", "ledgered", 1, sha256(INVOICE).hexdigest(), document_id),
    ]
    assert _rows(config, "SELECT from_address, header_message_id, internal_date FROM IngestMessages") == [
        (synthetic.CANARY_SENDER, "<synthetic-1@example.invalid>", INTERNAL_DATE),
    ]
    [(identity, original_name, provenance)] = _rows(config, "SELECT source_identity, original_name, provenance_json FROM Processing")
    assert identity == f"imap:{config.account_tag}:[Gmail]/All Mail:7:101:2"
    assert original_name is None and json.loads(provenance)["path"] == "source.pdf"
    assert len(_objects(config)) == 1
    [(status, counts)] = _rows(config, "SELECT status, counts_json FROM IngestRuns")
    assert (status, json.loads(counts)) == ("completed", _counts(report))
    assert mailbox.search_calls == ["SINCE 2026-12-01"]
    out, err = capsys.readouterr()
    safe_surface = out + err + caplog.text + json.dumps(report.to_dict()) + identity + provenance
    for token in (synthetic.CANARY_SUBJECT, synthetic.CANARY_FILENAME, synthetic.CANARY_BODY,
                  synthetic.CANARY_SENDER, INVOICE.decode(), display, PASSWORD, USERNAME):
        assert token not in safe_surface


def test_second_poll_without_new_mail_is_a_noop(configured_poll: IngestConfig) -> None:
    config = configured_poll
    _poll(config, FakeMailbox({101: _mail()}))
    mailbox = FakeMailbox({101: _mail()})

    report = _poll(config, mailbox)

    assert _counts(report) == dict.fromkeys(COUNT_KEYS, 0)
    assert (report.status, report.cursor_uidvalidity, report.cursor_last_uid) == ("completed", 7, 101)
    assert mailbox.search_calls == ["UID 102:*"]
    assert mailbox.fetch_calls == []
    assert _rows(config, "SELECT COUNT(*) FROM Invoices") == [(1,)]
    assert _rows(config, "SELECT status, cursor_before, cursor_after FROM IngestRuns ORDER BY id") == [
        ("completed", None, 101), ("completed", 101, 101),
    ]


def test_new_message_after_the_cursor_is_fetched(configured_poll: IngestConfig) -> None:
    config = configured_poll
    _poll(config, FakeMailbox({101: _mail()}))
    mailbox = FakeMailbox({103: _mail(UNKNOWN), 101: _mail(), 102: _mail(REMITTANCE)})

    report = _poll(config, mailbox)

    assert mailbox.fetch_calls == [[102], [103]]
    assert (report.messages_seen, report.non_ledger, report.exceptions, report.cursor_last_uid) == (2, 1, 1, 103)
    assert _rows(config, "SELECT category FROM Exceptions") == [("unknown_document",)]


@pytest.mark.parametrize("same_message", [False, True], ids=["resend", "two-parts"])
def test_same_bytes_ledger_once(configured_poll: IngestConfig, same_message: bool) -> None:
    config = configured_poll
    messages = {101: synthetic.message(synthetic.part(INVOICE), synthetic.part(INVOICE))} if same_message else {
        101: _mail(), 102: _mail(),
    }

    report = _poll(config, FakeMailbox(messages))

    assert (report.messages_seen, report.eligible_attachments, report.ledgered, report.documents_archived) == (
        len(messages), 2, 2, 1,
    )
    [(document_id,)] = _rows(config, "SELECT document_id FROM Invoices")
    assert len(_objects(config)) == 1
    assert _rows(config, "SELECT part_path, document_id, state, settled FROM IngestAttachments ORDER BY id") == [
        ("2", document_id, "ledgered", 1), ("3" if same_message else "2", document_id, "ledgered", 1),
    ]
    assert _rows(config, "SELECT uid FROM IngestMessages ORDER BY uid") == [(uid,) for uid in messages]


def test_non_ledger_and_exception_documents_are_counted_not_dropped(configured_poll: IngestConfig) -> None:
    config = configured_poll
    messages = {
        101: synthetic.message(synthetic.part(INVOICE), synthetic.part(b"not a zip", "broken.ods")),
        102: _mail(),
    }

    report = _poll(config, FakeMailbox(messages))

    assert _counts(report) == dict.fromkeys(COUNT_KEYS, 0) | {
        "messages_seen": 2, "eligible_attachments": 3, "documents_archived": 2, "ledgered": 2, "exceptions": 1,
    }
    assert _rows(config, "SELECT category FROM Exceptions") == [("source_unreadable",)]
    assert _rows(config, "SELECT COUNT(*) FROM Invoices") == [(1,)]
    assert _counts(_poll(config, FakeMailbox(messages))) == dict.fromkeys(COUNT_KEYS, 0)


def test_empty_entities_observe_run_is_read_only_then_setup_ledgers_normally(
    configured_poll: IngestConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    observe = make_config(tmp_path, entities=())
    messages = {101: _mail()}
    # Missing MIME boundary is a scan-only count; producing settlement is checkbox 7.
    malformed = b'Content-Type: multipart/mixed; boundary="absent"\r\n\r\nsynthetic malformed'
    with monkeypatch.context() as patch:
        def unexpected(*args: Any, **kwargs: Any) -> None:
            pytest.fail("observe called production extraction")

        patch.setattr(extract, "process", unexpected)
        report = _poll(observe, FakeMailbox(messages | {102: malformed}))

    assert report.status == "observed" and report.cursor_last_uid is None
    assert _counts(report) == dict.fromkeys(COUNT_KEYS, 0) | {
        "messages_seen": 2, "eligible_attachments": 1, "malformed_messages": 1,
    }
    assert _rows(observe, "SELECT status, mode FROM IngestRuns") == [("observed", "observe")]
    for table in ("Invoices", "Processing", "ProcessingEvents", "IngestMessages", "IngestAttachments", "IngestMailboxes"):
        assert _rows(observe, f"SELECT COUNT(*) FROM {table}") == [(0,)]
    assert _objects(observe) == []

    production_mailbox = FakeMailbox(messages)
    assert _poll(configured_poll, production_mailbox).ledgered == 1
    assert production_mailbox.fetch_calls == [[101]]
    assert _rows(observe, "SELECT COUNT(*) FROM Invoices") == [(1,)]


def test_forward_as_attachment_is_ingested(configured_poll: IngestConfig) -> None:
    report = _poll(configured_poll, FakeMailbox({101: synthetic.forward_as_attachment(_mail())}))

    assert report.ledgered == 1
    assert _rows(configured_poll, "SELECT part_path, state FROM IngestAttachments") == [("2.1.2", "ledgered")]


def test_crash_hook_fires_at_each_window_with_correct_committed_state(configured_poll: IngestConfig) -> None:
    config = configured_poll
    checkpoints: list[tuple[str, int, int, int | None, int, int | None, int]] = []

    def inspect(window: str) -> None:
        [(counts_json, cursor)] = _rows(config, "SELECT counts_json, cursor_after FROM IngestRuns")
        counts = json.loads(counts_json)
        [(invoice_count,)] = _rows(config, "SELECT COUNT(*) FROM Invoices")
        [(message_state,)] = _rows(config, "SELECT state FROM IngestMessages")
        attachments = _rows(config, "SELECT settled FROM IngestAttachments")
        checkpoints.append((
            window, counts["messages_seen"], counts["eligible_attachments"], cursor, invoice_count,
            attachments[0][0] if attachments else None, counts["ledgered"],
        ))
        assert message_state == ("pending" if window == "after_fetch" else "fetched")
        assert _rows(config, "SELECT last_uid FROM IngestMailboxes") == ([] if cursor is None else [(cursor,)])

    _poll(config, FakeMailbox({101: _mail()}), inspect)

    assert checkpoints == [
        ("after_fetch", 0, 0, None, 0, None, 0), ("after_record", 1, 0, 101, 0, 0, 0),
        ("after_ledger", 1, 0, 101, 1, 0, 0), ("after_settle", 1, 1, 101, 1, 1, 1),
    ]


@pytest.mark.parametrize("category", ["connection_lost", "auth_failed"])
def test_mailbox_failure_marks_the_run_failed_and_keeps_partial_work(
    configured_poll: IngestConfig, category: str,
) -> None:
    config = configured_poll
    dropped = category == "connection_lost"
    mailbox = FakeMailbox(
        {101: _mail(), 102: _mail(SECOND_INVOICE)}, fail_fetch_call=2 if dropped else None,
        fail_select=None if dropped else MailboxError(category),
    )

    report = _poll(config, mailbox)

    assert (report.status, report.error_category, report.messages_seen, report.ledgered) == (
        "failed", category, int(dropped), int(dropped),
    )
    [(status, error, counts, cursor)] = _rows(config, "SELECT status, error_category, counts_json, cursor_after FROM IngestRuns")
    assert (status, error, json.loads(counts), cursor) == ("failed", category, _counts(report), 101 if dropped else None)
    assert _rows(config, "SELECT last_uid FROM IngestMailboxes") == ([(101,)] if dropped else [])
    assert _rows(config, "SELECT uid, state FROM IngestMessages ORDER BY uid") == (
        [(101, "fetched"), (102, "pending")] if dropped else []
    )
    assert _rows(config, "SELECT COUNT(*) FROM Invoices") == [(int(dropped),)]


def test_unrecorded_fetch_omission_cannot_skip_lower_uid(configured_poll: IngestConfig) -> None:
    config = configured_poll
    messages = {102: _mail(SECOND_INVOICE), 101: _mail()}
    mailbox = FakeMailbox(messages)
    mailbox.omit_uids.add(101)

    failed = _poll(config, mailbox)

    assert (failed.status, failed.error_category, failed.cursor_last_uid) == ("failed", "fetch_incomplete", None)
    assert mailbox.fetch_calls == [[101]] and mailbox.exists_calls == [101]
    assert _rows(config, "SELECT last_uid FROM IngestMailboxes") == []
    resumed_mailbox = FakeMailbox(messages)
    resumed = _poll(config, resumed_mailbox)
    assert resumed_mailbox.fetch_calls == [[101], [102]]
    assert (resumed.status, resumed.messages_seen, resumed.ledgered, resumed.cursor_last_uid) == ("completed", 2, 2, 102)
    assert _rows(config, "SELECT COUNT(*) FROM Invoices") == [(2,)]
    assert _rows(config, "SELECT COUNT(*) FROM IngestAttachments") == [(2,)]
    assert _counts(_poll(config, FakeMailbox(messages))) == dict.fromkeys(COUNT_KEYS, 0)


def test_discovery_markers_commit_as_one_batch_before_the_first_fetch(configured_poll: IngestConfig) -> None:
    config = configured_poll
    messages = {102: _mail(SECOND_INVOICE), 101: _mail()}
    mailbox = FakeMailbox(messages)

    def interrupt(window: str) -> None:
        assert window == "after_fetch"
        assert _rows(config, "SELECT uid, uidvalidity, state, fetched_at, first_run_id FROM IngestMessages ORDER BY uid") == [
            (101, 7, "pending", None, 1), (102, 7, "pending", None, 1),
        ]
        [(status, cursor, counts)] = _rows(config, "SELECT status, cursor_after, counts_json FROM IngestRuns")
        assert (status, cursor, json.loads(counts)) == ("running", None, dict.fromkeys(COUNT_KEYS, 0))
        assert _rows(config, "SELECT last_uid FROM IngestMailboxes") == []
        assert _rows(config, "SELECT COUNT(*) FROM IngestAttachments") == [(0,)]
        assert _rows(config, "SELECT COUNT(*) FROM Exceptions") == [(0,)]
        raise CrashSimulation(window)

    with pytest.raises(CrashSimulation, match="after_fetch"):
        _poll(config, mailbox, interrupt)
    assert mailbox.fetch_calls == [[101]]
    resumed_mailbox = FakeMailbox(messages)
    resumed = _poll(config, resumed_mailbox)
    assert resumed_mailbox.fetch_calls == [[101], [102]]
    assert (resumed.status, resumed.messages_seen) == ("completed", 2)
    assert _rows(config, "SELECT uid, state, first_run_id FROM IngestMessages ORDER BY uid") == [
        (101, "fetched", 1), (102, "fetched", 1),
    ]
    assert _poll(config, FakeMailbox(messages)).messages_seen == 0
    assert [json.loads(row[0])["messages_seen"] for row in _rows(config, "SELECT counts_json FROM IngestRuns ORDER BY id")] == [0, 2, 0]


def test_uidvalidity_resets_cursor_without_rearchiving(configured_poll: IngestConfig) -> None:
    config = configured_poll
    _poll(config, FakeMailbox({101: _mail()}))
    mailbox = FakeMailbox({2: _mail()}, uidvalidity=3)

    report = _poll(config, mailbox)

    assert mailbox.search_calls == ["SINCE 2026-12-01"] and mailbox.fetch_calls == [[2]]
    assert (report.status, report.cursor_uidvalidity, report.cursor_last_uid, report.ledgered, report.documents_archived) == (
        "completed", 3, 2, 1, 0,
    )
    assert _rows(config, "SELECT uidvalidity, cursor_before, cursor_after FROM IngestRuns ORDER BY id") == [
        (7, None, 101), (3, None, 2),
    ]
    assert _rows(config, "SELECT uidvalidity, last_uid FROM IngestMailboxes") == [(3, 2)]


def _at(target: str) -> Callable[[str], None]:
    def interrupt(window: str) -> None:
        if window == target:
            raise CrashSimulation(window)

    return interrupt


def _partition(report: PollReport) -> tuple[int, int]:
    return (
        report.eligible_attachments + report.malformed_messages + report.messages_unavailable,
        report.ledgered + report.non_ledger + report.exceptions + report.retryable_failures,
    )


def _failed_archive(config: IngestConfig) -> IngestConfig:
    blocked = config.archive_dir.with_name("blocked-archive")
    blocked.write_bytes(b"synthetic file in place of archive directory")
    return replace(config, archive_dir=blocked)


@pytest.mark.parametrize("kind", ["source_unavailable", "message_unavailable", "message_malformed"])
def test_metadata_exception_rolls_back_with_occurrence_checkpoint(configured_poll: IngestConfig, kind: str) -> None:
    config = configured_poll
    if kind == "source_unavailable":
        initial = _poll(_failed_archive(config), FakeMailbox({101: _mail()}))
        assert initial.retryable_failures == 1
    else:
        with pytest.raises(CrashSimulation):
            _poll(
                config, FakeMailbox({101: _mail() if kind == "message_unavailable" else _MALFORMED}),
                _at("after_fetch" if kind == "message_unavailable" else "after_record"),
            )
    before_occurrences = _rows(config, "SELECT * FROM IngestAttachments")
    before_messages = _rows(config, "SELECT * FROM IngestMessages")
    before_processing = _rows(config, "SELECT * FROM Processing")
    before_events = _rows(config, "SELECT * FROM ProcessingEvents")
    with closing(open_ledger(config)) as ledger, ledger.connection:
        ledger.connection.execute(
            """CREATE TRIGGER reject_exception_checkpoint BEFORE UPDATE OF counts_json ON IngestRuns
               WHEN NEW.counts_json != OLD.counts_json AND EXISTS (SELECT 1 FROM Exceptions)
               BEGIN SELECT RAISE(ABORT, 'synthetic checkpoint fault'); END"""
        )

    with pytest.raises(sqlite3.IntegrityError, match="synthetic checkpoint fault"):
        _poll(config, FakeMailbox())

    assert _rows(config, "SELECT * FROM Exceptions") == []
    assert _rows(config, "SELECT * FROM Processing") == before_processing
    assert _rows(config, "SELECT * FROM ProcessingEvents") == before_events
    assert _rows(config, "SELECT * FROM IngestMessages") == before_messages
    assert _rows(config, "SELECT * FROM IngestAttachments") == before_occurrences
    [(status, error, counts)] = _rows(
        config, "SELECT status, error_category, counts_json FROM IngestRuns ORDER BY id DESC LIMIT 1",
    )
    assert (status, error, json.loads(counts)["exceptions"]) == ("failed", "storage_error", 0)
    with closing(open_ledger(config)) as ledger, ledger.connection:
        ledger.connection.execute("DROP TRIGGER reject_exception_checkpoint")

    resumed = _poll(config, FakeMailbox())
    assert (resumed.status, resumed.exceptions, _partition(resumed)) == ("completed", 1, (1, 1))
    assert _rows(config, "SELECT category FROM Exceptions") == [(kind,)]


def test_failed_archive_write_then_expunge_retires_the_retryable_row_and_resend_ledgers_once(
    configured_poll: IngestConfig,
) -> None:
    config = configured_poll
    failed = _poll(_failed_archive(config), FakeMailbox({101: _mail()}))
    assert (failed.status, failed.pending_after_run, failed.retryable_failures) == ("pending_work", 1, 1)
    [(original, identity)] = _rows(config, "SELECT document_id, source_identity FROM Processing")

    lost = _poll(config, FakeMailbox())

    assert (lost.status, lost.pending_after_run, lost.exceptions, _partition(lost)) == ("completed", 0, 1, (1, 1))
    assert _objects(config) == []
    assert _rows(config, "SELECT state, category, settled FROM IngestAttachments") == [
        ("exception", "source_unavailable", 1),
    ]
    assert _rows(
        config, "SELECT document_id, source_identity, state, error_category, archive_reference "
        "FROM Processing WHERE source_identity LIKE '%:retired'",
    ) == [
        (original, identity + ":retired", "exception", "source_unavailable", None),
    ]
    assert _rows(config, "SELECT category, archive_reference FROM Exceptions") == [("source_unavailable", None)]

    resent = _poll(config, FakeMailbox({102: _mail()}))
    assert (resent.ledgered, resent.documents_archived, resent.exceptions) == (1, 1, 0)
    [(new_id,)] = _rows(config, "SELECT document_id FROM Invoices")
    assert new_id != original
    assert _rows(config, "SELECT document_id FROM ProcessingEvents WHERE state = 'ledgered'") == [(new_id,)]
    assert _rows(config, "SELECT category FROM Exceptions") == [("source_unavailable",)]


@pytest.mark.parametrize("window,retry_archives", [
    ("after_fetch", 2), ("after_record", 2), ("after_ledger", 1), ("after_settle", 1),
])
def test_crash_at_each_window_converges_on_the_next_poll(
    configured_poll: IngestConfig, window: str, retry_archives: int,
) -> None:
    config = configured_poll
    messages = {101: synthetic.message(synthetic.part(INVOICE), synthetic.part(REMITTANCE))}
    with pytest.raises(CrashSimulation, match=window):
        _poll(config, FakeMailbox(messages), _at(window))
    assert _rows(config, "SELECT status FROM IngestRuns") == [("running",)]
    mailbox = FakeMailbox(messages)

    report = _poll(config, mailbox)

    assert (report.status, report.ledgered, report.non_ledger, report.documents_archived) == (
        "completed", 1, 1, retry_archives,
    )
    assert _partition(report) == (2, 2)
    assert mailbox.fetch_calls == [[101]]
    assert _rows(config, "SELECT state, settled FROM IngestAttachments ORDER BY id") == [
        ("ledgered", 1), ("non_ledger", 1),
    ]
    [(invoice_id,)] = _rows(config, "SELECT document_id FROM Invoices")
    assert _rows(config, "SELECT document_id FROM ProcessingEvents WHERE state = 'ledgered'") == [(invoice_id,)]
    assert len(_objects(config)) == 2
    [(status, error, finished, before, after, counts_json)] = _rows(
        config, "SELECT status, error_category, finished_at, cursor_before, cursor_after, counts_json "
        "FROM IngestRuns WHERE id = 1",
    )
    assert (status, error, before, after) == (
        "failed", "interrupted", None, None if window == "after_fetch" else 101,
    )
    assert finished is not None
    assert json.loads(counts_json) == dict.fromkeys(COUNT_KEYS, 0) | {
        "messages_seen": int(window != "after_fetch"),
        "eligible_attachments": int(window == "after_settle"),
        "ledgered": int(window == "after_settle"),
        "documents_archived": 2 - retry_archives,
    }
    assert _counts(_poll(config, FakeMailbox(messages))) == dict.fromkeys(COUNT_KEYS, 0)


@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.parametrize("rejected", [True, False])
def test_recover_evidence_without_fetch(configured_poll, monkeypatch, linked, rejected):
    config = configured_poll
    with pytest.raises(CrashSimulation):
        _poll(config, FakeMailbox({101: _mail()}), _at("after_record"))
    identity = ingest.source_identity(config.account_tag, config.folder or "INBOX", 7, 101, "evidence")
    outcome = "evidence_auth" if rejected else Evidence("acme", 100, None, "A")
    data = manifest_bytes(identity, outcome, ())
    with closing(open_ledger(config)) as ledger:
        add_invoice(ledger, "A", 100, date(2026, 12, 1))
        with ledger.connection:
            ledger.connection.execute(
                "UPDATE IngestAttachments SET part_path = 'evidence', content_hash = ?",
                (sha256(data).hexdigest(),),
            )
        if not linked:
            write = ledger.archive.write

            def interrupt(*args, **kwargs):
                write(*args, **kwargs)
                raise CrashSimulation("installed")

            monkeypatch.setattr(ledger.archive, "write", interrupt)
        with pytest.raises(CrashSimulation):
            ledger.process(ExtractionResult(True, "payment_evidence"), data,
                           source_identity=identity, simulate_crash_after_archive=True)
    mailbox = FakeMailbox()
    report = _poll(config, mailbox)
    assert (report.recovered, report.exceptions, report.non_ledger) == (1, int(rejected), int(not rejected))
    assert _partition(report) == (1, 1)
    assert _poll(config, mailbox).recovered == 0
    assert not mailbox.fetch_calls
    assert _rows(config, "SELECT state, settled FROM IngestAttachments") == [
        ("exception" if rejected else "non_ledger", 1),
    ]
    assert _rows(config, "SELECT payment_state FROM Payments") == ([] if rejected else [("owner-evidenced",)])
    assert _rows(config, "SELECT category FROM Exceptions") == ([("evidence_auth",)] if rejected else [])


@pytest.mark.parametrize("archive_linked", [False, True])
def test_ledger_commit_before_checkpoint_is_reconciled_without_fetch(
    configured_poll: IngestConfig, monkeypatch: pytest.MonkeyPatch, archive_linked: bool,
) -> None:
    config = configured_poll
    with monkeypatch.context() as patch:
        if archive_linked:
            process = Ledger.process

            def crash_after_archive(
                ledger: Ledger, result: ExtractionResult, data: bytes, *, source_identity: str,
            ) -> None:
                process(ledger, result, data, source_identity=source_identity, simulate_crash_after_archive=True)

            patch.setattr(Ledger, "process", crash_after_archive)
        with pytest.raises(CrashSimulation):
            _poll(config, FakeMailbox({101: _mail()}), _at("after_ledger"))
    assert _rows(config, "SELECT document_id, settled FROM IngestAttachments") == [(None, 0)]
    assert _rows(config, "SELECT state FROM Processing WHERE archive_reference IS NOT NULL") == [
        ("archived" if archive_linked else "ledgered",),
    ]
    mailbox = FakeMailbox()

    report = _poll(config, mailbox)

    assert (report.status, report.recovered, report.messages_seen, report.documents_archived) == (
        "completed", int(archive_linked), 0, 0,
    )
    assert (report.ledgered, _partition(report), mailbox.fetch_calls) == (1, (1, 1), [])
    [(invoice_id,)] = _rows(config, "SELECT document_id FROM Invoices")
    assert _rows(config, "SELECT document_id, state, settled FROM IngestAttachments") == [(invoice_id, "ledgered", 1)]
    assert _rows(config, "SELECT document_id FROM ProcessingEvents WHERE state = 'ledgered'") == [(invoice_id,)]
    assert _rows(config, "SELECT category FROM Exceptions") == []
    assert len(_objects(config)) == 1
    assert [json.loads(row[0])["ledgered"] for row in _rows(
        config, "SELECT counts_json FROM IngestRuns ORDER BY id",
    )] == [0, 1]


@pytest.mark.parametrize("corrupt", [False, True])
def test_archive_file_installed_before_reference_commit_is_recoverable(
    configured_poll: IngestConfig, monkeypatch: pytest.MonkeyPatch, corrupt: bool,
) -> None:
    config = configured_poll
    real_write = ArchiveWriter.write

    def install_then_interrupt(writer: ArchiveWriter, data: bytes, *, source_name: str | None = None) -> ArchiveEntry:
        real_write(writer, data, source_name=source_name)
        raise CrashSimulation("archive installed")

    with monkeypatch.context() as patch:
        patch.setattr(ArchiveWriter, "write", install_then_interrupt)
        with pytest.raises(CrashSimulation, match="archive installed"):
            _poll(config, FakeMailbox({101: _mail()}))
    [installed] = _objects(config)
    assert installed.read_bytes() == INVOICE
    assert _rows(config, "SELECT state, archive_reference FROM Processing") == [("discovered", None)]
    assert _rows(config, "SELECT state FROM ProcessingEvents") == [("discovered",)]
    if corrupt:
        installed.write_bytes(b"synthetic corrupt object")
    mailbox = FakeMailbox()

    report = _poll(config, mailbox)

    assert not mailbox.fetch_calls and _rows(config, "SELECT category FROM Exceptions") == []
    if corrupt:
        assert (report.status, report.error_category, mailbox.select_calls) == ("failed", "archive_recovery_failed", 0)
        assert _rows(config, "SELECT settled FROM IngestAttachments") == [(0,)]
        assert _rows(config, "SELECT document_id FROM Invoices") == []
    else:
        assert (report.recovered, report.ledgered, report.documents_archived, _partition(report)) == (1, 1, 1, (1, 1))
        assert _rows(config, "SELECT state, settled FROM IngestAttachments") == [("ledgered", 1)]
        assert _rows(config, "SELECT COUNT(*) FROM Invoices") == [(1,)]
        assert _objects(config) == [installed]


def test_unreadable_archive_resident_work_keeps_the_report_pending(configured_poll: IngestConfig) -> None:
    config = configured_poll
    with pytest.raises(CrashSimulation):
        _poll(config, FakeMailbox({101: _mail()}), _at("after_record"))
    path = config.ledger_db.with_name("synthetic-input.pdf")
    path.write_bytes(INVOICE)
    with closing(open_ledger(config)) as ledger:
        with pytest.raises(CrashSimulation):
            ledger.process(
                extract.process(path, packs=[synthetic.pack()], entities=list(config.entities)),
                INVOICE, simulate_crash_after_archive=True,
            )
        [archived] = _objects(config)
        archived.write_bytes(b"synthetic corrupt object")
        [retryable] = ledger.recover(archived_only=True)
        with ledger.connection:
            ledger.connection.execute("UPDATE IngestAttachments SET document_id = ?", (retryable.document_id,))
    mailbox = FakeMailbox({101: _mail()})

    report = _poll(config, mailbox)

    assert (report.status, report.pending_after_run, report.exceptions, report.retryable_failures) == (
        "pending_work", 1, 0, 1,
    )
    assert mailbox.fetch_calls == []
    assert _rows(config, "SELECT settled, state, category FROM IngestAttachments") == [
        (0, "retryable_failure", "archive_integrity_failed"),
    ]
    archived.write_bytes(INVOICE)
    resumed = _poll(config, FakeMailbox())
    assert (resumed.status, resumed.recovered, resumed.ledgered, resumed.pending_after_run) == ("completed", 1, 1, 0)


def test_failed_archive_write_is_retried_by_refetch(configured_poll: IngestConfig) -> None:
    config = configured_poll
    failed = _poll(_failed_archive(config), FakeMailbox({101: _mail()}))
    assert (failed.status, failed.retryable_failures, failed.pending_after_run) == ("pending_work", 1, 1)
    [(document_id, state, category)] = _rows(config, "SELECT document_id, state, category FROM IngestAttachments")
    assert document_id and (state, category) == ("retryable_failure", "archive_write_failed")
    mailbox = FakeMailbox({101: _mail()})

    report = _poll(config, mailbox)

    assert (report.status, report.ledgered, report.pending_after_run) == ("completed", 1, 0)
    assert mailbox.fetch_calls == [[101]]
    with closing(open_ledger(config)) as ledger:
        assert ledger.state_history(document_id) == ["discovered", "retryable_failure", "archived", "ledgered"]
    assert _rows(config, "SELECT document_id FROM Invoices") == [(document_id,)]


@pytest.mark.parametrize("vanished", [False, True])
def test_recorded_fetch_omission_distinguishes_transient_from_vanished(
    configured_poll: IngestConfig, vanished: bool,
) -> None:
    config = configured_poll
    with pytest.raises(CrashSimulation):
        _poll(config, FakeMailbox({101: _mail()}), _at("after_record"))
    mailbox = FakeMailbox({} if vanished else {101: _mail()})
    mailbox.omit_uids.add(101)

    report = _poll(config, mailbox)

    assert (report.messages_seen, mailbox.fetch_calls, mailbox.exists_calls) == (0, [[101]], [101])
    assert _partition(report) == (int(vanished), int(vanished))
    assert _rows(config, "SELECT COUNT(*) FROM Invoices") == [(0,)]
    if vanished:
        assert (report.status, report.exceptions, report.pending_after_run) == ("completed", 1, 0)
        assert _rows(config, "SELECT category, archive_reference FROM Exceptions") == [("source_unavailable", None)]
        assert _rows(config, "SELECT state, settled FROM IngestAttachments") == [("exception", 1)]
        assert _counts(_poll(config, FakeMailbox())) == dict.fromkeys(COUNT_KEYS, 0)
    else:
        assert (report.status, report.exceptions, report.pending_after_run) == ("pending_work", 0, 1)
        assert _rows(config, "SELECT settled FROM IngestAttachments") == [(0,)]
        assert _rows(config, "SELECT category FROM Exceptions") == []
        assert _poll(config, FakeMailbox({101: _mail()})).ledgered == 1


@pytest.mark.parametrize("new_epoch", [False, True])
def test_expunged_discovered_message_reports_exactly_one_message_unavailable(
    configured_poll: IngestConfig, new_epoch: bool,
) -> None:
    config = configured_poll
    uid = 501 if new_epoch else 101
    with pytest.raises(CrashSimulation):
        _poll(config, FakeMailbox({101: _mail(), 102: _mail(SECOND_INVOICE)}), _at("after_fetch"))
    mailbox = FakeMailbox({uid: _mail()}, uidvalidity=8 if new_epoch else 7)

    report = _poll(config, mailbox)

    lost = 2 if new_epoch else 1
    assert mailbox.fetch_calls == [[uid]]
    assert mailbox.exists_calls == ([] if new_epoch else [102])
    assert (report.status, report.messages_unavailable, report.exceptions, report.pending_after_run) == (
        "completed", lost, lost, 0,
    )
    assert (report.ledgered, _partition(report)) == (1, (1 + lost, 1 + lost))
    assert _rows(config, "SELECT category FROM Exceptions") == [("message_unavailable",)] * lost
    assert _rows(config, "SELECT uid FROM IngestMessages WHERE state = 'unavailable' ORDER BY uid") == (
        [(101,), (102,)] if new_epoch else [(102,)]
    )


def test_uidvalidity_change_reconciles_old_occurrences_after_resend(configured_poll: IngestConfig) -> None:
    config = configured_poll
    multipart = synthetic.message(synthetic.part(INVOICE), synthetic.part(SECOND_INVOICE))
    with pytest.raises(CrashSimulation):
        _poll(config, FakeMailbox({101: multipart}), _at("after_record"))
    mailbox = FakeMailbox({501: _mail()}, uidvalidity=8)

    report = _poll(config, mailbox)

    assert (mailbox.search_calls, mailbox.fetch_calls) == (["SINCE 2026-12-01"], [[501]])
    assert (report.status, report.ledgered, report.exceptions, _partition(report)) == ("completed", 2, 1, (3, 3))
    [(invoice_id,)] = _rows(config, "SELECT document_id FROM Invoices")
    assert _rows(config, "SELECT document_id, state FROM IngestAttachments WHERE part_path = '2' ORDER BY id") == [
        (invoice_id, "ledgered"), (invoice_id, "ledgered"),
    ]
    assert _rows(config, "SELECT state, category, settled FROM IngestAttachments WHERE part_path = '3'") == [
        ("exception", "source_unavailable", 1),
    ]


_MALFORMED = (
    b'Content-Type: multipart/mixed; boundary="absent"\r\n\r\n'
    b'Content-Type: application/pdf\r\n\r\nsynthetic-malformed-raw-canary'
)


def _malformed_with_healthy_sibling() -> bytes:
    malformed = EmailMessage()
    malformed["Content-Type"] = 'multipart/mixed; boundary="absent"'
    malformed.set_payload("synthetic-malformed-raw-canary")
    forwarded = EmailMessage()
    forwarded["Content-Type"] = "message/rfc822"
    forwarded.set_payload([malformed])
    return synthetic.message(forwarded, synthetic.part(INVOICE))


@pytest.mark.parametrize("interrupted", [False, True])
def test_malformed_email_becomes_a_metadata_only_exception(configured_poll: IngestConfig, interrupted: bool) -> None:
    config = configured_poll
    messages = {101: _malformed_with_healthy_sibling(), 102: _MALFORMED}
    if interrupted:
        with pytest.raises(CrashSimulation):
            _poll(config, FakeMailbox(messages), _at("after_record"))
    mailbox = FakeMailbox(messages)

    report = _poll(config, mailbox)

    assert (report.status, report.malformed_messages, report.ledgered, _partition(report)) == ("completed", 2, 1, (3, 3))
    assert _rows(config, "SELECT category, archive_reference FROM Exceptions") == [("message_malformed", None)] * 2
    assert _rows(config, "SELECT suffix, content_hash, settled FROM IngestAttachments WHERE part_path = 'message'") == [
        (None, None, 1), (None, None, 1),
    ]
    assert [obj.read_bytes() for obj in _objects(config)] == [INVOICE]
    with closing(sqlite3.connect(config.ledger_db)) as reader:
        assert "synthetic-malformed-raw-canary" not in "\n".join(reader.iterdump())


def test_interrupted_observe_run_keeps_scan_counts_and_is_interrupted(
    configured_poll: IngestConfig, caplog: pytest.LogCaptureFixture,
) -> None:
    config = configured_poll
    caplog.set_level(logging.INFO, logger="pipeline.ingest")
    with pytest.raises(CrashSimulation):
        _poll(replace(config, entities=()), FakeMailbox({101: _mail()}), _at("after_fetch"))

    assert _poll(config, FakeMailbox()).status == "completed"

    [(status, error, mode, counts)] = _rows(
        config, "SELECT status, error_category, mode, counts_json FROM IngestRuns WHERE id = 1",
    )
    assert (status, error, mode, json.loads(counts)) == (
        "failed", "interrupted", "observe", dict.fromkeys(COUNT_KEYS, 0) | {
            "messages_seen": 1, "eligible_attachments": 1,
        },
    )
    assert _rows(config, "SELECT uid FROM IngestMessages") == []
    assert _run_log_fields(caplog, 1) == [
        (logging.WARNING, {"run_id": "1", "category": "interrupted"}),
        (logging.INFO, {"run_id": "1", "status": "failed", **_logged_counts(messages_seen=1, eligible_attachments=1)}),
    ]


def test_unexpected_extraction_error_is_isolated_to_one_item(
    configured_poll: IngestConfig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    original = extract.process
    sentinel = "synthetic diagnostic payload must not be logged"

    def extract_one(path: Path, **options: Any) -> ExtractionResult:
        if path.read_bytes() == UNKNOWN:
            raise ValueError(sentinel)
        return original(path, **options)

    monkeypatch.setattr(extract, "process", extract_one)
    report = _poll(configured_poll, FakeMailbox({101: synthetic.message(synthetic.part(UNKNOWN), synthetic.part(INVOICE))}))

    assert (report.status, report.ledgered, report.exceptions, _partition(report)) == ("completed", 1, 1, (2, 2))
    assert _rows(configured_poll, "SELECT category FROM Exceptions") == [("ingest_internal_error",)]
    assert sentinel not in caplog.text
    assert [(record.levelname, record.args) for record in caplog.records if record.name == "pipeline.ingest"] == [
        ("WARNING", ("ValueError",)),
    ]


@pytest.mark.parametrize("fault_type", [sqlite3.OperationalError, OSError])
def test_storage_error_fails_the_run_and_propagates(
    configured_poll: IngestConfig, monkeypatch: pytest.MonkeyPatch, fault_type: type[sqlite3.OperationalError] | type[OSError],
) -> None:
    config = configured_poll
    original = extract.process
    fault = fault_type("synthetic storage fault")
    messages = {101: synthetic.message(synthetic.part(INVOICE), synthetic.part(REMITTANCE))}

    def extract_one(path: Path, **options: Any) -> ExtractionResult:
        if path.read_bytes() == REMITTANCE:
            raise fault
        return original(path, **options)

    with monkeypatch.context() as patch:
        patch.setattr(extract, "process", extract_one)
        with pytest.raises(fault_type) as caught:
            _poll(config, FakeMailbox(messages))
    assert caught.value is fault
    [(status, category, cursor, counts)] = _rows(
        config, "SELECT status, error_category, cursor_after, counts_json FROM IngestRuns",
    )
    assert (status, category, cursor) == ("failed", "storage_error", 101)
    assert json.loads(counts) == dict.fromkeys(COUNT_KEYS, 0) | {
        "messages_seen": 1, "eligible_attachments": 1, "ledgered": 1, "documents_archived": 1, "pending_after_run": 1,
    }
    assert _rows(config, "SELECT state, settled FROM IngestAttachments ORDER BY id") == [("ledgered", 1), ("pending", 0)]
    assert _poll(config, FakeMailbox(messages)).non_ledger == 1


def test_invalid_vendor_packs_fail_the_run_before_any_connection(
    configured_poll: IngestConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken_packs() -> None:
        raise ValueError("synthetic pack details")

    monkeypatch.setattr(ingest, "load_packs", broken_packs)
    mailbox = FakeMailbox({101: _mail()})
    report = _poll(configured_poll, mailbox)

    assert (report.status, report.error_category, mailbox.select_calls) == ("failed", "vendor_pack_invalid", 0)
    assert _rows(configured_poll, "SELECT status, error_category FROM IngestRuns") == [("failed", "vendor_pack_invalid")]


def test_second_poll_on_a_locked_ledger_is_refused(configured_poll: IngestConfig) -> None:
    config = configured_poll
    mailbox = FakeMailbox({101: _mail()})
    lock = config.ledger_db.with_suffix(".db.lock")
    with lock.open("xb") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)

        report = _poll(config, mailbox)

        assert (report.status, report.error_category, report.run_id) == ("failed", "poll_already_running", None)
        assert _counts(report) == dict.fromkeys(COUNT_KEYS, 0)
        assert mailbox.select_calls == 0
        assert _rows(config, "SELECT id FROM IngestRuns") == []
    assert _poll(config, mailbox).ledgered == 1


@pytest.mark.parametrize("symlink", [True, False], ids=["symlink", "inconsistent-config"])
def test_second_poll_on_same_open_database_cannot_interrupt_active_poll(
    configured_poll: IngestConfig, symlink: bool,
) -> None:
    config = configured_poll
    alias = config.ledger_db.with_name("alias.db")
    contender_path = config.ledger_db
    if symlink:
        alias.symlink_to(config.ledger_db.name)
        contender_path = alias
    contender_config = replace(config, ledger_db=alias)
    contender_mailbox = FakeMailbox()
    run_query = "SELECT status, error_category, json_extract(counts_json, '$.ledgered') FROM IngestRuns ORDER BY id"
    overlaps = []

    with closing(open_ledger(config)) as first, closing(Ledger(contender_path, config.archive_dir)) as second:
        assert contender_path.samefile(config.ledger_db)

        def overlap(window: str) -> None:
            if window == "after_ledger":
                assert _rows(config, run_query) == [("running", None, 0)]
                report = poll(contender_config, second, contender_mailbox, clock=fixed_clock())
                overlaps.append((report, _rows(config, run_query)))

        original = poll(config, first, FakeMailbox({101: _mail()}), clock=fixed_clock(), crash=overlap)

    [(contender, live_runs)] = overlaps
    assert (contender.status, contender.error_category, contender.run_id, contender_mailbox.select_calls) == (
        "failed", "poll_already_running", None, 0,
    ), (live_runs, _rows(config, run_query))
    assert _counts(contender) == dict.fromkeys(COUNT_KEYS, 0)
    assert live_runs == [("running", None, 0)]
    assert (original.status, original.ledgered) == ("completed", 1)
    assert _rows(config, run_query) == [("completed", None, 1)]
    assert _rows(config, "SELECT state, settled FROM IngestAttachments") == [("ledgered", 1)]
    assert _rows(config, "SELECT COUNT(*) FROM Invoices") == [(1,)]


def test_poll_refuses_hard_linked_ledger_under_both_names(configured_poll: IngestConfig) -> None:
    config = configured_poll
    alias = config.ledger_db.with_name("hard-link.db")
    mailbox = FakeMailbox({101: _mail()})

    with closing(open_ledger(config)) as ledger:
        alias.hardlink_to(config.ledger_db)
        linked_config = replace(config, ledger_db=alias)
        with closing(open_ledger(linked_config)) as linked_ledger:
            for candidate, opened in ((config, ledger), (linked_config, linked_ledger)):
                report = poll(candidate, opened, mailbox, clock=fixed_clock())
                assert (report.status, report.error_category, report.run_id) == (
                    "failed", "poll_database_unsupported", None,
                )
        assert mailbox.select_calls == 0
        assert _rows(config, "SELECT id FROM IngestRuns") == []
        assert _rows(config, "SELECT id FROM Invoices") == []
        alias.unlink()
        assert poll(config, ledger, mailbox, clock=fixed_clock()).ledgered == 1


def test_distinct_open_ledgers_do_not_share_a_poll_lock(configured_poll: IngestConfig) -> None:
    config = configured_poll
    other_config = replace(config, ledger_db=config.ledger_db.with_name("other.db"))
    other_mailbox = FakeMailbox()
    with closing(open_ledger(other_config)) as other:
        def overlap(window: str) -> None:
            if window == "after_ledger":
                assert poll(config, other, other_mailbox, clock=fixed_clock()).status == "completed"

        assert _poll(config, FakeMailbox({101: _mail()}), overlap).ledgered == 1

    assert other_mailbox.select_calls == 1
    assert _rows(other_config, "SELECT status FROM IngestRuns") == [("completed",)]


# --- todo 8: count invariant, command line, safe logging and packaging ---

CONTENT_SENTINELS = (
    synthetic.CANARY_SUBJECT,
    synthetic.CANARY_FILENAME,
    synthetic.CANARY_BODY,
    synthetic.CANARY_BYTES.decode(),
)
CANARY_DISPLAY = "Canary Display 7f3a"



def test_poll_survives_deeply_nested_from_header(configured_poll: IngestConfig) -> None:
    """Hostile nested From comments must not abort poll or leave the UID pending forever."""
    from tests.test_attachments import _hostile_from_raw

    report = _poll(configured_poll, FakeMailbox({101: _hostile_from_raw()}))
    assert report.status == "completed"
    assert report.exceptions == 0
    rows = _rows(
        configured_poll,
        "SELECT from_address, header_message_id FROM IngestMessages WHERE uid = 101",
    )
    assert rows == [(None, "<ok@example.invalid>")]


def write_cli_config(directory: Path, **overrides: Any) -> tuple[Path, IngestConfig]:
    """Write a valid JSON config and its matching in-memory config for seeding."""
    directory.mkdir(parents=True, exist_ok=True)
    entities = tuple(overrides.get("entities", ENTITIES))
    data: dict[str, Any] = {
        "username": USERNAME,
        "secrets_file": str(write_secrets(directory / "secrets.json")),
        "since_date": SINCE_DATE,
        "ledger_db": str(directory / "ledger.sqlite3"),
        "archive_dir": str(directory / "archive"),
        "entities": list(entities),
    }
    data.update(overrides)
    path = directory / "config.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    config = IngestConfig(
        host="imap.example.invalid", port=993, username=USERNAME, password=PASSWORD,
        folder=None, timeout_seconds=60.0, since_date=date(2026, 12, 1),
        ledger_db=directory / "ledger.sqlite3", archive_dir=directory / "archive",
        entities=entities,
    )
    return path, config


def _string_values(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _string_values(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _string_values(item)


def _ledger_text(ledger_db: Path) -> list[tuple[str, str, str]]:
    """Every table's every column as text, for the sentinel sweep."""
    rows: list[tuple[str, str, str]] = []
    with closing(sqlite3.connect(ledger_db)) as reader:
        tables = [row[0] for row in reader.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )]
        for table in tables:
            columns = [row[1] for row in reader.execute(f"PRAGMA table_info({table})")]
            for row in reader.execute(f"SELECT * FROM {table}"):
                rows.extend(
                    (table, column, "" if value is None else str(value))
                    for column, value in zip(columns, row)
                )
    return rows


def test_count_invariant_is_enforced(
    configured_poll: IngestConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    balanced = dict.fromkeys(COUNT_KEYS, 0) | {
        "eligible_attachments": 3, "messages_unavailable": 1, "ledgered": 2, "exceptions": 2,
    }
    ingest._assert_count_invariant(balanced)
    for key in (
        "eligible_attachments", "malformed_messages", "messages_unavailable",
        "ledgered", "non_ledger", "exceptions", "retryable_failures",
    ):
        with pytest.raises(ingest.CountInvariantError):
            ingest._assert_count_invariant(balanced | {key: balanced[key] + 1})

    def refuse(counts: dict[str, int]) -> None:
        raise ingest.CountInvariantError((counts["eligible_attachments"], counts["ledgered"]))

    monkeypatch.setattr(ingest, "_assert_count_invariant", refuse)
    config = configured_poll
    report = _poll(config, FakeMailbox({101: _mail()}))

    assert (report.status, report.error_category) == ("failed", "count_invariant_violated")
    assert report.ledgered == 1
    assert _rows(config, "SELECT COUNT(*) FROM Invoices") == [(1,)]
    [(status, error, counts_json)] = _rows(config, "SELECT status, error_category, counts_json FROM IngestRuns")
    assert (status, error) == ("failed", "count_invariant_violated")
    assert json.loads(counts_json)["ledgered"] == 1

    observe_dir = tmp_path / "observe"
    observe_dir.mkdir()
    observe = make_config(observe_dir, entities=())
    assert _poll(observe, FakeMailbox({101: _mail()})).status == "observed"
    assert _rows(observe, "SELECT status, mode FROM IngestRuns") == [("observed", "observe")]


@pytest.mark.parametrize("failure_path", ["normal", "storage", "stale"])
def test_unbalanced_checkpoint_finalizes_with_committed_archive_count(
    configured_poll: IngestConfig, caplog: pytest.LogCaptureFixture,
    failure_path: Literal["normal", "storage", "stale"],
) -> None:
    config = configured_poll
    caplog.set_level(logging.INFO, logger="pipeline.ingest")
    fault = OSError("synthetic storage fault after a durable checkpoint")

    def unbalance_checkpoint(window: str) -> None:
        if window != "after_settle":
            return
        with closing(sqlite3.connect(config.ledger_db)) as writer, writer:
            run_id, checkpoint = writer.execute(
                "SELECT id, counts_json FROM IngestRuns WHERE status = 'running'",
            ).fetchone()
            counts = json.loads(checkpoint)
            counts["ledgered"] += 1
            writer.execute("UPDATE IngestRuns SET counts_json = ? WHERE id = ?", (json.dumps(counts), run_id))
        match failure_path:
            case "storage":
                raise fault
            case "stale":
                raise CrashSimulation(window)
            case "normal":
                return

    mailbox = FakeMailbox({101: _mail()})
    match failure_path:
        case "normal":
            report = _poll(config, mailbox, unbalance_checkpoint)
            assert (report.status, report.error_category) == ("failed", "count_invariant_violated")
            assert (report.documents_archived, report.cursor_uidvalidity, report.cursor_last_uid) == (1, 7, 101)
        case "storage":
            with pytest.raises(OSError) as caught:
                _poll(config, mailbox, unbalance_checkpoint)
            assert caught.value is fault
        case "stale":
            with pytest.raises(CrashSimulation):
                _poll(config, mailbox, unbalance_checkpoint)
            assert _poll(config, FakeMailbox()).status == "completed"

    [(status, error, finished_at, checkpoint)] = _rows(
        config, "SELECT status, error_category, finished_at, counts_json FROM IngestRuns WHERE id = 1",
    )
    assert (status, error) == ("failed", "count_invariant_violated")
    assert finished_at is not None
    counts = json.loads(checkpoint)
    assert (counts["eligible_attachments"], counts["ledgered"]) == (1, 2)
    assert _rows(config, "SELECT COUNT(*) FROM Invoices") == [(1,)]
    assert _rows(config, "SELECT COUNT(*) FROM ProcessingEvents WHERE state = 'archived'") == [(1,)]
    assert counts["documents_archived"] == 1
    assert _run_log_fields(caplog, 1) == [
        (logging.WARNING, {"run_id": "1", "category": "count_invariant_violated"}),
        (logging.INFO, {"run_id": "1", "status": "failed", **_logged_counts(
            messages_seen=1, eligible_attachments=1, documents_archived=1, ledgered=2,
        )}),
    ]


def test_interrupted_poll_keeps_the_count_invariant(configured_poll: IngestConfig) -> None:
    config = configured_poll
    dropped = FakeMailbox({101: _mail(), 102: _mail(SECOND_INVOICE)}, fail_fetch_call=2)

    failed = _poll(config, dropped)

    assert (failed.status, failed.error_category) == ("failed", "connection_lost")
    assert (failed.messages_seen, failed.eligible_attachments, failed.ledgered) == (1, 1, 1)
    assert _partition(failed) == (1, 1)
    [(status, error, counts_json)] = _rows(config, "SELECT status, error_category, counts_json FROM IngestRuns")
    assert (status, error) == ("failed", "connection_lost")
    committed = json.loads(counts_json)
    assert (committed["messages_seen"], committed["eligible_attachments"], committed["ledgered"]) == (1, 1, 1)

    with pytest.raises(CrashSimulation):
        _poll(config, FakeMailbox({201: _mail()}), _at("after_settle"))

    assert _poll(config, FakeMailbox()).status == "completed"

    [(status, error, counts_json)] = _rows(
        config, "SELECT status, error_category, counts_json FROM IngestRuns WHERE id = 2",
    )
    assert (status, error) == ("failed", "interrupted")
    stale = json.loads(counts_json)
    assert (stale["messages_seen"], stale["eligible_attachments"], stale["ledgered"]) == (1, 1, 1)
    assert (
        stale["eligible_attachments"] + stale["malformed_messages"] + stale["messages_unavailable"]
        == stale["ledgered"] + stale["non_ledger"] + stale["exceptions"] + stale["retryable_failures"]
    )


def test_restore_from_snapshot_repolls_only_newer_messages(configured_poll: IngestConfig, tmp_path: Path) -> None:
    config = configured_poll
    assert _poll(config, FakeMailbox({101: _mail(), 102: _mail(SECOND_INVOICE)})).ledgered == 2
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    shutil.copy2(config.ledger_db, snapshot / "ledger.db")
    shutil.copytree(config.archive_dir, snapshot / "archive")

    live = FakeMailbox({101: _mail(), 102: _mail(SECOND_INVOICE), 103: _mail(), 104: _mail(SECOND_INVOICE)})
    assert _poll(config, live).ledgered == 2
    live.fetch_calls.clear()

    config.ledger_db.unlink()
    shutil.rmtree(config.archive_dir)
    shutil.copy2(snapshot / "ledger.db", config.ledger_db)
    shutil.copytree(snapshot / "archive", config.archive_dir)

    restored = _poll(config, live)

    assert live.fetch_calls == [[103], [104]]
    assert (restored.status, restored.ledgered, restored.cursor_last_uid) == ("completed", 2, 104)
    assert _rows(config, "SELECT COUNT(*), COUNT(DISTINCT business_key) FROM Invoices") == [(2, 2)]
    assert _rows(config, "SELECT last_uid FROM IngestMailboxes") == [(104,)]
    assert _rows(config, "SELECT uid FROM IngestMessages ORDER BY uid") == [(101,), (102,), (103,), (104,)]
    assert len(_objects(config)) == 2


def test_logs_and_cli_output_contain_no_message_content(
    configured_poll: IngestConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str],
) -> None:
    caplog.set_level(logging.INFO, logger="pipeline.ingest")
    install_pdf_bodies(monkeypatch, {
        INVOICE: synthetic.invoice_text(),
        synthetic.CANARY_BYTES: "Unclassified synthetic content",
    })
    sender = f"{CANARY_DISPLAY} <{synthetic.CANARY_SENDER}>"

    def canary_mail(*parts: EmailMessage) -> bytes:
        return synthetic.message(
            *parts, subject=synthetic.CANARY_SUBJECT, sender=sender, body=synthetic.CANARY_BODY,
        )

    malformed = EmailMessage()
    malformed["Content-Type"] = 'multipart/mixed; boundary="absent"'
    malformed["From"] = sender
    malformed["Subject"] = synthetic.CANARY_SUBJECT
    malformed.set_payload(synthetic.CANARY_BODY)
    messages = {
        101: canary_mail(synthetic.part(synthetic.CANARY_BYTES, filename=synthetic.CANARY_FILENAME)),
        102: canary_mail(synthetic.part(INVOICE, filename=synthetic.CANARY_FILENAME)),
        103: malformed.as_bytes(),
    }
    path, seed = write_cli_config(tmp_path / "cli")

    def factory(*args: Any, **kwargs: Any) -> FakeMailbox:
        return FakeMailbox(messages)

    monkeypatch.setattr(ingest, "ImapMailbox", factory)
    code = ingest.main(["--config", str(path)])
    out, err = capsys.readouterr()

    assert (code, err) == (0, "")
    summary = json.loads(out)
    assert (summary["status"], summary["messages_seen"], summary["eligible_attachments"], summary["malformed_messages"], summary["ledgered"], summary["exceptions"]) == ("completed", 3, 2, 1, 1, 2)
    for token in (*CONTENT_SENTINELS, synthetic.CANARY_SENDER, CANARY_DISPLAY, PASSWORD):
        assert token not in caplog.text
        assert token not in out
        assert token not in err

    for table, column, value in _ledger_text(seed.ledger_db):
        assert CANARY_DISPLAY not in value, (table, column)
        if (table, column) != ("IngestMessages", "from_address"):
            assert synthetic.CANARY_SENDER not in value, (table, column)
        for token in CONTENT_SENTINELS:
            assert token not in value, (table, column)

    with closing(open_ledger(seed)) as ledger:
        workbook_path = generate_views(ledger, tmp_path / "cli" / "views")
    workbook = load_workbook(workbook_path)
    for sheet in workbook.worksheets:
        for row in sheet.iter_rows(values_only=True):
            for value in row:
                text = "" if value is None else str(value)
                for token in (*CONTENT_SENTINELS, synthetic.CANARY_SENDER, CANARY_DISPLAY):
                    assert token not in text, sheet.title
    workbook.close()


def test_cli_exit_codes_and_json_summary(
    configured_poll: IngestConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture,
) -> None:
    state: dict[str, FakeMailbox] = {}
    built: list[FakeMailbox] = []
    caplog.set_level(logging.INFO, logger="pipeline.ingest")

    def factory(*args: Any, **kwargs: Any) -> FakeMailbox:
        box = state["mailbox"]
        built.append(box)
        return box

    monkeypatch.setattr(ingest, "ImapMailbox", factory)

    def run(path: Path) -> tuple[int, dict[str, Any], str, str]:
        code = ingest.main(["--config", str(path)])
        out, err = capsys.readouterr()
        return code, json.loads(out), out, err

    completed_path, _seed = write_cli_config(tmp_path / "completed")
    state["mailbox"] = FakeMailbox({101: _mail()})
    code, summary, out, err = run(completed_path)
    assert (code, err) == (0, "")
    assert (summary["status"], summary["error_category"]) == ("completed", None)
    assert set(COUNT_KEYS) <= set(summary) and len(COUNT_KEYS) == 11
    assert out.strip().count("\n") == 0
    assert (summary["messages_seen"], summary["ledgered"], summary["documents_archived"]) == (1, 1, 1)

    caplog.clear()
    auth_path, _seed = write_cli_config(tmp_path / "auth")
    state["mailbox"] = FakeMailbox(fail_select=MailboxError("auth_failed"))
    code, summary, _out, err = run(auth_path)
    assert (code, err, summary["status"], summary["error_category"]) == (2, "", "failed", "auth_failed")
    assert _run_log_fields(caplog, 1) == [
        (logging.WARNING, {"run_id": "1", "category": "auth_failed"}),
        (logging.INFO, {"run_id": "1", "status": "failed", **_logged_counts()}),
    ]

    for name, mode in (("unsafe-0644", 0o644), ("unsafe-0700", 0o700)):
        unsafe_path, _seed = write_cli_config(tmp_path / name)
        (tmp_path / name / "secrets.json").chmod(mode)
        code, summary, _out, err = run(unsafe_path)
        assert (code, err, summary["status"], summary["error_category"]) == (3, "", "failed", "secrets_unsafe")

    checkout_path, _seed = write_cli_config(tmp_path / "checkout")
    (tmp_path / "checkout" / ".git").mkdir()
    code, summary, _out, err = run(checkout_path)
    assert (code, summary["status"], summary["error_category"]) == (3, "failed", "secrets_unsafe")
    assert len(built) == 2  # the config errors built and selected no mailbox

    pending_path, pending_seed = write_cli_config(tmp_path / "pending")
    with pytest.raises(CrashSimulation):
        _poll(pending_seed, FakeMailbox({101: _mail()}), _at("after_record"))
    pending_mailbox = FakeMailbox({101: _mail()})
    pending_mailbox.omit_uids.add(101)
    state["mailbox"] = pending_mailbox
    code, summary, _out, err = run(pending_path)
    assert (code, err, summary["status"]) == (0, "", "pending_work")
    assert summary["pending_after_run"] >= 1
    assert _rows(pending_seed, "SELECT status, error_category FROM IngestRuns ORDER BY id") == [
        ("failed", "interrupted"), ("pending_work", None),
    ]

    observed_path, observed_seed = write_cli_config(tmp_path / "observed", entities=[])
    state["mailbox"] = FakeMailbox({101: _mail()})
    code, summary, _out, err = run(observed_path)
    assert (code, err, summary["status"]) == (0, "", "observed")
    assert (summary["messages_seen"], summary["eligible_attachments"]) == (1, 1)
    for table in ("Invoices", "Processing", "IngestMessages", "IngestAttachments", "IngestMailboxes"):
        assert _rows(observed_seed, f"SELECT COUNT(*) FROM {table}") == [(0,)]
    assert _objects(observed_seed) == []

    broken_path, _seed = write_cli_config(tmp_path / "broken")
    data = json.loads(broken_path.read_text(encoding="utf-8"))
    del data["since_date"]
    broken_path.write_text(json.dumps(data), encoding="utf-8")
    code, summary, _out, err = run(broken_path)
    assert (code, err, summary["status"], summary["error_category"]) == (3, "", "failed", "config_invalid")

    ctrl_path, _seed = write_cli_config(tmp_path / "ctrl", folder="\x01")
    code, summary, out, err = run(ctrl_path)
    assert (code, err, summary) == (3, "", {"status": "failed", "error_category": "config_invalid"})
    assert out.strip().count("\n") == 0
    assert len(built) == 4  # control-char folder built no mailbox either

    code, summary, _out, err = run(tmp_path / "absent.json")
    assert (code, err, summary) == (3, "", {"status": "failed", "error_category": "config_invalid"})


@pytest.mark.parametrize("database_type", ["directory", "corrupt"])
def test_cli_returns_safe_storage_error_for_unopenable_ledger(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], database_type: Literal["directory", "corrupt"],
) -> None:
    path, config = write_cli_config(tmp_path)
    match database_type:
        case "directory":
            config.ledger_db.mkdir()
        case "corrupt":
            config.ledger_db.write_bytes(b"synthetic non-SQLite bytes" * 10)

    code = ingest.main(["--config", str(path)])

    out, err = capsys.readouterr()
    assert (code, err, len(out.splitlines())) == (2, "", 1)
    assert json.loads(out) == {"status": "failed", "error_category": "storage_error"}


def test_cli_translates_mid_poll_storage_error_without_losing_completed_work(
    configured_poll: IngestConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture,
) -> None:
    path, config = write_cli_config(tmp_path)
    caplog.set_level(logging.INFO, logger="pipeline.ingest")
    mailbox = FakeMailbox({101: _mail(), 102: _mail(REMITTANCE)})
    original = extract.process
    sentinel = "synthetic storage failure detail"

    def extract_one(source: Path, **options: Any) -> ExtractionResult:
        if source.read_bytes() == REMITTANCE:
            raise sqlite3.OperationalError(sentinel)
        return original(source, **options)

    monkeypatch.setattr(ingest, "ImapMailbox", lambda *args, **kwargs: mailbox)
    monkeypatch.setattr(extract, "process", extract_one)

    code = ingest.main(["--config", str(path)])

    out, err = capsys.readouterr()
    assert (code, err, len(out.splitlines())) == (2, "", 1)
    assert json.loads(out) == {"status": "failed", "error_category": "storage_error"}
    assert mailbox.closed and sentinel not in caplog.text
    assert _rows(config, "SELECT status, error_category FROM IngestRuns") == [("failed", "storage_error")]
    assert _rows(config, "SELECT COUNT(*) FROM Invoices") == [(1,)]
    assert _run_log_fields(caplog, 1) == [
        (logging.WARNING, {"run_id": "1", "category": "storage_error"}),
        (logging.INFO, {"run_id": "1", "status": "failed", **_logged_counts(
            messages_seen=2, eligible_attachments=1, documents_archived=1, ledgered=1,
        )}),
    ]


def test_poll_runs_against_real_imaplib_over_the_scripted_server(
    configured_poll: IngestConfig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    config = configured_poll
    caplog.set_level(logging.INFO, logger="pipeline.ingest")
    server = ScriptedServer(messages={101: _mail(), 102: _mail(REMITTANCE)})

    with closing(open_ledger(config)) as ledger:
        mailbox = connect_mailbox(monkeypatch, server)
        report = poll(config, ledger, mailbox, clock=fixed_clock())
        mailbox.close()
        first_phase = list(server.commands)
        second_mailbox = connect_mailbox(monkeypatch, server)
        second = poll(config, ledger, second_mailbox, clock=fixed_clock())
        second_mailbox.close()

    assert (report.status, report.ledgered, report.non_ledger) == ("completed", 1, 1)
    assert _run_log_fields(caplog, 1) == [
        (logging.INFO, {"run_id": "1", "status": "completed", **_logged_counts(
            messages_seen=2, eligible_attachments=2, documents_archived=2, ledgered=1, non_ledger=1,
        )}),
    ]
    assert _rows(config, "SELECT COUNT(*) FROM Invoices") == [(1,)]
    assert 'EXAMINE "[Gmail]/All Mail"' in first_phase
    assert "UID SEARCH SINCE 01-Dec-2026" in first_phase
    assert [command for command in first_phase if command.startswith("UID FETCH")] == [
        "UID FETCH 101 (UID INTERNALDATE BODY.PEEK[])",
        "UID FETCH 102 (UID INTERNALDATE BODY.PEEK[])",
    ]
    assert (second.status, second.messages_seen) == ("completed", 0)
    second_phase = server.commands[len(first_phase):]
    assert "UID SEARCH UID 103:*" in second_phase
    assert not [command for command in second_phase if command.startswith("UID FETCH")]


def test_mail_exceptions_appear_in_the_generated_workbook(configured_poll: IngestConfig, tmp_path: Path) -> None:
    config = configured_poll
    report = _poll(config, FakeMailbox({101: synthetic.message(synthetic.part(UNKNOWN)), 102: _MALFORMED}))

    assert (report.status, report.exceptions, report.malformed_messages) == ("completed", 2, 1)
    assert _rows(config, "SELECT category FROM Exceptions ORDER BY category") == [
        ("message_malformed",), ("unknown_document",),
    ]

    with closing(open_ledger(config)) as ledger:
        workbook_path = generate_views(ledger, tmp_path / "views")
    workbook = load_workbook(workbook_path)
    sheet = workbook["Exceptions"]
    header = [cell.value for cell in sheet[1]]
    rows = [[cell.value for cell in row] for row in sheet.iter_rows(min_row=2)]
    categories = sorted(str(row[header.index("category")]) for row in rows)
    assert categories == ["message_malformed", "unknown_document"]
    workbook.close()


def test_example_config_and_entry_point_are_declared() -> None:
    root = Path(__file__).resolve().parent.parent
    data = json.loads((root / "ingest.example.json").read_text(encoding="utf-8"))
    for key in ("username", "secrets_file", "since_date", "ledger_db", "archive_dir", "entities"):
        assert key in data
    assert (data["host"], data["port"], data["timeout_seconds"]) == ("imap.gmail.com", 993, 60)
    for text in _string_values(data):
        if text == "imap.gmail.com":
            continue
        assert text.startswith("<") and text.endswith(">"), text

    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    scripts = pyproject["project"]["scripts"]
    assert scripts["invoice-ingest"] == "pipeline.ingest:main"
    assert scripts["invoice-extract"] == "pipeline.extract:main"
