"""hub HTTP 的请求体边界（issue #19「Hub HTTP」）。

* 请求体的长度只认一个合法的 ``Content-Length``；负数、非数字、互相矛盾的多个
  值、``Transfer-Encoding`` 都在读任何字节之前拒掉；
* 响应发出时请求体还没读完（401 / 404 / 409 / 413 …）就不再复用这条连接：
  剩下的字节不是下一个请求；
* 读请求体、写响应都有「停顿」时限：一直没有进度才算失败，慢但有进度的上传
  不受影响；失败的上传不留半截文件，也不占着上传名额。

全部用原始 socket 发请求：要控制的正是分帧和收发节奏。
"""

from __future__ import annotations

import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from calltable import hub as hub_module
from calltable.hub import Hub, HubServer
from tests.helpers import make_config

TOKEN = "bounds-token"
#: 测试里的停顿时限（秒）。
STALL = 0.6


def _response_count(data: bytes) -> int:
    return data.count(b"HTTP/1.1 ")


class _Exchange:
    """一条原始连接：发字节、读到对端关闭（或超时）为止。"""

    def __init__(self, port: int, timeout: float = 8.0,
                 receive_buffer: int | None = None):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if receive_buffer:
            # 连接之前设：接收窗口固定成这么小，不随系统自动调大。
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF,
                                 receive_buffer)
        self.sock.settimeout(timeout)
        self.sock.connect(("127.0.0.1", port))

    def send(self, data: bytes) -> None:
        self.sock.sendall(data)

    def read_until_closed(self) -> tuple[bytes, bool]:
        """返回 (收到的全部字节, 对端是否关闭了连接)。"""
        chunks: list[bytes] = []
        closed = False
        try:
            while True:
                block = self.sock.recv(65536)
                if not block:
                    closed = True
                    break
                chunks.append(block)
        except (socket.timeout, TimeoutError):
            pass
        except OSError:
            closed = True
        return b"".join(chunks), closed

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class HttpBoundsCase(unittest.TestCase):
    stall = STALL

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = make_config(
            self.root, hosts={"h1": {"slots": {"light": 4}}}, token=TOKEN,
            io_stall_seconds=self.stall)
        self.hub = Hub(self.config)
        self.addCleanup(self.hub.store.close)
        self.addCleanup(self.hub.close)
        # 关连接前等对端把请求体发完的那一小段：测试里不用等满 1 秒。
        patcher = mock.patch.object(hub_module, "LINGER_PAUSE", 0.2)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.server = HubServer(("127.0.0.1", 0), hub_module.Handler)
        self.server.hub = self.hub
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def exchange(self, timeout: float = 8.0,
                 receive_buffer: int | None = None) -> _Exchange:
        conn = _Exchange(self.port, timeout, receive_buffer)
        self.addCleanup(conn.close)
        return conn

    def head(self, method: str, path: str, *, length: object | None = None,
             auth: bool = True, extra: tuple[str, ...] = ()) -> bytes:
        lines = [f"{method} {path} HTTP/1.1", "Host: hub.test"]
        if auth:
            lines.append(f"Authorization: Bearer {TOKEN}")
        if length is not None:
            lines.append(f"Content-Length: {length}")
        lines.extend(extra)
        return ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")

    def job(self) -> dict:
        return self.hub.store.create_job(project="demo", host="h1", slot="light",
                                         locks=[], cmd=["true"], timeout=60)

    @staticmethod
    def status_of(data: bytes) -> int:
        return int(data.split(b" ", 2)[1])

    @staticmethod
    def body_of(data: bytes) -> dict:
        return json.loads(data.split(b"\r\n\r\n", 1)[1] or b"{}")


#: 藏在请求体里的第二个请求：连接被错误复用时，服务端会把它当真并回一个 200。
SMUGGLED = b"GET /api/health HTTP/1.1\r\nHost: hub.test\r\n\r\n"


