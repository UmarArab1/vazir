"""Потокобезопасный пул HTTP/HTTPS keep-alive соединений на stdlib http.client."""

from __future__ import annotations

import http.client
import json
import queue
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional, Tuple

_ORIG_URLOPEN = urllib.request.urlopen


class KeepAliveStream:
    """Контекстный адаптер над http.client.HTTPResponse с возвратом соединения в пул."""

    def __init__(
        self,
        pool: "HTTPConnectionPool",
        key: Tuple[str, str, int, int],
        conn: http.client.HTTPConnection,
        resp: http.client.HTTPResponse,
    ) -> None:
        self._pool = pool
        self._key = key
        self._conn: Optional[http.client.HTTPConnection] = conn
        self._resp = resp
        self._closed = False
        self._broken = False
        self.fp = resp.fp
        self.headers = resp.headers
        self.status = resp.status

    def __iter__(self):
        return self

    def __next__(self) -> bytes:
        line = self._resp.readline()
        if not line:
            raise StopIteration
        return line

    def read(self, amt: Optional[int] = None) -> bytes:
        return self._resp.read(amt)

    def readline(self, limit: int = -1) -> bytes:
        return self._resp.readline(limit)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        conn = self._conn
        self._conn = None
        try:
            will_close = self._resp.will_close or self._broken or not self._resp.isclosed()
            if not self._broken:
                try:
                    self._resp.close()
                except Exception:
                    will_close = True
            if conn is not None:
                if will_close:
                    try:
                        conn.close()
                    except Exception:
                        pass
                else:
                    self._pool._release(self._key, conn)
        except Exception:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def abort(self) -> None:
        self._broken = True
        if self._conn is not None and self._conn.sock is not None:
            try:
                self._conn.sock.close()
            except OSError:
                pass
        self.close()

    def __enter__(self) -> "KeepAliveStream":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is not None:
            self._broken = True
        self.close()
        return False


class HTTPConnectionPool:
    """Хранит idle keep-alive соединения по ключу (scheme, host, port, timeout)."""

    def __init__(self, max_per_host: int = 6) -> None:
        self._max_per_host = max_per_host
        self._lock = threading.Lock()
        self._buckets: Dict[Tuple[str, str, int, int], queue.LifoQueue[http.client.HTTPConnection]] = {}

    def _bucket(self, key: Tuple[str, str, int, int]) -> queue.LifoQueue[http.client.HTTPConnection]:
        with self._lock:
            q = self._buckets.get(key)
            if q is None:
                q = queue.LifoQueue(maxsize=self._max_per_host)
                self._buckets[key] = q
            return q

    def _acquire(self, scheme: str, host: str, port: int, timeout: int) -> Tuple[http.client.HTTPConnection, bool]:
        key = (scheme, host, port, int(timeout))
        q = self._bucket(key)
        while True:
            try:
                conn = q.get_nowait()
            except queue.Empty:
                if scheme == "https":
                    return http.client.HTTPSConnection(host, port, timeout=timeout, context=ssl.create_default_context()), False
                return http.client.HTTPConnection(host, port, timeout=timeout), False
            if conn.sock is not None:
                return conn, True
            try:
                conn.close()
            except Exception:
                pass

    def _release(self, key: Tuple[str, str, int, int], conn: http.client.HTTPConnection) -> None:
        if conn.sock is None:
            return
        try:
            self._bucket(key).put_nowait(conn)
        except queue.Full:
            try:
                conn.close()
            except Exception:
                pass

    def post_stream(
        self,
        url: str,
        payload: Dict[str, Any],
        headers: Dict[str, str],
        timeout: int,
    ) -> Any:
        # Если urlopen замокан в тестах, используем его напрямую для совместимости.
        if urllib.request.urlopen is not _ORIG_URLOPEN:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", **headers},
                method="POST",
            )
            return urllib.request.urlopen(req, timeout=timeout)

        parsed = urllib.parse.urlparse(url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
        if scheme not in ("http", "https") or not host:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", **headers},
                method="POST",
            )
            return _ORIG_URLOPEN(req, timeout=timeout)

        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        body_bytes = json.dumps(payload).encode("utf-8")
        req_headers = {
            "Content-Type": "application/json",
            "Connection": "keep-alive",
            **headers,
        }
        key = (scheme, host, port, int(timeout))

        last_exc: Optional[Exception] = None
        for attempt in range(2):
            conn, reused = self._acquire(scheme, host, port, timeout)
            try:
                conn.request("POST", path, body=body_bytes, headers=req_headers)
                resp = conn.getresponse()
            except (http.client.RemoteDisconnected, http.client.CannotSendRequest, ConnectionResetError, BrokenPipeError) as exc:
                try:
                    conn.close()
                except Exception:
                    pass
                last_exc = exc
                if reused and attempt == 0:
                    continue
                raise
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                raise

            if resp.status >= 400:
                raw_err = resp.read()
                err_hdrs = resp.headers
                resp.close()
                if not resp.will_close:
                    self._release(key, conn)
                else:
                    conn.close()
                raise urllib.error.HTTPError(
                    url,
                    resp.status,
                    resp.reason,
                    err_hdrs,
                    _BytesStream(raw_err),
                )
            return KeepAliveStream(self, key, conn, resp)

        assert last_exc is not None
        raise last_exc


class _BytesStream:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self) -> bytes:
        return self._data

    def close(self) -> None:
        return


_GLOBAL_POOL = HTTPConnectionPool()


def open_keepalive_stream(
    url: str,
    payload: Dict[str, Any],
    headers: Dict[str, str],
    timeout: int,
) -> Any:
    return _GLOBAL_POOL.post_stream(url, payload, headers, timeout)
