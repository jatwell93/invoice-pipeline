"""A scripted in-memory IMAP transport that exercises the real imaplib.

ScriptedIMAP4 swaps imaplib's socket for a queue, so the genuine command
and response parser runs offline against a deterministic script.  No
socket is ever created and no network is reachable.
"""

import imaplib

from pipeline import mailbox

CRLF = b"\r\n"
GREETING = b"* OK [CAPABILITY IMAP4rev1 AUTH=PLAIN] ready" + CRLF
CAPABILITY_LINE = b"* CAPABILITY IMAP4rev1 AUTH=PLAIN" + CRLF
LOGIN_OK = b" OK [CAPABILITY IMAP4rev1 AUTH=PLAIN] LOGIN completed" + CRLF
DEFAULT_LIST_LINES = [b'(\\HasNoChildren \\All) "/" "[Gmail]/All Mail"']
INTERNALDATE = b"03-Dec-2026 10:00:00 +1100"


def _word(value):
    return value.encode("ascii") if isinstance(value, str) else bytes(value)


class ScriptedSocket:
    """The client side of the script: a queue the server writes into."""

    def __init__(self, server):
        self._server = server
        self._out = bytearray()
        self._pending = bytearray()
        self._closed = False

    def queue(self, data):
        self._out += data

    def recv(self, size):
        if self._out:
            chunk = bytes(self._out[:size])
            del self._out[:size]
            return chunk
        if self._closed:
            return b""
        raise AssertionError(
            "scripted IMAP script is incomplete: client waits on an empty queue"
        )

    def makefile(self, mode="rb"):
        if mode != "rb":
            raise ValueError(f"scripted socket only supports 'rb', not {mode!r}")
        return ScriptedFile(self)

    def sendall(self, data):
        if self._closed:
            raise ConnectionResetError("scripted socket is closed")
        self._pending += data
        while True:
            end = self._pending.find(CRLF)
            if end == -1:
                return
            line = bytes(self._pending[:end])
            del self._pending[: end + 2]
            self._server._serve(self, line)

    def shutdown(self, how=None):
        pass

    def close(self):
        self._closed = True

    def settimeout(self, value):
        pass

    def gettimeout(self):
        return None


class ScriptedFile:
    """A makefile('rb') view over the same queue (Python 3.12 reads there)."""

    def __init__(self, socket):
        self._socket = socket

    def read(self, size):
        parts = []
        while size > 0:
            chunk = self._socket.recv(size)
            if not chunk:
                break
            parts.append(chunk)
            size -= len(chunk)
        return b"".join(parts)

    def readline(self, size=-1):
        out = self._socket._out
        if not out:
            return self._socket.recv(1)
        end = out.find(b"\n")
        end = (end if end != -1 else len(out) - 1) + 1
        if size is not None and size >= 0:
            end = min(end, size)
        return self._socket.recv(end)

    def close(self):
        pass


