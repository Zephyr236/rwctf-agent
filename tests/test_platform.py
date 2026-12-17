import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from arena.platform.access import load_access_file, proxy_env_from_access
from arena.platform.arena import ArenaPlatformClient
from arena.platform.base import (
    ChallengeMeta,
    FileEntry,
    PlatformError,
    PlatformHTTPError,
    SubmitResult,
)
from arena.platform.proxy import PlatformProxyServer, SubmitProxyClient

TOKEN = "test-platform-token"


class FakePlatform:
    def __init__(self) -> None:
        self.fail_next = 0
        self.requests: list[tuple[str, str, dict]] = []
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.base_url = ""

    def start(self) -> "FakePlatform":
        platform = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _auth(self) -> bool:
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    return False
                return self.headers.get("BENCHMARK_TOKEN") == TOKEN

            def _send(self, status: int, body: bytes, content_type: str = "application/json") -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                parsed = urlparse(self.path)
                path = parsed.path.removeprefix("/openapi/v1")
                query = parse_qs(parsed.query)
                platform.requests.append(("GET", path, query))
                if not self._auth():
                    self._send(401, b'{"code":"invalid_token","message":"bad token"}')
                    return
                if platform.fail_next > 0:
                    platform.fail_next -= 1
                    self._send(503, b'{"message":"busy"}')
                    return
                if path == "/challenges":
                    payload = [
                        {
                            "unique_code": "c-online",
                            "title": "Online Challenge",
                            "description": "web challenge",
                            "category": "web",
                            "tags": ["online", "web"],
                            "points": 1000,
                            "flag_count": 1,
                            "correct_flag_count": 0,
                            "is_completed": False,
                            "container_addr": ["10.0.0.1:80"],
                            "container_status": "running",
                            "data_plane": True,
                            "attachments": ["a.txt", "b.txt"],
                        },
                        {
                            "unique_code": "c-offline",
                            "title": "Offline Challenge",
                            "description": "crypto",
                            "category": "crypto",
                            "points": 500.0,
                            "container_addr": [],
                            "container_status": "none",
                            "is_completed": True,
                            "correct_flag_count": 1,
                            "flag_count": 1,
                        },
                    ]
                    self._send(200, json.dumps(payload).encode())
                    return
                if path == "/challenges/files":
                    if query.get("path"):
                        name = query["path"][0]
                        data = b"abc" if name == "b.txt" else b"wrong-size"
                        self._send(200, data, "application/octet-stream")
                        return
                    payload = {
                        "unique_code": query.get("unique_code", [""])[0],
                        "path": "",
                        "entries": [
                            {"name": "a.txt", "path": "a.txt", "size": 5, "type": "file", "url": "/files/a.txt"},
                            {"name": "b.txt", "path": "b.txt", "size": 3, "type": "file"},
                            {"name": "big.txt", "path": "big.txt", "size": 123, "type": "file"},
                        ],
                    }
                    self._send(200, json.dumps(payload).encode())
                    return
                if path == "/files/a.txt":
                    self._send(200, b"hello", "application/octet-stream")
                    return
                if path == "/text":
                    self._send(200, b"plain text", "text/plain")
                    return
                if path == "/badjson":
                    self._send(200, b"{not json", "application/json")
                    return
                self._send(404, b'{"code":"not_found","message":"unknown"}')
                return

            def do_POST(self):
                parsed = urlparse(self.path)
                path = parsed.path.removeprefix("/openapi/v1")
                query = parse_qs(parsed.query)
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode() or "{}") if length else {}
                platform.requests.append(("POST", path, query or {"body": body}))
                if not self._auth():
                    self._send(401, b'{"code":"invalid_token","message":"bad token"}')
                    return
                if platform.fail_next > 0:
                    platform.fail_next -= 1
                    self._send(503, b'{"message":"busy"}')
                    return
                if path == "/challenges/start":
                    self._send(
                        200,
                        json.dumps(
                            {
                                "unique_code": query.get("unique_code", [""])[0],
                                "container_addr": ["10.0.0.1:80"],
                                "container_status": "running",
                            }
                        ).encode(),
                    )
                    return
                if path == "/challenges/close":
                    self._send(
                        200, json.dumps({"unique_code": query.get("unique_code", [""])[0], "closed": True}).encode()
                    )
                    return
                if path == "/challenges/submit":
                    if body.get("flag") == "good":
                        payload = {
                            "correct": True,
                            "is_completed": True,
                            "correct_flag_count": 1,
                            "total_flag_count": 1,
                            "awarded": 1000,
                            "verdict": "accepted",
                            "message": "ok",
                        }
                    else:
                        payload = {"correct": False, "message": "wrong flag"}
                    self._send(200, json.dumps(payload).encode())
                    return
                self._send(404, b'{"code":"not_found","message":"unknown"}')

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        return self

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)