class UnreadBodyTests(HttpBoundsCase):
    """响应发出时请求体没读完：关连接，不把剩下的字节当成下一个请求。"""

    def _one_response_then_closed(self, request: bytes, expected_status: int):
        conn = self.exchange()
        conn.send(request)
        data, closed = conn.read_until_closed()
        self.assertEqual(_response_count(data), 1,
                         f"the request body was parsed as a second request:\n"
                         f"{data[:600]!r}")
        self.assertEqual(self.status_of(data), expected_status)
        self.assertTrue(closed, "the connection must not be reused")
        self.assertIn(b"connection: close", data.lower())
        return data

    def test_unauthorized_request_with_a_body(self):
        self._one_response_then_closed(
            self.head("POST", "/api/jobs", length=len(SMUGGLED), auth=False)
            + SMUGGLED, 401)

    def test_unknown_route_with_a_body(self):
        self._one_response_then_closed(
            self.head("POST", "/api/nope", length=len(SMUGGLED)) + SMUGGLED, 404)

    def test_log_chunk_for_an_unknown_job(self):
        self._one_response_then_closed(
            self.head("POST", "/api/jobs/job-missing/logs", length=len(SMUGGLED))
            + SMUGGLED, 404)

    def test_bundle_part_at_the_wrong_offset(self):
        upload = "0" * 32
        data = self._one_response_then_closed(
            self.head("POST", f"/api/projects/demo/bundle/part?upload_id={upload}"
                              f"&offset=4096", length=len(SMUGGLED)) + SMUGGLED,
            409)
        self.assertEqual(self.body_of(data)["received"], 0)

    def test_get_with_a_body(self):
        self._one_response_then_closed(
            self.head("GET", "/api/health", length=len(SMUGGLED)) + SMUGGLED, 200)

    def test_unparsable_request_target_with_a_body(self):
        # 请求目标本身解析不了（urlparse 抛 ValueError）时请求体长度还没校验：
        # 这个 400 / 500 发出去之后连接同样不能复用。
        for method, status in (("POST", 400), ("GET", 500)):
            with self.subTest(method=method):
                self._one_response_then_closed(
                    self.head(method, "http://[bad", length=len(SMUGGLED))
                    + SMUGGLED, status)

    def test_http_0_9_request_still_gets_its_answer(self):
        # 没有版本号的请求行（HTTP/0.9）没有头：长度校验不能因此炸掉。
        conn = self.exchange()
        conn.send(b"GET /api/health\r\n\r\n")
        data, closed = conn.read_until_closed()
        self.assertIn(b'"ok": true', data)
        self.assertTrue(closed)

    def test_consumed_bodies_keep_the_connection_alive(self):
        # 读完请求体的路由照旧复用连接：两个请求、两个响应，都在同一条连接上。
        body = json.dumps({"host": "h1", "worker": "w1", "running": []}).encode()
        conn = self.exchange(timeout=1.5)
        conn.send(self.head("POST", "/api/hosts/heartbeat", length=len(body))
                  + body + self.head("GET", "/api/health"))
        data, _ = conn.read_until_closed()
        self.assertEqual(_response_count(data), 2, data[:600])
        self.assertNotIn(b"connection: close", data.lower())

    def test_routes_that_ignore_their_body_still_consume_it(self):
        # cancel / 排队心跳不看请求体，但客户端会发一个 `{}`：要读掉它，后面的
        # 请求才不会被这两个字节带歪。
        job = self.job()
        for path in (f"/api/jobs/{job['id']}/heartbeat",
                     f"/api/jobs/{job['id']}/cancel"):
            with self.subTest(path=path):
                conn = self.exchange(timeout=1.5)
                conn.send(self.head("POST", path, length=2) + b"{}"
                          + self.head("GET", "/api/health"))
                data, _ = conn.read_until_closed()
                self.assertEqual(_response_count(data), 2, data[:600])
                statuses = [int(part.split(b" ", 1)[0])
                            for part in data.split(b"HTTP/1.1 ")[1:]]
                self.assertEqual(statuses, [200, 200])
                self.assertNotIn(b"connection: close", data.lower())


