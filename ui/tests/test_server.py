"""Step 1/2: HTTP server, static assets, network guard."""
import http.client
import json
import os
import threading

import pytest

from ui.config import Settings
from ui.netguard import is_allowed_host, is_local_client
from ui.server import PortalApp, PortalServer, make_handler, to_json


def serve(app):
    httpd = PortalServer(("127.0.0.1", 0), make_handler(app))
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd


@pytest.fixture
def server(tmp_path):
    s = Settings()
    s.cache_dir = str(tmp_path / "cache")
    httpd = serve(PortalApp(s))
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def get(httpd, path, host=None, method="GET"):
    conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
    headers = {"Host": host} if host else {}
    conn.request(method, path, headers=headers)
    r = conn.getresponse()
    body = r.read()
    conn.close()
    return r, body


def test_index_served_with_security_headers(server):
    r, body = get(server, "/")
    assert r.status == 200
    assert b"Quant Portal" in body
    assert r.getheader("Content-Type").startswith("text/html")
    assert "default-src 'self'" in r.getheader("Content-Security-Policy")
    assert r.getheader("X-Content-Type-Options") == "nosniff"
    assert r.getheader("X-Frame-Options") == "DENY"
    assert int(r.getheader("Content-Length")) == len(body)


def test_static_assets(server):
    for path, ctype in [("/static/app.css", "text/css"), ("/static/app.js", "javascript"),
                        ("/static/img/hero_wide.jpg", "image/jpeg"), ("/static/img/hero_square.webp", "image/webp"), ("/static/img/logo.png", "image/png"),
                        ("/manifest.webmanifest", "manifest+json"), ("/favicon.ico", "image/png")]:
        r, body = get(server, path)
        assert r.status == 200, path
        assert ctype in r.getheader("Content-Type"), path
        assert body


@pytest.mark.parametrize("path", ["/static/../config.py", "/static/..%2Fconfig.py", "/static/img/../../server.py",
                                  "/scan/../main.py", "/scan/secret.txt", "/scan/batch_results.csv",
                                  "/static/.cache/x.png", "/nope"])
def test_traversal_and_unknown_paths_rejected(server, path):
    r, _ = get(server, path)
    assert r.status == 404


def test_health(server):
    r, body = get(server, "/api/health")
    assert r.status == 200
    h = json.loads(body)
    assert h["ok"] is True
    assert h["features"] == {"search": False, "ai": False, "refresh": False, "scans": True, "edge": True,
                             "valuation": False, "tv": False, "popular": False}
    assert r.getheader("Cache-Control") == "no-store"


def test_old_scan_gallery_removed(server):
    """The old chart gallery is gone (its successor, Latest scans, is tested in test_scans.py)."""
    _, body = get(server, "/")
    assert b'id="gallery"' not in body
    for path in ["/api/scan", "/scan/MSFT_valuation.png", "/scan/thumb/MSFT_valuation.png"]:
        assert get(server, path)[0].status == 404, path


def test_search_disabled_without_jobs(server):
    r, _ = get(server, "/api/ticker/MSFT")
    assert r.status == 404


def test_writes_refused(server):
    r, _ = get(server, "/api/health", method="POST")
    assert r.status == 405


def test_foreign_host_header_refused(server):
    r, _ = get(server, "/api/health", host="evil.example.com")
    assert r.status == 403
    r, _ = get(server, "/api/health", host="192.168.1.20:8765")
    assert r.status == 200


def test_head_has_no_body(server):
    r, body = get(server, "/api/health", method="HEAD")
    assert r.status == 200 and body == b""


@pytest.mark.parametrize("ip,ok", [
    ("127.0.0.1", True), ("::1", True), ("192.168.1.7", True), ("10.0.0.3", True), ("172.16.5.5", True),
    ("169.254.1.1", True), ("fe80::1", True), ("fd00::5", True), ("::ffff:192.168.0.2", True),
    ("8.8.8.8", False), ("2001:4860::8888", False), ("0.0.0.0", False), ("garbage", False), ("", False),
    ("0.0.0.1", False), ("240.0.0.1", False), ("198.18.0.1", False), ("192.0.2.1", False),
    ("2001:db8::1", False), ("172.32.0.1", False),
    # Tailscale: 100.64.0.0/10 and its IPv6 ULA; the rest of 100.0.0.0/8 is public internet space
    ("100.85.21.20", True), ("100.64.0.1", True), ("100.127.255.254", True), ("fd7a:115c:a1e0::1", True),
    ("100.63.255.255", False), ("100.128.0.1", False), ("100.0.0.1", False),
])
def test_is_local_client(ip, ok):
    assert is_local_client(ip) is ok


