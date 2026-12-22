"""--public: served to the internet through a local tunnel (cloudflared) — a few analyses per visitor."""
import datetime as _dt
import http.client
import json
import os
import re
import threading
import time

import pytest

from ui.analysis import TickerAnalyzer
from ui.config import Settings
from ui.jobs import DayStore, JobManager
from ui.server import PortalApp, PortalServer, make_handler, parse_args
from ui.tests import fakes


@pytest.fixture
def settings(tmp_path):
    s = Settings()
    s.cache_dir = str(tmp_path / "cache")
    return s


@pytest.fixture
def gate():
    g = fakes.Gate()
    yield g
    g.release.set()


def serve(settings, gate, public=True, max_per_client=1, **kw):
    settings.public = public
    b = fakes.backends(engine=fakes.AnyEngine, edge=gate.wrap(fakes.EDGE))
    jm = JobManager(settings, analyzer=TickerAnalyzer(settings, backends=b), store=DayStore(), workers=3,
                    deadline=30, max_per_client=max_per_client if public else None, **kw)
    httpd = PortalServer(("127.0.0.1", 0), make_handler(PortalApp(settings, jobs=jm)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, jm


def get(httpd, path, ip=None, host="lynch.example.com"):
    c = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
    headers = {"Host": host}
    if ip is not None:
        headers["CF-Connecting-IP"] = ip
    c.request("GET", path, headers=headers)
    r = c.getresponse()
    body = json.loads(r.read() or b"null")
    c.close()
    return r, body


def stop(httpd, jm):
    httpd.shutdown()
    httpd.server_close()
    jm.shutdown()


# ── flag ────────────────────────────────────────────────────────────────────
def test_public_flags_and_env(monkeypatch):
    s, _ = parse_args(["--public"])
    assert s.public is True and s.host == "127.0.0.1" and s.lan is False and s.stats_bind_host == "0.0.0.0"
    for bad in (["--public", "--lan"], ["--public", "--host", "0.0.0.0"], ["--public", "--host", "192.168.1.5"]):
        with pytest.raises(SystemExit):
            parse_args(bad)
    s, _ = parse_args(["--public", "--stats-host", "100.64.0.1"])
    assert s.stats_bind_host == "100.64.0.1" and s.bind_host == "127.0.0.1"
    monkeypatch.setenv("LYNCH_UI_PUBLIC", "1")
    assert parse_args([])[0].public is True


# ── analyses per visitor ────────────────────────────────────────────────────
def test_one_analysis_at_a_time_per_visitor(settings, gate):
    httpd, jm = serve(settings, gate)
    try:
        r, a = get(httpd, "/api/ticker/MSFT", ip="203.0.113.5")  # public host name is fine
        assert r.status == 200 and a["status"] in ("queued", "running")
        assert r.getheader("Strict-Transport-Security") == "max-age=31536000"  # HSTS behind the tunnel
        assert gate.entered.wait(5)
        r, busy = get(httpd, "/api/ticker/AAPL", ip="203.0.113.5")
        assert r.status == 429 and r.getheader("Retry-After") == "5"
        assert busy["status"] == "busy" and "one analysis at a time per visitor" in busy["error"] and "MSFT" in busy["error"]
        r, other = get(httpd, "/api/ticker/AAPL", ip="198.51.100.7")  # another visitor
        assert r.status == 200 and other["status"] in ("queued", "running")
        r, same = get(httpd, "/api/ticker/MSFT", ip="198.51.100.9")  # joining a running lookup is free
        assert r.status == 200 and same["status"] == "running"
        r, poll = get(httpd, "/api/ticker/MSFT?poll=1", ip="203.0.113.5")  # polls are never limited
        assert r.status == 200
        gate.release.set()
        t0 = time.time()
        while get(httpd, "/api/ticker/MSFT?poll=1", ip="203.0.113.5")[1]["status"] != "done":
            assert time.time() - t0 < 10
            time.sleep(0.02)
        r, nxt = get(httpd, "/api/ticker/NVDA", ip="203.0.113.5")  # free again once it finished
        assert r.status == 200 and nxt["status"] in ("queued", "running", "done")
        r, cached = get(httpd, "/api/ticker/MSFT", ip="203.0.113.5")  # cache hits are never limited
        assert r.status == 200 and cached["cached"] is True
    finally:
        stop(httpd, jm)


def test_four_analyses_per_visitor_by_default(settings, gate):
    assert Settings().visitor_analyses == 4
    httpd, jm = serve(settings, gate, max_per_client=settings.visitor_analyses)
    try:
        for sym in ("MSFT", "AAPL", "KO", "COST"):
            r, a = get(httpd, f"/api/ticker/{sym}", ip="203.0.113.5")
            assert r.status == 200 and a["status"] in ("queued", "running")
        r, busy = get(httpd, "/api/ticker/NVDA", ip="203.0.113.5")
        assert r.status == 429 and busy["reason"] == "visitor_busy"
        assert "4 analyses at a time per visitor" in busy["error"]
        assert all(sym in busy["error"] for sym in ("MSFT", "AAPL", "KO", "COST"))
    finally:
        stop(httpd, jm)


def test_an_ipv6_visitor_is_its_64(settings, gate):
    """One subscriber line holds a whole /64: each of its 2^64 addresses must not count as another visitor."""
    httpd, jm = serve(settings, gate)
    try:
        assert get(httpd, "/api/ticker/MSFT", ip="2001:db8:1:2::1")[0].status == 200
        assert gate.entered.wait(5)
        r, busy = get(httpd, "/api/ticker/AAPL", ip="2001:db8:1:2:ffff:ffff:ffff:fffe")  # same /64
        assert r.status == 429 and busy["reason"] == "visitor_busy"
        r, other = get(httpd, "/api/ticker/AAPL", ip="2001:db8:1:3::1")  # the next /64: another visitor
        assert r.status == 200 and other["status"] in ("queued", "running")
    finally:
        stop(httpd, jm)


def test_visitor_key():
    from ipaddress import ip_address
    from ui.netguard import visitor_key
    assert visitor_key(ip_address("203.0.113.5")) == "203.0.113.5"
    assert visitor_key(ip_address("2001:db8:1:2:aaaa::1")) == visitor_key(ip_address("2001:db8:1:2::ffff")) \
        == "2001:db8:1:2::/64"


def test_missing_or_garbage_cf_ip_falls_back_to_the_tunnel_address(settings, gate):
    httpd, jm = serve(settings, gate)
    try:
        assert get(httpd, "/api/ticker/MSFT", ip=None)[0].status == 200
        assert gate.entered.wait(5)
        for header in (None, "", "not-an-ip", "1.2.3.4, 5.6.7.8", "1.2.3.4 <script>"):
            r, busy = get(httpd, "/api/ticker/AAPL", ip=header)  # same (tunnel) identity → limited
            assert r.status == 429 and busy["status"] == "busy", header
    finally:
        stop(httpd, jm)


def test_without_public_cf_header_is_ignored_and_nothing_is_limited(settings, gate):
    httpd, jm = serve(settings, gate, public=False)
    try:
        assert get(httpd, "/api/ticker/MSFT", ip="203.0.113.5")[0].status == 403  # foreign Host refused
        r, _ = get(httpd, "/api/ticker/MSFT", ip="203.0.113.5", host="localhost")
        assert r.status == 200 and r.getheader("Strict-Transport-Security") is None  # no HSTS without tunnel
        assert gate.entered.wait(5)
        r, b = get(httpd, "/api/ticker/AAPL", ip="203.0.113.5", host="localhost")
        assert r.status == 200 and b["status"] in ("queued", "running")
    finally:
        stop(httpd, jm)


# ── less metadata ───────────────────────────────────────────────────────────
def test_public_health_hides_other_visitors_and_local_details(settings, gate):
    httpd, jm = serve(settings, gate)
    try:
        get(httpd, "/api/ticker/MSFT", ip="203.0.113.5")
        assert gate.entered.wait(5)
        r, h = get(httpd, "/api/health", ip="198.51.100.7")
        assert r.status == 200 and h["features"]["search"] is True and "lan" not in h
        assert "top" not in h["cache"] and "running" not in h["cache"] and "size" in h["cache"]
        assert get(httpd, "/api/cache", ip="198.51.100.7")[0].status == 404
    finally:
        stop(httpd, jm)


def test_public_health_strips_the_local_model_address():
    s = Settings()
    s.public = True

    class LLM:
        def status(self, block=False):
            return {"available": False, "reason": "LM Studio not reachable at http://127.0.0.1:1234",
                    "model": "qwen/qwen3", "model_short": "qwen3", "ctx": 65536, "warning": "x"}
    h = PortalApp(s, jobs=None, llm=LLM()).health()
    assert h["ai"] == {"available": False, "model": "qwen/qwen3", "model_short": "qwen3", "ctx": 65536,
                       "reason": "local model unavailable"}


# ── what the page shows a visitor ───────────────────────────────────────────
@pytest.mark.parametrize("mode", ["local", "lan", "public"])
def test_the_page_knows_whether_it_is_public(tmp_path, mode):
    """The page's boot JSON and /api/health (polled every 30 s) say whether this is --public; app.js turns that into
    body.public, which picks the footer line and hides the model-speed figures (app.css)."""
    from ui.tests import test_server
    s = Settings()
    s.cache_dir, s.public, s.lan = str(tmp_path / "cache"), mode == "public", mode == "lan"
    httpd = test_server.serve(PortalApp(s))
    try:
        for path in ("/", "/?t=MSFT"):
            page = test_server.get(httpd, path)[1].decode()
            boot = json.loads(re.search(r'<script id="boot" type="application/json">(.*?)</script>', page, re.S).group(1))
            assert boot["public"] is (mode == "public"), path
        assert json.loads(test_server.get(httpd, "/api/health")[1])["public"] is (mode == "public")
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_footer_and_speed_figures_follow_public_mode():
    static = Settings().static_dir
    read = lambda name: open(os.path.join(static, name), encoding="utf-8").read()  # noqa: E731
    footer = re.search(r'<footer class="footer">(.*?)</footer>', read("index.html"), re.S).group(1)
    lines = dict(re.findall(r'<span class="muted (local|public)-only">(.*?)</span>', footer))
    assert lines["local"] == "Local network only"
    assert "Not financial advice" in lines["public"] and "Yahoo Finance" in lines["public"]
    assert "ocal network" not in lines["public"]
    css = read("app.css")
    assert "body.public .local-only, body:not(.public) .public-only { display: none; }" in css
    assert "body.public .ai-metrics { display: none; }" in css  # TTFT, tok/s, ...: search.js and portfolio.js
    for name in ("search.js", "portfolio.js"):
        assert 'el("dl", { class: "ai-metrics"' in read(name), name  # the figures live in the bar the rule hides
        assert read(name).count("tok/s") == 1, name  # ...and nowhere else
    app = read("app.js")
    assert 'classList.toggle("public", !!h.public)' in app and "public: boot.public" in app


# ── what the tunnel forwards ────────────────────────────────────────────────
def raw(httpd, data):
    """Send raw bytes on one connection and read until the server closes it (or 2 s pass)."""
    import socket
    c = socket.create_connection(("127.0.0.1", httpd.server_address[1]), timeout=2)
    c.sendall(data)
    out = b""
    try:
        while True:
            chunk = c.recv(65536)
            if not chunk:
                break
            out += chunk
    except socket.timeout:
        pass
    c.close()
    return out


def test_request_bodies_cannot_smuggle_and_keep_alive_works(settings, gate):
    """cloudflared reuses its connections to the portal: a body left unread would be answered as a request of its
    own, and that answer would go to the next visitor on the connection."""
    httpd, jm = serve(settings, gate)
    try:
        smuggled = b"GET /api/health HTTP/1.1\r\nHost: lynch.example.com\r\n\r\n"
        for method, status in (("GET", b"400"), ("POST", b"405")):
            out = raw(httpd, f"{method} /api/scans HTTP/1.1\r\nHost: lynch.example.com\r\n"
                             f"Content-Length: {len(smuggled)}\r\n\r\n".encode() + smuggled)
            assert out.count(b"HTTP/1.1 ") == 1 and out.startswith(b"HTTP/1.1 " + status)
            assert b"Connection: close" in out and b'"uptime_s"' not in out
        out = raw(httpd, b"GET /api/scans HTTP/1.1\r\nHost: lynch.example.com\r\nTransfer-Encoding: chunked\r\n\r\n"
                         b"0\r\n\r\nGET /api/health HTTP/1.1\r\nHost: lynch.example.com\r\n\r\n")
        assert out.count(b"HTTP/1.1 ") == 1 and out.startswith(b"HTTP/1.1 400")
        req = b"GET /api/scans HTTP/1.1\r\nHost: lynch.example.com\r\nContent-Length: 0\r\n\r\n"
        out = raw(httpd, req + req.replace(b"Content-Length: 0\r\n", b"Connection: close\r\n"))
        assert out.count(b"HTTP/1.1 200") == 2
    finally:
        stop(httpd, jm)


def test_allow_host_narrows_the_public_host_names(settings, gate, monkeypatch):
    """With --allow-host the public name(s) are the only foreign ones accepted, so a page that rebinds its own
    domain to 127.0.0.1 in a browser on this machine is refused (it could set CF-Connecting-IP)."""
    httpd, jm = serve(settings, gate)
    try:
        assert get(httpd, "/api/scans", host="evil.example")[0].status == 200  # no --allow-host: any name
        monkeypatch.setenv("LYNCH_UI_ALLOWED_HOSTS", "lynch.example.com")
        assert get(httpd, "/api/scans", host="evil.example")[0].status == 403
        assert get(httpd, "/api/scans", ip="203.0.113.5")[0].status == 200
        assert get(httpd, "/api/scans", host="LYNCH.example.com.")[0].status == 200
        assert get(httpd, "/api/scans", host="localhost:8765")[0].status == 200  # checks on this machine
    finally:
        stop(httpd, jm)


# ── ↻ Refresh: once a day per visitor and ticker, while the FMP budget lasts ──
def final(httpd, path, ip):
    t0 = time.time()
    while True:
        r, snap = get(httpd, path, ip=ip)
        if snap["status"] in ("done", "nodata", "error"):
            return r, snap
        assert time.time() - t0 < 10
        time.sleep(0.02)
        path = path.split("?")[0] + "?poll=1"


def test_refresh_once_a_day_per_visitor_and_ticker(settings, gate):
    gate.release.set()
    day = [_dt.date(2026, 11, 1)]
    httpd, jm = serve(settings, gate, max_per_client=2, refresh_once_per_client=True)
    jm._today = lambda: day[0]
    me, other = "203.0.113.5", "198.51.100.7"
    try:
        r, snap = final(httpd, "/api/ticker/MSFT", me)
        assert snap["refresh"] == {"allowed": True, "reason": None}
        n = fakes.AnyEngine.calls.count("MSFT")
        r, snap = final(httpd, "/api/ticker/MSFT?refresh=1", me)  # the visitor's refresh of MSFT today: runs
        assert fakes.AnyEngine.calls.count("MSFT") == n + 1
        assert snap["refresh"]["allowed"] is False and "once a day" in snap["refresh"]["reason"]
        r, snap = get(httpd, "/api/ticker/MSFT?refresh=1", ip=me)  # a second one: the cached result
        assert r.status == 200 and snap["cached"] is True and "once a day" in snap["note"]
        assert fakes.AnyEngine.calls.count("MSFT") == n + 1
        final(httpd, "/api/ticker/AAPL", me)
        m = fakes.AnyEngine.calls.count("AAPL")
        r, snap = final(httpd, "/api/ticker/AAPL?refresh=1", me)  # another ticker: its own refresh
        assert fakes.AnyEngine.calls.count("AAPL") == m + 1 and snap["refresh"]["allowed"] is False
        r, snap = final(httpd, "/api/ticker/MSFT", other)  # another visitor: its own refresh of MSFT
        assert snap["refresh"]["allowed"] is True
        final(httpd, "/api/ticker/MSFT?refresh=1", other)
        assert fakes.AnyEngine.calls.count("MSFT") == n + 2
        day[0] = _dt.date(2026, 11, 2)  # a new day: refreshes again (the cache itself is the test's DayStore)
        assert jm.request("MSFT", client=me)["refresh"]["allowed"] is True
    finally:
        stop(httpd, jm)


def test_refresh_needs_fmp_budget_left(settings, gate, tmp_path):
    from ui.fmp_budget import FmpBudget
    gate.release.set()
    budget = FmpBudget(str(tmp_path / "fmp.sqlite3"), limit=1)
    httpd, jm = serve(settings, gate, refresh_once_per_client=True, fmp_budget=budget)
    try:
        assert final(httpd, "/api/ticker/MSFT", "203.0.113.5")[1]["refresh"]["allowed"] is True
        budget.acquire("XYZ")(True)  # the budget is spent
        r, snap = get(httpd, "/api/ticker/MSFT", ip="203.0.113.5")
        assert snap["refresh"]["allowed"] is False and "data budget" in snap["refresh"]["reason"]
        n = fakes.AnyEngine.calls.count("MSFT")
        r, snap = get(httpd, "/api/ticker/MSFT?refresh=1", ip="203.0.113.5")
        assert snap["cached"] is True and "data budget" in snap["note"]
        assert fakes.AnyEngine.calls.count("MSFT") == n  # not re-run, and the visitor's refresh isn't spent
        assert ("203.0.113.5", "MSFT") not in jm._refreshed
    finally:
        stop(httpd, jm)