class LingerTests(HttpBoundsCase):
    """请求体很大、服务端又提前拒绝时，客户端仍然读得到那个响应。"""

    def test_rejection_of_a_large_upload_still_reaches_the_client(self):
        # 直接关掉一条还有未读数据的连接会回 RST：客户端还在发请求体，连 404 /
        # 409 都读不到。分块上传靠 409 里的 received 续传，这个响应不能丢。
        body = b"z" * (2 * 1024 * 1024)
        upload = "3" * 32
        cases = (
            ("/api/jobs/job-missing/artifacts", 404),
            (f"/api/projects/demo/bundle/part?upload_id={upload}&offset=7", 409),
        )
        for path, status in cases:
            with self.subTest(path=path):
                conn = self.exchange()
                # 头和请求体一次发出：服务端等「还在路上的字节」只等很短一会儿。
                conn.send(self.head("POST", path, length=len(body),
                                    extra=("X-Calltable-Path: out/a.bin",))
                          + body)
                data, closed = conn.read_until_closed()
                self.assertEqual(_response_count(data), 1, data[:400])
                self.assertEqual(self.status_of(data), status)
                self.assertTrue(closed)

    def test_lingering_is_bounded_when_the_client_keeps_the_connection_open(self):
        # 声明了一个很大的请求体却不发：读掉多少、等多久都有上限，线程不会挂住。
        conn = self.exchange(timeout=hub_module.LINGER_SECONDS + 6)
        started = time.monotonic()
        conn.send(self.head("POST", "/api/nope", length=10 ** 9))
        data, closed = conn.read_until_closed()
        self.assertEqual(self.status_of(data), 404)
        self.assertTrue(closed)
        self.assertLess(time.monotonic() - started, hub_module.LINGER_SECONDS + 3)

    def test_lingering_stops_at_its_time_budget_while_data_keeps_coming(self):
        # 对端一直慢慢发：到了总时限照样关，不陪它读完。
        with mock.patch.object(hub_module, "LINGER_SECONDS", 0.6):
            conn = self.exchange(timeout=8)
            conn.send(self.head("POST", "/api/nope", length=10 ** 9))
            started = time.monotonic()
            closed_after = None
            try:
                while time.monotonic() - started < 6:
                    conn.send(b"y" * 1024)
                    time.sleep(0.05)
            except OSError:
                closed_after = time.monotonic() - started
        self.assertIsNotNone(closed_after, "the hub kept reading the body")
        self.assertLess(closed_after, 5)


class FramingTests(HttpBoundsCase):
    """请求体长度的校验：读任何字节之前就拒掉，并关连接。"""

    def _rejected(self, request: bytes, expected_status: int) -> dict:
        conn = self.exchange(timeout=4.0)
        started = time.monotonic()
        conn.send(request)
        data, closed = conn.read_until_closed()
        self.assertTrue(data, "no response: the hub is still waiting for a body")
        self.assertEqual(_response_count(data), 1, data[:600])
        self.assertEqual(self.status_of(data), expected_status)
        self.assertTrue(closed, "the connection must not be reused")
        self.assertLess(time.monotonic() - started, 4.0 - 0.5,
                        "the hub waited for a body instead of refusing at once")
        return self.body_of(data)

    def test_negative_content_length(self):
        payload = self._rejected(
            self.head("POST", "/api/hosts/heartbeat", length=-1) + b"{}", 400)
        self.assertIn("Content-Length", payload["error"])

    def test_non_numeric_content_length(self):
        for value in ("abc", "12abc", "+5", "0x10", "1.0", ""):
            with self.subTest(value=value):
                self._rejected(
                    self.head("POST", "/api/hosts/heartbeat", length=value)
                    + b"{}", 400)

    def test_conflicting_content_lengths(self):
        self._rejected(
            self.head("POST", "/api/hosts/heartbeat", length=2,
                      extra=("Content-Length: 40",)) + b"{}" + SMUGGLED, 400)

    def test_transfer_encoding_is_refused(self):
        chunked = b"2\r\n{}\r\n0\r\n\r\n"
        payload = self._rejected(
            self.head("POST", "/api/hosts/heartbeat",
                      extra=("Transfer-Encoding: chunked",)) + chunked, 411)
        self.assertIn("Content-Length", payload["error"])

    def test_oversized_bodies_are_refused_before_any_byte_is_read(self):
        job = self.job()
        upload = "1" * 32
        cases = (
            ("/api/hosts/heartbeat", hub_module.MAX_JSON + 1),
            # 这条路由自己有一层 `except ValueError -> 400`：413 不能被它吞掉。
            ("/api/jobs", hub_module.MAX_JSON + 1),
            ("/api/exec/jobs/job-x/finish", hub_module.MAX_JSON + 1),
            ("/api/projects/demo/bundle", hub_module.MAX_BUNDLE + 1),
            (f"/api/projects/demo/bundle/part?upload_id={upload}&offset=0",
             hub_module.MAX_BUNDLE + 1),
            (f"/api/jobs/{job['id']}/logs", hub_module.MAX_ARTIFACT + 1),
        )
        for path, length in cases:
            with self.subTest(path=path):
                # 只发头，不发请求体：服务端不能等它。
                self._rejected(self.head("POST", path, length=length), 413)
        self._rejected(
            self.head("POST", f"/api/jobs/{job['id']}/artifacts",
                      length=hub_module.MAX_ARTIFACT + 1,
                      extra=("X-Calltable-Path: out/a.bin",)), 413)


