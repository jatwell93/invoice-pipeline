"""The read-only IMAP boundary: verified TLS, EXAMINE plus BODY.PEEK only.

Server text never leaves this module: every failure becomes a MailboxError
carrying a safe category, raised with no exception context, so no subject,
sender or server message can reach a log.
"""

import imaplib
import logging
import re
import ssl
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from imaplib import IMAP4_SSL
from typing import Protocol

LOGGER = logging.getLogger(__name__)

FETCH_ITEMS = "(UID INTERNALDATE BODY.PEEK[])"
FETCH_BATCH = 1

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_LIST_LINE = re.compile(
    rb'\((?P<flags>[^)]*)\)\s+(?:"[^"]*"|NIL)\s+(?P<name>"(?:[^"\\]|\\.)*"|.*)',
    re.DOTALL,
)
_ALL_FLAG = b"\\all"
_UID_TOKEN = re.compile(rb"UID (\d+)")
_INTERNALDATE = re.compile(rb'INTERNALDATE "([^"]+)"')


class MailboxError(Exception):
    def __init__(self, category: str) -> None:
        super().__init__(category)
        self.category = category


@dataclass(frozen=True)
class FetchedMessage:
    uid: int
    internal_date: str | None
    raw: bytes


class Mailbox(Protocol):
    def select(self) -> int: ...
    def search_since(self, since: date) -> list[int]: ...
    def search_from(self, uid: int) -> list[int]: ...
    def uid_exists(self, uid: int) -> bool: ...
    def fetch(self, uids: Sequence[int]) -> list[FetchedMessage]: ...
    def close(self) -> None: ...


def imap_date(value: date) -> str:
    """IMAP date from an explicit English month table, never strftime %b."""
    return f"{value.day:02d}-{_MONTHS[value.month - 1]}-{value.year:04d}"


def quote_mailbox(name: str) -> bytes:
    escaped = name.replace("\\", "\\\\").replace('"', '\\"')
    return b'"' + escaped.encode("ascii") + b'"'


def _mailbox_name(name: bytes, *, quoted: bool) -> str:
    """Decode a server-sent LIST name to the folder's real text.

    quoted marks a name that arrived as an IMAP quoted string, whose
    boundary quotes are syntax and whose \\ and \" escapes are undone.
    A literal or bare name is the folder's exact bytes: quotes at its
    edges are part of the name, never syntax."""
    if quoted:
        body = name[1:-1]
        decoded = bytearray()
        index = 0
        while index < len(body):
            byte = body[index]
            if byte == 0x5C and index + 1 < len(body) and body[index + 1] in (0x22, 0x5C):
                decoded.append(body[index + 1])
                index += 2
            else:
                decoded.append(byte)
                index += 1
        name = bytes(decoded)
    try:
        text = name.decode("ascii")
    except UnicodeDecodeError:
        raise MailboxError("response_invalid") from None
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in text):
        raise MailboxError("response_invalid") from None
    return text


def _select_argument(name: str) -> str:
    """One quoted argument that every supported imaplib sends unchanged.

    Python 3.12's select() concatenates the mailbox argument verbatim, and
    newer imaplib's _astring() explicitly leaves an already-quoted argument
    unquoted for backward compatibility - so quote_mailbox output is the
    single safe representation on both.
    """
    return quote_mailbox(name).decode("ascii")


def _connect_category(exc: BaseException) -> str:
    if isinstance(exc, ssl.SSLError):
        return "tls_failed"
    if isinstance(exc, TimeoutError):
        return "connect_timeout"
    return "connect_failed"


def _login_category(exc: BaseException) -> str:
    if isinstance(exc, imaplib.IMAP4.abort):
        return "connect_failed"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, OSError):
        return "connection_lost"
    return "auth_failed"


def _command_category(exc: BaseException, category: str) -> str:
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, (imaplib.IMAP4.abort, OSError)):
        return "connection_lost"
    return category