@pytest.fixture()
def fake_platform():
    platform = FakePlatform().start()
    yield platform
    platform.stop()


def make_client(base_url: str, sleeps: list[float] | None = None) -> ArenaPlatformClient:
    recorded = sleeps if sleeps is not None else []

    def fake_sleep(seconds: float) -> None:
        recorded.append(seconds)

    return ArenaPlatformClient(base_url, TOKEN, max_retries=2, backoff_s=0.1, sleep=fake_sleep)


def test_list_challenges_parsing(fake_platform: FakePlatform) -> None:
    client = make_client(fake_platform.base_url + "/openapi/v1")
    challenges = client.list_challenges()
    assert [item.code for item in challenges] == ["c-online", "c-offline"]
    online, offline = challenges
    assert online.online is True
    assert online.title == "Online Challenge"
    assert online.container_addr == ("10.0.0.1:80",)
    assert online.attachments == ("a.txt", "b.txt")
    assert online.points == 1000
    assert offline.online is False
    assert offline.is_completed is True
    assert online.to_public_dict()["code"] == "c-online"
    assert client.challenge_completed("c-offline") is True
    assert client.challenge_completed("c-online") is False
    assert client.challenge_completed("missing") is False


def test_files_and_download(fake_platform: FakePlatform) -> None:
    client = make_client(fake_platform.base_url + "/openapi/v1")
    entries = client.list_files("c-online")
    assert [entry.name for entry in entries] == ["a.txt", "b.txt", "big.txt"]
    assert client.download_file("c-online", entries[0]) == b"hello"
    assert client.download_file("c-online", entries[1]) == b"abc"
    with pytest.raises(PlatformError, match="size mismatch"):
        client.download_file("c-online", entries[2])


def test_start_close_submit(fake_platform: FakePlatform) -> None:
    client = make_client(fake_platform.base_url + "/openapi/v1")
    started = client.start_env("c-online")
    assert started["container_status"] == "running"
    closed = client.close_env("c-online")
    assert closed["closed"] is True
    good = client.submit_flag("c-online", "good")
    assert good.correct and good.is_completed
    assert good.to_dict()["awarded"] == 1000.0
    bad = client.submit_flag("c-online", "bad")
    assert not bad.correct and bad.message == "wrong flag"
    start_calls = [r for r in fake_platform.requests if r[1] == "/challenges/start"]
    assert start_calls[0][2]["unique_code"] == ["c-online"]
    assert "wait" in start_calls[0][2]


def test_retry_on_503(fake_platform: FakePlatform) -> None:
    client = make_client(fake_platform.base_url + "/openapi/v1")
    fake_platform.fail_next = 2
    started = client.start_env("c-online")
    assert started["unique_code"] == "c-online"


def test_http_error_mapping(fake_platform: FakePlatform) -> None:
    client = make_client(fake_platform.base_url + "/openapi/v1")
    with pytest.raises(PlatformHTTPError) as info:
        client._request("GET", "/missing")
    assert info.value.status == 404
    bad = ArenaPlatformClient(fake_platform.base_url + "/openapi/v1", "wrong", max_retries=0)
    with pytest.raises(PlatformHTTPError) as info:
        bad.list_challenges()
    assert info.value.status == 401


def test_unexpected_payloads(fake_platform: FakePlatform) -> None:
    client = make_client(fake_platform.base_url + "/openapi/v1")
    with pytest.raises(PlatformError):
        client._request("GET", "/text")
    with pytest.raises(PlatformError):
        client._request("GET", "/badjson")


def test_network_error() -> None:
    sleeps: list[float] = []
    client = make_client("http://127.0.0.1:1", sleeps)
    with pytest.raises(PlatformError):
        client.list_challenges()
    assert len(sleeps) == 2