class StallTests(HttpBoundsCase):
    """读请求体停顿超过时限：408、关连接、放掉上传名额、不留半截文件。"""

    def _bundle_files(self) -> list[str]:
        return sorted(path.name for path in self.hub.bundles.iterdir())

    def test_stalled_upload_is_cut_off_and_leaves_nothing_behind(self):
        conn = self.exchange(timeout=30)
        started = time.monotonic()
        conn.send(self.head("POST", "/api/projects/demo/bundle", length=4096)
                  + b"x" * 100)                     # 之后一个字节都不发
        data, closed = conn.read_until_closed()
        elapsed = time.monotonic() - started
        self.assertTrue(data, "the hub never gave up on the stalled upload")
        self.assertEqual(self.status_of(data), 408)
        self.assertTrue(closed)
        self.assertGreaterEqual(elapsed, STALL * 0.8)
        self.assertIn("stalled", self.body_of(data)["error"])
        self.assertEqual(self._bundle_files(), [])
        # 上传名额放掉了：占满名额数量的停顿上传之后，新的上传不用排队。
        self.assertTrue(all(self.hub.upload_slots.acquire(blocking=False)
                            for _ in range(hub_module.UPLOAD_SLOTS)))
        for _ in range(hub_module.UPLOAD_SLOTS):
            self.hub.upload_slots.release()

    def test_upload_cut_short_by_the_client_leaves_no_partial_bundle(self):
        conn = self.exchange()
        conn.send(self.head("POST", "/api/projects/demo/bundle", length=4096)
                  + b"x" * 100)
        conn.sock.shutdown(socket.SHUT_WR)          # 客户端中途断开写端
        data, _ = conn.read_until_closed()
        self.assertEqual(self.status_of(data), 400)
        self.assertIn("incomplete", self.body_of(data)["error"])
        self.assertEqual(self._bundle_files(), [])

    def test_stalled_bundle_part_can_be_resumed(self):
        # 分块上传：停顿的那一块被掐断，已经收到的字节留着，客户端按 offset 续传。
        upload = "2" * 32
        path = f"/api/projects/demo/bundle/part?upload_id={upload}"
        conn = self.exchange(timeout=30)
        conn.send(self.head("POST", path + "&offset=0", length=4096) + b"a" * 100)
        data, closed = conn.read_until_closed()
        self.assertEqual(self.status_of(data), 408)
        self.assertTrue(closed)
        retry = self.exchange()
        rest = b"b" * 50
        retry.send(self.head("POST", path + "&offset=100", length=len(rest),
                             extra=("Connection: close",)) + rest)
        data, _ = retry.read_until_closed()
        self.assertEqual(self.status_of(data), 200, data[:400])
        self.assertEqual(self.body_of(data)["received"], 150)

    def test_idle_connection_is_dropped_quietly(self):
        # 连上不发请求：到点关掉，不占线程；这不是错误，日志里不刷栈。
        with mock.patch.object(self.server, "handle_error") as crashed:
            conn = self.exchange(timeout=30)
            data, closed = conn.read_until_closed()
            time.sleep(0.1)
        self.assertEqual(data, b"")
        self.assertTrue(closed)
        crashed.assert_not_called()