@pytest.mark.parametrize("host,ok", [
    ("localhost:8765", True), ("127.0.0.1:8765", True), ("192.168.1.9", True), ("[::1]:8765", True),
    ("my-desktop:8765", True), ("my-desktop.local", True), ("box.lan:80", True),
    ("evil.example.com", False), ("8.8.8.8", False), ("", False), ("a_b:1", False),
])
def test_is_allowed_host(host, ok):
    assert is_allowed_host(host) is ok


def test_allowed_nets_env(monkeypatch):
    assert not is_local_client("203.0.113.9")
    monkeypatch.setenv("LYNCH_UI_ALLOWED_NETS", "203.0.113.0/24, bogus")
    assert is_local_client("203.0.113.9")
    assert not is_local_client("8.8.8.8")


def test_allow_net_and_host_flags(monkeypatch):
    from ui import netguard
    monkeypatch.setattr(netguard, "_CLI_NETS", [])
    monkeypatch.setattr(netguard, "_CLI_HOSTS", set())
    assert netguard.allow(["203.0.113.0/24,nope", "198.51.100.7"], ["portal.example.org"]) == ["nope"]
    assert is_local_client("203.0.113.5") and is_local_client("198.51.100.7")
    assert is_allowed_host("portal.example.org:8765")
    assert netguard.extra_allowed() == (["203.0.113.0/24", "198.51.100.7/32"], ["portal.example.org"])
    from ui.server import parse_args
    assert parse_args(["--allow-net", "10.8.0.0/24", "--allow-host", "x.example"])[1].allow_net == ["10.8.0.0/24"]


def test_magicdns_names_accepted():
    assert is_allowed_host("myserver.tail1234.ts.net:8765") and is_allowed_host("100.85.21.20:8765")


def test_allowed_hosts_env(monkeypatch):
    monkeypatch.setenv("LYNCH_UI_ALLOWED_HOSTS", "portal.example.org")
    assert is_allowed_host("portal.example.org:8765")


def test_to_json_handles_numpy_and_nan():
    import numpy as np
    out = json.loads(to_json({"a": np.float64(1.5), "b": float("nan"), "c": np.int64(3), "d": (1, 2),
                              "e": np.float32("inf")}))
    assert out == {"a": 1.5, "b": None, "c": 3, "d": [1, 2], "e": None}


def test_to_json_arrays_series_keys_dates():
    import datetime
    import numpy as np
    import pandas as pd
    out = json.loads(to_json({
        "arr": np.array([1.0, np.nan, 3.0]),
        "ser": pd.Series([1.5, np.nan], index=["x", "y"]),
        np.int64(7): "np-key",
        "ts": pd.Timestamp("2026-09-27"),
        "d": datetime.date(2026, 9, 27),
        "nested": [{"v": np.float32(2.5)}],
    }))
    assert out["arr"] == [1.0, None, 3.0]
    assert out["ser"] == {"x": 1.5, "y": None}
    assert out["7"] == "np-key"
    assert out["ts"].startswith("2026-09-27") and out["d"] == "2026-09-27"
    assert out["nested"] == [{"v": 2.5}]


def test_index_names_scripts_and_styles_by_version(server):
    """Cloudflare hands browsers max-age=14400 for .js / .css: the page names the current file of each."""
    import re
    r, body = get(server, "/")
    refs = re.findall(rb'"/static/([A-Za-z0-9_\-]+\.(?:js|css))(\?v=[0-9a-f]+)?"', body)
    assert len(refs) >= 7 and all(v for _, v in refs), refs
    name, v = refs[0]
    assert get(server, f"/static/{name.decode()}{v.decode()}")[0].status == 200
    etag = r.getheader("ETag")
    assert etag and r.getheader("Cache-Control") == "no-cache"
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
    conn.request("GET", "/", headers={"If-None-Match": etag})
    r2 = conn.getresponse()
    assert r2.status == 304 and r2.read() == b""
    conn.close()


