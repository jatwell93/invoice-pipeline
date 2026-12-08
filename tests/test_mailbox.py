"""Synthetic tests for the read-only IMAP mailbox boundary.

Every case runs the real imaplib over the scripted offline transport in
tests/scripted_imap.py: no socket is created, and no server text is ever
allowed to leave pipeline.mailbox.
"""

import logging
import re
import ssl
import traceback
from datetime import date

import pytest

from pipeline.mailbox import FetchedMessage, ImapMailbox, MailboxError
from tests.scripted_imap import ScriptedIMAP4, ScriptedServer, connect_mailbox

RAW = b"raw-message-bytes"
FETCH_LINE = "UID FETCH 101 (UID INTERNALDATE BODY.PEEK[])"
MUTATING_WORDS = {"SELECT", "STORE", "EXPUNGE", "CLOSE", "APPEND", "COPY", "MOVE", "DELETE"}


def open_selected(monkeypatch, server, **mailbox_kwargs):
    mailbox = connect_mailbox(monkeypatch, server, **mailbox_kwargs)
    mailbox.select()
    return mailbox


def _probe_select(mailbox):
    mailbox.select()


def _probe_search(mailbox):
    mailbox.select()
    mailbox.search_since(date(2026, 12, 3))


def _probe_fetch(mailbox):
    mailbox.select()
    mailbox.search_since(date(2026, 12, 3))
    mailbox.fetch([101])


def test_connection_uses_a_verifying_tls_context(monkeypatch):
    server = ScriptedServer(uidvalidity=7)
    seen = {}

    def factory(host, port, *, ssl_context, timeout):
        seen.update(host=host, port=port, context=ssl_context, timeout=timeout)
        return ScriptedIMAP4(host, port, timeout, server=server)

    monkeypatch.setattr("pipeline.mailbox.IMAP4_SSL", factory)
    mailbox = ImapMailbox("imap.example.invalid", "user@example.invalid", "secret-pass")
    assert seen == {}  # no client is created before select()
    assert mailbox.select() == 7
    assert seen["host"] == "imap.example.invalid"
    assert seen["port"] == 993
    assert seen["timeout"] == 60.0
    assert seen["context"].verify_mode == ssl.CERT_REQUIRED
    assert seen["context"].check_hostname is True


def test_wire_commands_are_read_only(monkeypatch):
    server = ScriptedServer(messages={101: RAW})
    mailbox = open_selected(monkeypatch, server)
    mailbox.search_since(date(2026, 12, 3))
    mailbox.fetch([101])
    mailbox.close()
    commands = server.commands
    assert any(command.startswith("LOGIN") for command in commands)
    assert 'EXAMINE "[Gmail]/All Mail"' in commands
    assert "UID SEARCH SINCE 03-Dec-2026" in commands
    assert FETCH_LINE in commands
    assert "LOGOUT" in commands
    for command in commands:
        words = command.split(" ")
        assert words[0] not in MUTATING_WORDS
        if words[0] == "UID":
            assert words[1] not in MUTATING_WORDS
        assert not ("BODY[" in command and "PEEK" not in command)


@pytest.mark.parametrize(
    "list_lines",
    [
        [b'(\\HasNoChildren \\All) "/" "[Gmail]/Alle Nachrichten"'],
        [(b'(\\HasNoChildren \\All) "/"', b'[Gmail]/Alle Nachrichten')],
    ],
)
def test_all_mail_is_resolved_by_special_use_attribute(monkeypatch, list_lines):
    server = ScriptedServer(list_lines=list_lines)
    mailbox = open_selected(monkeypatch, server)
    assert mailbox.selected_folder == "[Gmail]/Alle Nachrichten"
    assert 'EXAMINE "[Gmail]/Alle Nachrichten"' in server.commands


@pytest.mark.parametrize(
    "list_lines",
    [
        [b'(\\All) "/" "bad\x01name"'],
        [(b'(\\All) "/"', b'bad\x7fname')],
        [(b'(\\All) "/"', b'bad\x80name')],
    ],
)
def test_unsafe_all_name_is_response_invalid(monkeypatch, list_lines):
    server = ScriptedServer(list_lines=list_lines)
    mailbox = connect_mailbox(monkeypatch, server)
    with pytest.raises(MailboxError) as raised:
        mailbox.select()
    assert raised.value.category == "response_invalid"
    assert not any(command.startswith("EXAMINE") for command in server.commands)


