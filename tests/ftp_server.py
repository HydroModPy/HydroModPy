"""An FTP server in this process and the credentials file that reaches it.

server = FakeFTPServer(scratch / "ftp_root")
credentials_file(scratch, server.port)
"""

from __future__ import annotations

import socket
import threading
from pathlib import Path


class FakeFTPServer:
    """A minimal FTP server in this process, enough for `ftplib` to push and rename a file."""

    def __init__(self, root: Path):
        self.root = root
        self.received: dict[str, bytes] = {}
        self.refused: list[str] = []  # words of the names the server does not take
        self.control = socket.socket()
        self.control.bind(("127.0.0.1", 0))
        self.control.listen(1)
        self.port = self.control.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        while True:
            conn, _ = self.control.accept()
            self._session(conn)

    def _session(self, conn: socket.socket) -> None:
        conn.sendall(b"220 fake ftp ready\r\n")
        data: socket.socket | None = None
        pending = ""
        buffer = b""
        cwd = "home/uploader"  # the login folder is not the root
        (self.root / cwd).mkdir(parents=True, exist_ok=True)

        def place(argument: str) -> str:
            if argument.startswith("/") or not cwd:
                return argument.lstrip("/")
            return f"{cwd}/{argument}"

        while True:
            chunk = conn.recv(4096)
            if not chunk:
                break
            buffer += chunk
            while b"\r\n" in buffer:
                line, buffer = buffer.split(b"\r\n", 1)
                command, _, argument = line.decode().partition(" ")
                command = command.upper()
                if command == "USER":
                    conn.sendall(b"331 password please\r\n")
                elif command == "PASS":
                    conn.sendall(b"230 logged in\r\n")
                elif command in ("SYST", "TYPE"):
                    conn.sendall(
                        b"215 UNIX Type: L8\r\n" if command == "SYST" else b"200 type set\r\n"
                    )
                elif command == "PWD":
                    conn.sendall(b'257 "/" is the cwd\r\n')
                elif command == "CWD":
                    there = (self.root / place(argument)).is_dir()
                    cwd = place(argument).rstrip("/") if there else cwd
                    conn.sendall(b"250 ok\r\n" if there else b"550 no such folder\r\n")
                elif command == "MKD":
                    (self.root / place(argument)).mkdir(exist_ok=True)
                    conn.sendall(b"257 made\r\n")
                elif command == "PASV":
                    data = socket.socket()
                    data.bind(("127.0.0.1", 0))
                    data.listen(1)
                    port = data.getsockname()[1]
                    conn.sendall(
                        f"227 Entering Passive Mode (127,0,0,1,{port // 256},{port % 256})\r\n".encode()
                    )
                elif command == "STOR":
                    argument = place(argument)
                    refused = any(word in argument for word in self.refused)
                    if refused or not (self.root / argument).parent.is_dir():
                        conn.sendall(b"550 no such folder\r\n")
                        continue
                    conn.sendall(b"150 opening data connection\r\n")
                    transfer, _ = data.accept()
                    payload = b""
                    while True:
                        part = transfer.recv(65536)
                        if not part:
                            break
                        payload += part
                    transfer.close()
                    data.close()
                    data = None
                    (self.root / argument).write_bytes(payload)
                    self.received[argument] = payload
                    conn.sendall(b"226 stored\r\n")
                elif command == "SIZE":
                    path = self.root / place(argument)
                    size = path.stat().st_size if path.is_file() else 0
                    conn.sendall(f"213 {size}\r\n".encode())
                elif command == "RNFR":
                    pending = place(argument)
                    conn.sendall(b"350 ready for RNTO\r\n")
                elif command == "RNTO":
                    argument = place(argument)
                    (self.root / pending).replace(self.root / argument)
                    self.received[argument] = self.received.pop(pending, b"")
                    conn.sendall(b"250 renamed\r\n")
                elif command == "QUIT":
                    conn.sendall(b"221 bye\r\n")
                    conn.close()
                    return
                else:
                    conn.sendall(b"502 not implemented\r\n")
        conn.close()


def credentials_file(scratch: Path, port: int) -> Path:
    """A private credentials file outside the project, one `[[host]]` block for the test server."""
    path = scratch / "credentials.toml"
    path.write_text(
        f'[[host]]\nprefix = "ftp://127.0.0.1:{port}/depot/"\nuser = "uploader"\npassword = "pw"\n',
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path