def test_etag_revalidation_returns_304(server):
    r, body = get(server, "/static/app.js")
    etag = r.getheader("ETag")
    assert etag and r.getheader("Cache-Control") == "no-cache" and r.getheader("Last-Modified")
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
    conn.request("GET", "/static/app.js", headers={"If-None-Match": etag})
    r2 = conn.getresponse()
    assert r2.status == 304 and r2.read() == b"" and r2.getheader("ETag") == etag
    conn.request("GET", "/static/app.js", headers={"If-None-Match": '"stale"'})
    r3 = conn.getresponse()
    assert r3.status == 200 and r3.read() == body
    conn.close()
    r, _ = get(server, "/static/img/logo.png")
    assert "max-age=86400" in r.getheader("Cache-Control")


def test_uppercase_host_and_absolute_uri(server):
    r, _ = get(server, "/api/health", host="LOCALHOST:8765")
    assert r.status == 200
    port = server.server_address[1]
    r, _ = get(server, f"http://127.0.0.1:{port}/api/health", host="evil.example.com")
    assert r.status in (403, 404)  # never served under a foreign Host


def test_log_line_escapes_control_chars(server, capfd):
    import socket
    with socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=5) as sock:
        sock.sendall(b"GET /\x1b[31mred HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        while sock.recv(4096):
            pass
    err = capfd.readouterr().err
    assert "\x1b" not in err and "\\x1b" in err


def test_default_bind_is_loopback(monkeypatch):
    monkeypatch.delenv("LYNCH_UI_HOST", raising=False)
    monkeypatch.delenv("LYNCH_UI_LAN", raising=False)
    s = Settings()
    assert s.bind_host == "127.0.0.1"
    s.lan = True
    assert s.bind_host == "0.0.0.0"


def test_jpeg_preview_is_small_and_cached(tmp_path):
    import io
    from PIL import Image
    from ui.imaging import jpeg_preview
    src = tmp_path / "AAPL_valuation.png"
    Image.new("RGB", (3000, 1800), "#121212").save(src)
    out = jpeg_preview(str(src), str(tmp_path / "prev"), 900)
    with open(out, "rb") as f:
        body = f.read()
    assert body[:2] == b"\xff\xd8" and Image.open(io.BytesIO(body)).width == 900
    assert jpeg_preview(str(src), str(tmp_path / "prev"), 900) == out  # reused
    assert jpeg_preview(str(tmp_path / "missing.png"), str(tmp_path / "prev"), 900) is None


def test_concurrent_previews_share_one_render(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from PIL import Image
    from ui.imaging import jpeg_preview
    src = tmp_path / "NVDA_valuation.png"
    Image.new("RGB", (3000, 1800), "#5D9CEC").save(src)
    out_dir = tmp_path / "prev"
    with ThreadPoolExecutor(8) as ex:
        paths = list(ex.map(lambda _: jpeg_preview(str(src), str(out_dir), 1100), range(16)))
    assert len(set(paths)) == 1 and paths[0].endswith(".jpg")
    with open(paths[0], "rb") as f:
        assert f.read(2) == b"\xff\xd8"
    assert not [n for n in os.listdir(out_dir) if n.endswith(".part")]


def test_refusal_is_explained_once_in_the_log(server, capfd):
    import ui.server as srv
    srv._REFUSED.clear()
    for _ in range(3):
        assert get(server, "/api/health", host="evil.example.com")[0].status == 403
    err = capfd.readouterr().err
    assert err.count("⛔") == 1 and "--allow-host evil.example.com" in err


def test_connection_reset_is_not_logged_as_a_traceback(capfd):
    from ui.server import PortalServer
    httpd = PortalServer(("127.0.0.1", 0), make_handler(PortalApp(Settings())))
    try:
        try:
            raise ConnectionResetError(54, "Connection reset by peer")
        except ConnectionResetError:
            httpd.handle_error(None, ("100.85.21.20", 5000))
        assert "Traceback" not in capfd.readouterr().err
    finally:
        httpd.server_close()


def test_socket_settings_for_keepalive_latency_and_bursts(server):
    """TCP_NODELAY on every accepted connection, and a listen backlog that absorbs bursts."""
    import socket
    from ui.server import PortalServer
    assert PortalServer.request_queue_size >= 128
    handler = make_handler(PortalApp(Settings()))
    assert handler.disable_nagle_algorithm is True
    seen = []

    class Probe(handler):
        def setup(self):
            super().setup()
            seen.append(self.connection.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY))

    httpd = PortalServer(("127.0.0.1", 0), Probe)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        assert get(httpd, "/api/health")[0].status == 200
        assert seen and seen[0] != 0
    finally:
        httpd.shutdown()
        httpd.server_close()


# ── security audit leftovers ────────────────────────────────────────────────
def fetch(httpd, path, headers):
    conn = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
    conn.request("GET", path, headers=headers)
    r = conn.getresponse()
    body = r.read()
    conn.close()
    return r, body


@pytest.mark.parametrize("site,api_ok", [("cross-site", False), ("same-site", False), ("same-origin", True),
                                         ("none", True), (None, True)])
def test_another_sites_page_cant_call_the_api(server, site, api_ok):
    """A page elsewhere could start lookups / AI overviews from a browser on this machine or the LAN with a blind
    <img src=http://127.0.0.1:8765/api/ticker/X?refresh=1>: the browser's Sec-Fetch-Site gives it away."""
    h = {"Sec-Fetch-Site": site, "Sec-Fetch-Mode": "no-cors"} if site else {}
    r, body = fetch(server, "/api/health", h)
    assert (r.status == 200) is api_ok
    if not api_ok:
        assert r.status == 403 and json.loads(body)["error"] == "cross-site request"
    assert fetch(server, "/", dict(h, **{"Sec-Fetch-Mode": "navigate"}))[0].status == 200  # a link to the portal


def test_stdlib_error_pages_carry_the_security_headers(server):
    import socket
    for req, code in ((b"GARBAGE\r\n\r\n", b"400"), (b"BREW / HTTP/1.1\r\nHost: localhost\r\n\r\n", b"501")):
        c = socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=5)
        c.sendall(req)
        out = b""
        while chunk := c.recv(65536):
            out += chunk
        c.close()
        head, _, body = out.partition(b"\r\n\r\n")
        assert head.startswith(b"HTTP/1.") and b" " + code + b" " in head.split(b"\r\n")[0]
        for h in (b"Content-Security-Policy", b"X-Content-Type-Options: nosniff", b"X-Frame-Options",
                  b"Content-Type: application/json"):
            assert h in head, (req, h)
        assert json.loads(body)["status"] == int(code)