def test_models_validation_and_edge_cases() -> None:
    meta = ChallengeMeta.from_payload(
        {
            "unique_code": "x",
            "title": "T",
            "container_addr": [{"addr": "1.2.3.4:5"}, {"address": 123}, {"endpoint": ""}, "6.7.8.9:10", 123],
            "tags": "online,web",
            "data_plane": True,
            "total_score": "250.5",
            "flag_count": "2",
            "attachments": "a,b",
        }
    )
    assert meta.online is True
    assert meta.container_addr == ("1.2.3.4:5", "6.7.8.9:10")
    defaults = ChallengeMeta(code="c", title="t")
    assert defaults.online is False and defaults.is_completed is False and defaults.raw == {}
    assert meta.tags == ("online", "web")
    assert meta.points == 250.5
    assert meta.flag_count == 2
    assert meta.attachments == ("a", "b")
    data_plane_meta = ChallengeMeta.from_payload(
        {"unique_code": "y", "container_addr": ["1.1.1.1:1"], "data_plane": True}
    )
    assert data_plane_meta.online is True
    assert ChallengeMeta.from_payload({"unique_code": "z", "data_plane": True}).online is True
    with pytest.raises(PlatformError):
        ChallengeMeta.from_payload({"title": "no code"})
    entry = FileEntry.from_payload({"name": "f.txt", "size": "bad"})
    assert entry.path == "f.txt" and entry.size == -1
    with pytest.raises(PlatformError):
        FileEntry.from_payload({})
    result = SubmitResult.from_payload({"correct": 1})
    assert result.correct is True and result.total_flag_count == 0


def test_access_helpers(tmp_path: Path) -> None:
    access = {
        "socks5Endpoint": "1.2.3.4:1080",
        "socks5Username": "user name",
        "socks5Password": "p@ss",
    }
    env = proxy_env_from_access(access)
    assert env["ALL_PROXY"] == "socks5h://user%20name:p%40ss@1.2.3.4:1080"
    assert env["NO_PROXY"] == "127.0.0.1,localhost"
    assert proxy_env_from_access({}) == {}
    assert proxy_env_from_access({"socks5Endpoint": "1.2.3.4:1080"})["HTTP_PROXY"] == "socks5h://1.2.3.4:1080"
    path = tmp_path / "access.json"
    path.write_text(json.dumps(access), encoding="utf-8")
    assert load_access_file(path)["socks5Endpoint"] == "1.2.3.4:1080"
    bad = tmp_path / "bad.json"
    bad.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError):
        load_access_file(bad)
    with pytest.raises(ValueError):
        load_access_file(tmp_path / "missing.json")
    bad.write_text("{oops", encoding="utf-8")
    with pytest.raises(ValueError):
        load_access_file(bad)


def test_platform_proxy_and_submit_client() -> None:
    class StubPlatform:
        def __init__(self) -> None:
            self.submits: list[tuple[str, str]] = []
            self.starts: list[str] = []
            self.fail_not_started = False
            self.fail_hard = False
            self.completed: set[str] = set()

        def submit_flag(self, code: str, flag: str) -> SubmitResult:
            self.submits.append((code, flag))
            if self.fail_hard:
                raise PlatformError("boom")
            if self.fail_not_started:
                raise PlatformHTTPError(409, '{"code":"challenge_not_started"}')
            self.completed.add(code)
            return SubmitResult(correct=True, message="ok", is_completed=True, correct_flag_count=1, total_flag_count=1)

        def start_env(self, code: str) -> dict:
            self.starts.append(code)
            self.fail_not_started = False
            return {"unique_code": code, "container_status": "available"}

        def challenge_completed(self, code: str) -> bool:
            return code in self.completed

        def list_challenges(self) -> list[ChallengeMeta]:
            return [
                ChallengeMeta.from_payload({"unique_code": "c1", "title": "C1", "data_plane": True}),
                ChallengeMeta.from_payload({"unique_code": "c2", "title": "C2"}),
            ]

    stub = StubPlatform()
    events: list[tuple[str, dict]] = []
    proxy = PlatformProxyServer(stub, on_event=lambda name, payload: events.append((name, payload)))
    url = proxy.start()
    try:
        client = SubmitProxyClient(url)
        result = client.submit_flag("c1", "flag{x}")
        assert result.correct is True and result.is_completed is True
        assert stub.starts == []
        assert client.challenge_completed("c1") is True
        assert client.challenge_completed("c2") is False
        assert any(name == "submit" for name, _ in events)
        assert not any(name == "env_start_by_solver" for name, _ in events)
        with urllib.request.urlopen(url + "/health", timeout=5) as response:
            assert json.loads(response.read())["status"] == "ok"
        with pytest.raises(urllib.error.HTTPError) as info:
            urllib.request.urlopen(url + "/nope", timeout=5)
        assert info.value.code == 404
        start_req = urllib.request.Request(
            url + "/start", data=b'{"challenge":"c1"}', headers={"Content-Type": "application/json"}, method="POST"
        )
        with pytest.raises(urllib.error.HTTPError) as info:
            urllib.request.urlopen(start_req, timeout=5)
        assert info.value.code == 404
        # 离线题（c2）遇到 not_started：代理补一次 start 后重试成功。
        stub.fail_not_started = True
        result = client.submit_flag("c2", "flag{x}")
        assert result.correct is True
        assert stub.starts == ["c2"]
        stub.fail_not_started = False
        assert stub.starts == ["c2"]
        # 在线题（c1）不自动 start：环境只由 Dispatcher 控制。
        stub.fail_not_started = True
        with pytest.raises(PlatformHTTPError) as info:
            client.submit_flag("c1", "flag{x}")
        assert info.value.status == 502
        assert stub.starts == ["c2"]
        stub.fail_not_started = False
        stub.fail_hard = True
        with pytest.raises(PlatformHTTPError) as info:
            client.submit_flag("c1", "flag{y}")
        assert info.value.status == 502
    finally:
        proxy.stop()


