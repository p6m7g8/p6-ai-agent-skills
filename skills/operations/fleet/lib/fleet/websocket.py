"""A small WebSocket client (RFC 6455), enough for Slack Socket Mode. TLS is required and verified."""
import base64
import hashlib
import os
import socket
import ssl
import struct
from urllib.parse import urlsplit

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
LIMIT = 1_000_000


class Closed(OSError):
    """The other side closed the connection."""


class WebSocket:
    def __init__(self, sock):
        self.sock, self.file = sock, sock.makefile("rb")

    @classmethod
    def connect(cls, url, timeout=60):
        to = urlsplit(url)
        if to.scheme != "wss":
            raise ValueError("only wss:// is allowed")
        raw = socket.create_connection((to.hostname, to.port or 443), timeout)
        ws = cls(ssl.create_default_context().wrap_socket(raw, server_hostname=to.hostname))
        ws.handshake(to.hostname, f"{to.path or '/'}?{to.query}")
        return ws

    def handshake(self, host, path):
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                          f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
        status = self.file.readline(4096)
        headers = {}
        while (line := self.file.readline(4096)).strip():
            name, _, value = line.decode("latin-1").partition(":")
            headers[name.strip().lower()] = value.strip()
        want = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        if b" 101 " not in status or headers.get("sec-websocket-accept") != want:
            raise OSError("the WebSocket handshake failed")

    def _exactly(self, count):
        data = self.file.read(count)
        if data is None or len(data) < count:
            raise Closed("connection lost")
        return data

    def send(self, data: bytes, op=1):
        size = len(data)
        head = bytes([0x80 | op])
        if size < 126:
            head += bytes([0x80 | size])
        elif size < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", size)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", size)
        mask = os.urandom(4)
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def receive(self) -> bytes:
        """The next whole message. Answers pings along the way."""
        message = b""
        while True:
            first, second = self._exactly(2)
            size = second & 127
            if size > 125:
                size = struct.unpack(*((">H", self._exactly(2)) if size == 126 else (">Q", self._exactly(8))))[0]
            if second & 128 or size + len(message) > LIMIT:
                raise OSError("bad WebSocket frame")
            data, op = self._exactly(size), first & 15
            if op == 8:
                raise Closed("closed by the server")
            if op == 9:
                self.send(data, 10)
            elif op in (0, 1, 2):
                message += data
                if first & 128:
                    return message

    def close(self):
        self.file.close()
        self.sock.close()
