"""A tiny SMTP server for tests, so the real SmtpMailer talks to a real socket.

It speaks just enough SMTP for smtplib: EHLO, AUTH PLAIN/LOGIN, MAIL, RCPT, DATA,
RSET, NOOP and QUIT. Every accepted message is kept in `messages`.

`plan` scripts the next conversations, one entry per *message attempt*:
    "ok"        accept it (also what is used when the plan is empty)
    "rcpt550"   refuse the recipient with a permanent error
    "data451"   a temporary error after the message body was sent
    "busy421"   close the connection straight away with "421 try again later"
"""

import base64
import socketserver
import threading
from email import message_from_bytes, policy

USER = "mailer-user"
PASSWORD = "mailer-password"


class _Handler(socketserver.StreamRequestHandler):
    def reply(self, line: str) -> None:
        self.wfile.write((line + "\r\n").encode())
        self.wfile.flush()

    def handle(self) -> None:
        server: SmtpServer = self.server  # type: ignore[assignment]
        server.connections += 1
        step = server.next_step()
        if step == "busy421":
            self.reply("421 Service busy, try again later")
            return
        self.reply("220 test.local ESMTP ready")
        authenticated = False
        recipients: list[str] = []
        sender = ""
        while True:
            raw = self.rfile.readline()
            if not raw:
                return
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            command = line.split(" ", 1)[0].upper()
            if command in ("EHLO", "HELO"):
                self.wfile.write(b"250-test.local\r\n250-AUTH PLAIN LOGIN\r\n250 8BITMIME\r\n")
                self.wfile.flush()
            elif command == "AUTH":
                authenticated = self._auth(line)
            elif command == "MAIL":
                if not authenticated:
                    self.reply("530 Authentication required")
                    continue
                sender, recipients = line.partition(":")[2].strip(), []
                self.reply("250 OK")
            elif command == "RCPT":
                if step == "rcpt550":
                    self.reply("550 5.1.1 Mailbox does not exist")
                    continue
                recipients.append(line.partition(":")[2].strip())
                self.reply("250 OK")
            elif command == "DATA":
                self.reply("354 End data with <CR><LF>.<CR><LF>")
                body = self._read_data()
                if step == "data451":
                    self.reply("451 4.3.0 Temporary local problem, try again later")
                    continue
                server.messages.append(message_from_bytes(body, policy=policy.default))
                server.envelopes.append((sender, list(recipients)))
                self.reply("250 OK queued")
            elif command == "RSET":
                recipients = []
                self.reply("250 OK")
            elif command == "NOOP":
                self.reply("250 OK")
            elif command == "QUIT":
                self.reply("221 Bye")
                return
            else:
                self.reply("502 Command not implemented")

    def _auth(self, line: str) -> bool:
        parts = line.split()
        method = parts[1].upper() if len(parts) > 1 else ""
        if method == "PLAIN":
            blob = parts[2] if len(parts) > 2 else self._ask("")
            _, user, password = base64.b64decode(blob).decode().split("\0")
        elif method == "LOGIN":
            user = base64.b64decode(self._ask("VXNlcm5hbWU6")).decode()
            password = base64.b64decode(self._ask("UGFzc3dvcmQ6")).decode()
        else:
            self.reply("504 Unrecognized authentication type")
            return False
        if (user, password) == (USER, PASSWORD):
            self.reply("235 2.7.0 Authentication successful")
            return True
        self.reply("535 5.7.8 Authentication credentials invalid")
        return False

    def _ask(self, prompt: str) -> str:
        self.reply("334 " + prompt)
        return self.rfile.readline().decode().strip()

    def _read_data(self) -> bytes:
        lines = []
        while True:
            line = self.rfile.readline()
            if line in (b".\r\n", b".\n", b""):
                break
            lines.append(line[1:] if line.startswith(b"..") else line)  # undo dot-stuffing
        return b"".join(lines)


class SmtpServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.messages: list = []
        self.envelopes: list[tuple[str, list[str]]] = []
        self.plan: list[str] = []
        self.connections = 0
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return self.server_address[1]

    def next_step(self) -> str:
        with self._lock:
            return self.plan.pop(0) if self.plan else "ok"

    def start(self) -> "SmtpServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self.shutdown()
        self.server_close()