@pytest.mark.parametrize(
    "list_lines",
    [
        [b'(\\HasNoChildren) "/" "INBOX"'],
        [b'(\\All) "/" "one"', b'(\\All) "/" "two"'],
    ],
)
def test_missing_or_ambiguous_all_attribute_is_mailbox_not_found(monkeypatch, list_lines):
    server = ScriptedServer(list_lines=list_lines)
    mailbox = connect_mailbox(monkeypatch, server)
    with pytest.raises(MailboxError) as raised:
        mailbox.select()
    assert raised.value.category == "mailbox_not_found"
    assert not any(command.startswith("EXAMINE") for command in server.commands)


def test_literal_folder_is_examined_without_list(monkeypatch):
    server = ScriptedServer()
    open_selected(monkeypatch, server, folder="INBOX")
    assert 'EXAMINE "INBOX"' in server.commands
    assert not any(command.startswith("LIST") for command in server.commands)
    with pytest.raises(ValueError, match="folder_must_be_ascii"):
        ImapMailbox("imap.example.invalid", "user@example.invalid", "secret-pass", folder="Boîte")
    with pytest.raises(ValueError, match="folder_control_characters"):
        ImapMailbox("imap.example.invalid", "user@example.invalid", "secret-pass", folder="bad\x01name")


def test_search_since_and_search_from_wire_formats(monkeypatch):
    server = ScriptedServer(messages={101: RAW, 102: b"raw-102"})
    mailbox = open_selected(monkeypatch, server)
    assert mailbox.search_since(date(2026, 12, 3)) == [101, 102]
    assert mailbox.search_from(102) == [102]
    assert mailbox.search_from(103) == [102]  # a `*` range always includes the newest message
    assert "UID SEARCH UID 102:*" in server.commands
    assert "UID SEARCH UID 103:*" in server.commands
    empty = open_selected(monkeypatch, ScriptedServer())
    assert empty.search_since(date(2026, 12, 3)) == []
    assert empty.search_from(1) == []


def test_fetch_uses_body_peek_and_parses_uid_internaldate_and_literal(monkeypatch):
    server = ScriptedServer(messages={101: RAW})
    mailbox = open_selected(monkeypatch, server)
    expected = [FetchedMessage(101, "03-Dec-2026 10:00:00 +1100", RAW)]
    assert mailbox.fetch([101]) == expected
    assert mailbox.fetch([101, 999]) == expected
    assert FETCH_LINE in server.commands


def test_fetch_batch_is_one_message_per_command(monkeypatch):
    server = ScriptedServer(messages={uid: RAW for uid in range(1, 121)})
    mailbox = open_selected(monkeypatch, server)
    mailbox.fetch(range(1, 121))
    fetches = [command for command in server.commands if command.startswith("UID FETCH")]
    assert len(fetches) == 120
    pattern = re.compile(r"UID FETCH \d+ \(UID INTERNALDATE BODY\.PEEK\[\]\)")
    assert all(pattern.fullmatch(command) for command in fetches)


def test_uid_exists_uses_a_single_uid_search(monkeypatch):
    server = ScriptedServer(messages={101: RAW})
    mailbox = open_selected(monkeypatch, server)
    assert mailbox.uid_exists(101) is True
    assert mailbox.uid_exists(999) is False
    assert "UID SEARCH UID 101:101" in server.commands
    assert "UID SEARCH UID 999:999" in server.commands