class SlowTransferTests(HttpBoundsCase):
    """时限按停顿算，不是按总时长：慢但一直有进度的上传不算失败。"""

    #: 时限 2 秒、每 0.25 秒送一小块：单次间隔离时限有 8 倍余量（机器忙时不误判），
    #: 总时长 3 秒仍然超过时限。
    stall = 2.0

    def test_slow_but_progressing_upload_is_not_a_failure(self):
        job = self.job()
        pieces = [bytes([65 + index]) * 64 for index in range(12)]
        conn = self.exchange(timeout=60)
        conn.send(self.head("POST", f"/api/jobs/{job['id']}/artifacts",
                            length=sum(map(len, pieces)),
                            extra=("X-Calltable-Path: out/slow.bin",
                                   "Connection: close")))
        started = time.monotonic()
        for piece in pieces:
            time.sleep(0.25)
            conn.send(piece)
        data, _ = conn.read_until_closed()
        self.assertGreater(time.monotonic() - started, self.stall)
        self.assertEqual(self.status_of(data), 200, data[:400])
        self.assertEqual(self.body_of(data)["size"], 64 * 12)
        stored = self.hub.store.artifact(job["id"], "out/slow.bin")
        self.assertEqual(Path(stored["stored"]).read_bytes(), b"".join(pieces))


class WriteStallTests(HttpBoundsCase):
    """对端不收响应：写停顿超过时限就放弃这条连接，不把处理线程挂住。"""

    def test_a_peer_that_stops_reading_is_dropped(self):
        job = self.job()
        total = 24 * 1024 * 1024                    # 远大于两端的 socket 缓冲
        block = b"z" * (1024 * 1024)
        for _ in range(total // len(block)):
            self.hub.store.append_log(job["id"], block)
        # 接收缓冲固定成 64 KiB：响应很快把两端的缓冲填满，写就停住了。
        conn = self.exchange(timeout=30, receive_buffer=64 * 1024)
        conn.send(self.head("GET", f"/api/jobs/{job['id']}/logs"))
        time.sleep(STALL * 5)                       # 一个字节都不读
        data, closed = conn.read_until_closed()
        self.assertTrue(closed)
        body = data.split(b"\r\n\r\n", 1)[1]
        self.assertLess(len(body), total,
                        "the hub kept the response going for a peer that had "
                        "stopped reading")
        # 处理线程已经放手：hub 照常服务别的请求。
        other = self.exchange()
        other.send(self.head("GET", "/api/health", extra=("Connection: close",)))
        self.assertEqual(self.status_of(other.read_until_closed()[0]), 200)


class StallDisabledTests(HttpBoundsCase):
    """``io_stall_seconds: 0`` 关掉时限（旧行为）。"""

    stall = 0

    def test_zero_disables_the_stall_limit(self):
        conn = self.exchange(timeout=1.5)
        conn.send(self.head("POST", "/api/projects/demo/bundle", length=4096)
                  + b"x" * 100)
        data, closed = conn.read_until_closed()
        self.assertEqual(data, b"")
        self.assertFalse(closed)


class StallConfigTests(unittest.TestCase):
    def test_a_bad_stall_setting_fails_when_the_hub_starts(self):
        # 不能等到每来一条连接才在处理线程里报错。
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            config = make_config(Path(tmp), io_stall_seconds="2m")
            with self.assertRaises(ValueError):
                Hub(config)

    def test_default_and_floor(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            self.assertEqual(make_config(Path(tmp)).io_stall_seconds, 120.0)
            self.assertEqual(
                make_config(Path(tmp), io_stall_seconds=-5).io_stall_seconds, 0.0)


class ResponseWriteTests(unittest.TestCase):
    """响应体按 WRITE_BLOCK 切块交给 socket（写超时按一次 sendall 计，块要小）。"""

    def test_large_bodies_are_written_in_bounded_pieces(self):
        handler = hub_module.Handler.__new__(hub_module.Handler)
        pieces: list[int] = []
        handler.wfile = mock.Mock()
        handler.wfile.write.side_effect = lambda data: pieces.append(len(data))
        payload = b"x" * (hub_module.WRITE_BLOCK * 3 + 17)
        handler._write(payload)
        self.assertEqual(sum(pieces), len(payload))
        self.assertEqual(max(pieces), hub_module.WRITE_BLOCK)
        self.assertEqual(len(pieces), 4)


if __name__ == "__main__":
    unittest.main()