def test_refusal_hint_escapes_the_host_header(tmp_path, capsys):
    import socket
    from ui import server as srv
    s = Settings()
    s.cache_dir = str(tmp_path / "cache")
    httpd = serve(PortalApp(s))
    try:
        srv._REFUSED.clear()
        c = socket.create_connection(("127.0.0.1", httpd.server_address[1]), timeout=5)
        c.sendall(b"GET /api/health HTTP/1.1\r\nHost: x\x1b]0;T\x07\r\n z\r\n\r\n")
        assert b" 403 " in c.recv(65536).split(b"\r\n")[0]
        c.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
    line = [l for l in capsys.readouterr().err.splitlines() if "unexpected Host" in l][0]
    assert not any(ord(ch) < 0x20 or 0x7f <= ord(ch) < 0xa0 for ch in line), line


def test_idle_keep_alive_timeouts_are_not_logged(tmp_path, capsys, monkeypatch):
    """Closing a keep-alive socket after ``timeout`` idle seconds is routine; it used to log a line per connection."""
    import socket
    s = Settings()
    s.cache_dir = str(tmp_path / "cache")
    handler = make_handler(PortalApp(s))
    monkeypatch.setattr(handler, "timeout", 0.2)
    httpd = PortalServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        port = httpd.server_address[1]
        c = socket.create_connection(("127.0.0.1", port), timeout=5)
        c.sendall(f"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
        while c.recv(65536):  # the reply, then the server closes the idle socket
            pass
        c.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
    err = capsys.readouterr().err
    assert '"GET /api/health HTTP/1.1" 200' in err and "timed out" not in err


def test_to_json_survives_a_lone_surrogate():
    """Third-party text (a company name, a post) with a lone surrogate must not break every reply for that ticker."""
    assert json.loads(to_json({"name": "Acme \ud800 Corp"}))["name"].startswith("Acme ")
