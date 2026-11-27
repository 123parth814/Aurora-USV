"""Minimal MJPEG-over-HTTP reader with hard socket timeouts (no requests dependency)."""
import http.client
import ssl
from urllib.parse import urlparse

import cv2
import numpy as np

SOI, EOI = b"\xff\xd8", b"\xff\xd9"
MAX_BUFFER = 8 * 1024 * 1024


class MjpegError(Exception):
    pass


class MjpegReader:
    def __init__(self, url: str, timeout: float = 5.0):
        self.url = url
        self.timeout = timeout
        self._conn = None
        self._buf = bytearray()

    def open(self):
        u = urlparse(self.url)
        cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        kw = {"timeout": self.timeout}
        if u.scheme == "https":
            kw["context"] = ssl.create_default_context()
        self._conn = cls(u.hostname, u.port or (443 if u.scheme == "https" else 80), **kw)
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        try:
            self._conn.request("GET", path, headers={"User-Agent": "Aurora-USV", "Connection": "close"})
            self._resp = self._conn.getresponse()
        except Exception as e:
            self.close()
            raise MjpegError(f"Cannot reach {u.hostname}:{u.port or 80} ({e.__class__.__name__}: {e})")
        if self._resp.status != 200:
            code = self._resp.status
            self.close()
            raise MjpegError(f"Stream server answered HTTP {code}")
        self._buf = bytearray()

    def read_frame(self):
        """Return next decoded BGR frame. Raises MjpegError on timeout/EOF."""
        while True:
            a = self._buf.find(SOI)
            if a >= 0:
                b = self._buf.find(EOI, a + 2)
                if b >= 0:
                    jpg = bytes(self._buf[a:b + 2])
                    del self._buf[:b + 2]
                    img = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
                    if img is not None:
                        return img
                    continue
            elif len(self._buf) > 65536:
                del self._buf[:-2]
            if len(self._buf) > MAX_BUFFER:
                self._buf.clear()
            try:
                chunk = self._resp.read1(65536)
            except Exception as e:
                raise MjpegError(f"Stream read failed ({e.__class__.__name__}: {e})")
            if not chunk:
                raise MjpegError("Stream ended (server closed connection)")
            self._buf += chunk

    def close(self):
        c, self._conn = self._conn, None
        if c is not None:
            try:
                c.close()
            except Exception:
                pass