class ImapMailbox:
    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        *,
        folder: str | None = None,
        port: int = 993,
        timeout: float = 60.0,
    ) -> None:
        if folder is not None and not folder.isascii():
            raise ValueError("folder_must_be_ascii")
        if folder is not None and any(ord(char) < 0x20 or ord(char) == 0x7F for char in folder):
            raise ValueError("folder_control_characters")
        self._host = host
        self._username = username
        self._password = password
        self._folder = folder
        self._port = port
        self._timeout = timeout
        self._client: imaplib.IMAP4 | None = None
        self.selected_folder: str | None = None

    @property
    def account(self) -> str:
        return self._username.casefold()

    @property
    def _session(self) -> imaplib.IMAP4:
        if self._client is None or self.selected_folder is None:
            raise MailboxError("mailbox_not_selected") from None
        return self._client

    def select(self) -> int:
        client = self._connect()
        self._login(client)
        name = self._resolve_folder(client)
        self._examine(client, name)
        uidvalidity = self._uidvalidity(client)
        self.selected_folder = name
        return uidvalidity

    def search_since(self, since: date) -> list[int]:
        return self._search(("SINCE", imap_date(since)))

    def search_from(self, uid: int) -> list[int]:
        return self._search(("UID", f"{uid}:*"))

    def uid_exists(self, uid: int) -> bool:
        return bool(self._search(("UID", f"{uid}:{uid}")))

    def fetch(self, uids: Sequence[int]) -> list[FetchedMessage]:
        client = self._session
        results: list[FetchedMessage] = []
        for uid in sorted(set(uids)):
            results.extend(self._fetch_one(client, uid))
        return results

    def close(self) -> None:
        client, self._client = self._client, None
        self.selected_folder = None
        if client is None:
            return
        try:
            client.logout()
        except (imaplib.IMAP4.error, OSError) as exc:
            LOGGER.debug("logout failed: %s", type(exc).__name__)

    def _connect(self) -> imaplib.IMAP4:
        if self._client is not None:
            return self._client
        context = ssl.create_default_context()
        try:
            client = IMAP4_SSL(self._host, self._port, ssl_context=context, timeout=self._timeout)
        except (ssl.SSLError, TimeoutError, imaplib.IMAP4.error, OSError) as exc:
            raise MailboxError(_connect_category(exc)) from None
        self._client = client
        return client

    def _login(self, client: imaplib.IMAP4) -> None:
        try:
            client.login(self._username, self._password)
        except (imaplib.IMAP4.error, TimeoutError, OSError) as exc:
            raise MailboxError(_login_category(exc)) from None

    def _resolve_folder(self, client: imaplib.IMAP4) -> str:
        if self._folder is not None:
            return self._folder
        try:
            typ, lines = client.list()
        except TimeoutError:
            raise MailboxError("timeout") from None
        except (imaplib.IMAP4.error, OSError):
            raise MailboxError("mailbox_list_failed") from None
        if typ != "OK":
            raise MailboxError("mailbox_list_failed") from None
        candidates: list[tuple[bytes, bool]] = []
        for item in lines or []:
            if isinstance(item, tuple):
                head, literal = item[0], item[1]
            else:
                head, literal = item, None
            if not isinstance(head, bytes):
                continue
            match = _LIST_LINE.match(head)
            if match is None or _ALL_FLAG not in match.group("flags").lower().split():
                continue
            if isinstance(literal, bytes):
                candidates.append((literal, False))
            else:
                name = match.group("name")
                candidates.append((name, name[:1] == b'"'))
        if len(candidates) != 1:
            raise MailboxError("mailbox_not_found") from None
        raw, quoted = candidates[0]
        return _mailbox_name(raw, quoted=quoted)

    def _examine(self, client: imaplib.IMAP4, name: str) -> None:
        try:
            typ, _ = client.select(_select_argument(name), readonly=True)
        except (imaplib.IMAP4.error, TimeoutError, OSError) as exc:
            raise MailboxError(_command_category(exc, "mailbox_select_failed")) from None
        if typ != "OK":
            raise MailboxError("mailbox_select_failed") from None

    def _uidvalidity(self, client: imaplib.IMAP4) -> int:
        _, dat = client.response("UIDVALIDITY")
        value = dat[-1] if dat else None
        if not isinstance(value, (bytes, bytearray)):
            raise MailboxError("response_invalid") from None
        try:
            return int(value)
        except ValueError:
            raise MailboxError("response_invalid") from None

    def _search(self, criteria: tuple[str, str]) -> list[int]:
        client = self._session
        try:
            typ, dat = client.uid("SEARCH", *criteria)
        except (imaplib.IMAP4.error, TimeoutError, OSError) as exc:
            raise MailboxError(_command_category(exc, "search_failed")) from None
        if typ != "OK":
            raise MailboxError("search_failed") from None
        payload = dat[-1] if dat else None
        if not payload:
            return []
        try:
            return sorted(int(token) for token in payload.split())
        except ValueError:
            raise MailboxError("response_invalid") from None

    def _fetch_one(self, client: imaplib.IMAP4, uid: int) -> list[FetchedMessage]:
        try:
            typ, dat = client.uid("FETCH", str(uid), FETCH_ITEMS)
        except (imaplib.IMAP4.error, TimeoutError, OSError) as exc:
            raise MailboxError(_command_category(exc, "fetch_failed")) from None
        if typ != "OK":
            raise MailboxError("fetch_failed") from None
        messages: list[FetchedMessage] = []
        items = list(dat or [])
        index = 0
        while index < len(items):
            item = items[index]
            index += 1
            if not isinstance(item, tuple) or len(item) < 2:
                continue
            line, raw = item[0], item[1]
            # Absorb trailing FETCH metadata that imaplib leaves after a mid-response
            # literal when BODY[] precedes UID/INTERNALDATE (RFC 3501 item order).
            while index < len(items) and isinstance(items[index], (bytes, bytearray)):
                line = bytes(line) + bytes(items[index])
                index += 1
            match = _UID_TOKEN.search(line)
            if match is None:
                raise MailboxError("response_invalid") from None
            found = int(match.group(1))
            if found != uid or any(message.uid == found for message in messages):
                raise MailboxError("response_invalid") from None
            internal = _INTERNALDATE.search(line)
            try:
                internal_date = internal.group(1).decode("ascii") if internal else None
            except UnicodeDecodeError:
                raise MailboxError("response_invalid") from None
            messages.append(FetchedMessage(found, internal_date, raw))
        return messages