def test_platform_proxy_completion_fallback_without_checker() -> None:
    class ListOnlyPlatform:
        def list_challenges(self) -> list[ChallengeMeta]:
            return [
                ChallengeMeta.from_payload({"unique_code": "c1", "title": "C1", "is_completed": True}),
                ChallengeMeta.from_payload({"unique_code": "c2", "title": "C2", "is_completed": False}),
            ]

    proxy = PlatformProxyServer(ListOnlyPlatform())
    url = proxy.start()
    try:
        client = SubmitProxyClient(url)
        assert client.challenge_completed("c1") is True
        assert client.challenge_completed("c2") is False
        assert client.challenge_completed("missing") is False
    finally:
        proxy.stop()


def test_platform_proxy_target_info_endpoint() -> None:
    class TargetPlatform:
        def list_challenges(self) -> list[ChallengeMeta]:
            return [
                ChallengeMeta.from_payload(
                    {
                        "unique_code": "c1",
                        "title": "C1",
                        "data_plane": True,
                        "container_addr": ["10.0.0.9:80"],
                        "container_status": "available",
                    }
                )
            ]

    proxy = PlatformProxyServer(TargetPlatform())
    url = proxy.start()
    try:
        client = SubmitProxyClient(url)
        info = client.target_info("c1")
        assert info["container_addr"] == ["10.0.0.9:80"]
        assert info["container_status"] == "available" and info["online"] is True
        missing = client.target_info("missing")
        assert missing["container_addr"] == [] and missing["is_completed"] is False
    finally:
        proxy.stop()


def test_download_file_external_url_does_not_send_platform_token(fake_platform: FakePlatform) -> None:
    seen: list[dict] = []

    class ExternalFileServer:
        def __init__(self) -> None:
            class Handler(BaseHTTPRequestHandler):
                def log_message(self, fmt, *args):
                    return

                def do_GET(self):
                    seen.append(dict(self.headers))
                    body = b"hello"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
            self.thread.start()
            self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

        def stop(self) -> None:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=5)

    external = ExternalFileServer()
    try:
        client = make_client(fake_platform.base_url + "/openapi/v1")
        entry = FileEntry(name="ext", path="ext", size=5, type="file", url=external.url + "/file")
        assert client.download_file("c-online", entry) == b"hello"
        assert "Authorization" not in seen[0] and "BENCHMARK_TOKEN" not in seen[0]
    finally:
        external.stop()


def test_download_file_same_host_scheme_mismatch_uses_api_path(fake_platform: FakePlatform) -> None:
    base = fake_platform.base_url
    https_base = "https" + base[len("http") :]
    client = make_client(https_base + "/openapi/v1")
    # 平台可能返回 http 的同主机 URL（API base 为 https）：不能明文请求，应改走 base_url 下的 API 路径。
    host_port = base.split("//", 1)[1]
    legacy_url = "http" + "://" + host_port + "/openapi/v1/files/a.txt"
    entry = FileEntry(name="a.txt", path="a.txt", size=5, type="file", url=legacy_url)
    calls: list[tuple] = []

    def fake_request(method: str, path: str, **kwargs):
        calls.append((method, path, kwargs))
        return b"hello"

    client._request = fake_request  # type: ignore[method-assign]
    assert client.download_file("c-online", entry) == b"hello"
    assert calls and calls[0][1] == "/challenges/files"
    assert calls[0][2]["params"]["path"] == "a.txt"