@pytest.mark.parametrize(
    ("category", "server_kwargs", "mailbox_kwargs", "probe"),
    [
        (
            "auth_failed",
            {"reject": {b"LOGIN": b"NO [AUTHENTICATIONFAILED] Invalid credentials CANARY-SERVER-7f3a"}},
            {},
            _probe_select,
        ),
        ("mailbox_select_failed", {"reject": {b"EXAMINE": b"NO no-examine CANARY-SERVER-7f3a"}}, {}, _probe_select),
        ("search_failed", {"reject": {b"SEARCH": b"BAD bad-search CANARY-SERVER-7f3a"}, "messages": {101: RAW}}, {}, _probe_search),
        ("fetch_failed", {"reject": {b"FETCH": b"NO no-fetch CANARY-SERVER-7f3a"}, "messages": {101: RAW}}, {}, _probe_fetch),
        ("connection_lost", {"close_after": {"LOGIN"}}, {"folder": "INBOX"}, _probe_select),
        ("connect_failed", {"greeting": b"* BYE unavailable CANARY-SERVER-7f3a\r\n"}, {}, _probe_select),
    ],
)
def test_failures_map_to_safe_categories(monkeypatch, category, server_kwargs, mailbox_kwargs, probe):
    server = ScriptedServer(**server_kwargs)
    mailbox = connect_mailbox(monkeypatch, server, **mailbox_kwargs)
    with pytest.raises(MailboxError) as raised:
        probe(mailbox)
    assert str(raised.value) == category
    assert raised.value.category == category
    assert "CANARY-SERVER" not in "".join(traceback.format_exception(raised.value))


@pytest.mark.parametrize(
    "source",
    ["configured", "quoted_list", "literal_list"],
)
def test_folder_name_with_boundary_quotes_keeps_identity(monkeypatch, source):
    # The folder's real name is  "Reports"  including its quote characters.
    server = ScriptedServer(
        list_lines=[b'(\\All) "/" "\\"Reports\\""']
        if source == "quoted_list"
        else [(b'(\\All) "/"', b'"Reports"')]
    )
    mailbox_kwargs = {"folder": '"Reports"'} if source == "configured" else {}
    mailbox = open_selected(monkeypatch, server, **mailbox_kwargs)
    assert mailbox.selected_folder == '"Reports"'
    assert 'EXAMINE "\\"Reports\\""' in server.commands


def test_list_eof_is_mailbox_list_failed(monkeypatch):
    class ListEOF(ScriptedServer):
        def _reply(self, socket, tag, command):
            if command.startswith("LIST"):
                socket.close()
                return
            super()._reply(socket, tag, command)

    mailbox = connect_mailbox(monkeypatch, ListEOF())
    with pytest.raises(MailboxError) as raised:
        mailbox.select()
    assert raised.value.category == "mailbox_list_failed"



def test_fetch_accepts_body_before_uid_and_internaldate(monkeypatch):
    """RFC 3501 allows any FETCH item order; imaplib may leave UID after the literal."""

    class BodyFirst(ScriptedServer):
        def _reply_fetch(self, socket, requested):
            raw = self.messages[requested]
            socket.queue(b"* 1 FETCH (BODY[] {%d}\r\n" % len(raw))
            socket.queue(raw)
            socket.queue(
                b' UID %d INTERNALDATE "03-Dec-2026 10:00:00 +1100")\r\n' % requested
            )

    server = BodyFirst(messages={101: RAW})
    mailbox = open_selected(monkeypatch, server)
    assert mailbox.fetch([101]) == [
        FetchedMessage(101, "03-Dec-2026 10:00:00 +1100", RAW)
    ]


def test_invalid_internaldate_is_response_invalid(monkeypatch):
    class BadDate(ScriptedServer):
        def _reply_fetch(self, socket, requested):
            socket.queue(b'* 1 FETCH (UID 101 INTERNALDATE "bad\xff" BODY[] {3}' + b"\r\n")
            socket.queue(b"raw)" + b"\r\n")

    server = BadDate(messages={101: RAW})
    mailbox = open_selected(monkeypatch, server)
    with pytest.raises(MailboxError) as raised:
        mailbox.fetch([101])
    assert raised.value.category == "response_invalid"


def test_close_sends_logout_and_survives_a_dead_connection(monkeypatch, caplog):
    server = ScriptedServer(messages={101: RAW})
    mailbox = open_selected(monkeypatch, server)
    mailbox.close()
    assert "LOGOUT" in server.commands
    assert mailbox._client is None

    dead = ScriptedServer(messages={101: RAW}, close_after={"EXAMINE"})
    dying = open_selected(monkeypatch, dead)
    with caplog.at_level(logging.DEBUG, logger="pipeline.mailbox"):
        dying.close()
    assert [record.getMessage() for record in caplog.records] == ["logout failed: abort"]