class ScriptedServer:
    """Answers every client line from a fixed script and records the wire."""

    def __init__(
        self,
        uidvalidity=7,
        messages=None,
        list_lines=None,
        greeting=GREETING,
        *,
        reject=None,
        close_after=None,
    ):
        self.uidvalidity = uidvalidity
        self.messages = dict(messages) if messages else {}
        self.list_lines = list(DEFAULT_LIST_LINES) if list_lines is None else list(list_lines)
        self.greeting = greeting
        self.reject = {_word(key): bytes(value) for key, value in (reject or {}).items()}
        self.close_after = frozenset(_word(word) for word in (close_after or ()))
        self.commands = []

    def _serve(self, socket, line):
        tag, _, rest = line.partition(b" ")
        command = rest.decode("ascii")
        self.commands.append(command)
        keys = self._command_keys(command)
        for key in keys:
            if key in self.reject:
                socket.queue(tag + b" " + self.reject[key] + CRLF)
                return
        self._reply(socket, tag, command)
        if any(key in self.close_after for key in keys):
            socket.close()

    @staticmethod
    def _command_keys(command):
        words = command.split(" ")
        keys = [_word(words[0])]
        if words[0] == "UID" and len(words) > 1:
            keys.append(_word(words[1]))
            keys.append(_word("UID " + words[1]))
        return keys

    def _reply(self, socket, tag, command):
        word = command.split(" ", 1)[0]
        if word == "CAPABILITY":
            socket.queue(CAPABILITY_LINE + tag + b" OK CAPABILITY completed" + CRLF)
        elif word == "LOGIN":
            socket.queue(tag + LOGIN_OK)
        elif word == "LIST":
            self._reply_list(socket)
            socket.queue(tag + b" OK LIST completed" + CRLF)
        elif word == "EXAMINE":
            self._reply_examine(socket)
            socket.queue(tag + b" OK [READ-ONLY] EXAMINE completed" + CRLF)
        elif word == "UID":
            self._reply_uid(socket, tag, command)
        elif word == "LOGOUT":
            socket.queue(b"* BYE scripted server logging out" + CRLF)
            socket.queue(tag + b" OK LOGOUT completed" + CRLF)
        else:
            socket.queue(tag + b" BAD scripted server cannot do this" + CRLF)

    def _reply_list(self, socket):
        for entry in self.list_lines:
            if isinstance(entry, tuple):
                head, literal = entry
                socket.queue(b"* LIST " + head + b" {%d}\r\n" % len(literal))
                socket.queue(bytes(literal) + CRLF)
            else:
                socket.queue(b"* LIST " + entry + CRLF)

    def _reply_examine(self, socket):
        highest = max(self.messages, default=0)
        socket.queue(b"* %d EXISTS\r\n" % len(self.messages))
        socket.queue(b"* 0 RECENT\r\n")
        socket.queue(b"* FLAGS (\\Answered \\Flagged)\r\n")
        socket.queue(b"* OK [PERMANENTFLAGS ()] read-only\r\n")
        socket.queue(b"* OK [UIDVALIDITY %s]\r\n" % str(self.uidvalidity).encode("ascii"))
        socket.queue(b"* OK [UIDNEXT %d]\r\n" % (highest + 1))
        socket.queue(b"* OK [READ-ONLY] EXAMINE completed\r\n")

    def _reply_uid(self, socket, tag, command):
        words = command.split(" ")
        if len(words) > 1 and words[1] == "SEARCH":
            uids = self._search_uids(words[2:])
            line = b"* SEARCH" + (b" " + b" ".join(b"%d" % uid for uid in uids) if uids else b"")
            socket.queue(line + CRLF)
            socket.queue(tag + b" OK SEARCH completed" + CRLF)
        elif len(words) > 2 and words[1] == "FETCH":
            self._reply_fetch(socket, int(words[2]))
            socket.queue(tag + b" OK FETCH completed" + CRLF)

    def _reply_fetch(self, socket, requested):
        for position, uid in enumerate(sorted(self.messages), start=1):
            if uid != requested:
                continue
            raw = self.messages[uid]
            head = b"* %d FETCH (UID %d INTERNALDATE \"%s\" BODY[] {%d}" % (
                position,
                uid,
                INTERNALDATE,
                len(raw),
            )
            socket.queue(head + CRLF)
            socket.queue(raw)
            socket.queue(b")" + CRLF)

    def _search_uids(self, criteria):
        if not criteria:
            return []
        if criteria[0] == "SINCE":
            return sorted(self.messages)
        if criteria[0] == "UID" and len(criteria) > 1:
            start, _, bound = criteria[1].partition(":")
            if not start.isdigit():
                return []
            begin = int(start)
            if bound == "*":
                matches = [uid for uid in sorted(self.messages) if uid >= begin]
                if not matches and self.messages:
                    return [max(self.messages)]
                return matches
            if bound.isdigit():
                return [uid for uid in sorted(self.messages) if begin <= uid <= int(bound)]
        return []


class ScriptedIMAP4(imaplib.IMAP4):
    """The real imaplib.IMAP4 running over a ScriptedSocket."""

    def __init__(self, host, port, timeout, *, server):
        self.server = server
        imaplib.IMAP4.__init__(self, host, port, timeout)

    def _create_socket(self, timeout):
        sock = ScriptedSocket(self.server)
        sock.queue(self.server.greeting)
        return sock


def connect_mailbox(monkeypatch, server, **mailbox_kwargs):
    """Patch pipeline.mailbox.IMAP4_SSL and return an ImapMailbox over the script."""

    def factory(host, port, *, ssl_context, timeout):
        return ScriptedIMAP4(host, port, timeout, server=server)

    monkeypatch.setattr(mailbox, "IMAP4_SSL", factory)
    return mailbox.ImapMailbox(
        "imap.example.invalid",
        "user@example.invalid",
        "secret-pass",
        **mailbox_kwargs,
    )
