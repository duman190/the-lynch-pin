"""Lynch Pin Quant Portal — stdlib HTTP server.

    python -m ui.server                 # http://127.0.0.1:8765 (this machine only)
    python -m ui.server --lan           # reachable from phones/PCs on the same private network
                                        # + the stats page on port 190 (ui/stats.py)
    python -m ui.server --public        # behind a tunnel on this machine; the stats page on port 190
                                        #   answers LAN / Tailscale clients only

No authentication: --lan exposes the portal to every device on your LAN (peer-IP and
Host-header checks refuse anything outside loopback / private / link-local ranges).
"""
import argparse
import collections
import datetime
import email.utils
import gzip
import hashlib
import json
import math
import mimetypes
import os
import re
import signal
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

if __package__ in (None, ""):  # allow `python ui/server.py`
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402

try:
    import pandas as pd  # noqa: E402
except ImportError:  # pragma: no cover
    pd = None

from ui.config import CPU_WORKERS, WORKER_MB, REPO_ROOT, Settings, available_mb  # noqa: E402
from ui import cards, netguard, tradingview, tvdata  # noqa: E402
from ui.netguard import _ip, is_allowed_host, is_local_client  # noqa: E402
from ui.stats import DEFAULT_REASON  # noqa: E402

# A visitor's action (stats page): a scan thread opened, or a ticker looked up (not /ai, /deepdive under it)
USER_ACTION_RE = re.compile(r"^/api/(?:scans|ticker)/[^/]+$")

if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
PORTFOLIO_QUERY_RE = re.compile(r"(/api/portfolio[\w/]*|/(?:index\.html)?(?=\?\S*\bpf=))\?\S*")
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
STATIC_FILE_RE = re.compile(r"^(?:[a-z0-9_\-]+/)?[A-Za-z0-9_\-]+\.(?:html|css|js|png|jpg|jpeg|webp|svg|webmanifest|ico)$")
# A page's "/static/NAME.js" / ".css" references, versioned as the page is served (see send_page)
ASSET_REF_RE = re.compile(r'(["\'])/static/([A-Za-z0-9_\-]+\.(?:js|css))\1')
# Feature scripts/styles loaded on demand via LynchLazy (still versioned in #boot JSON for cache busting)
LAZY_ASSETS = {
    "tv_css": "tradingview.css",
    "tv_js": "tradingview.js",
    "dcf_js": "dcf.js",
    "backtest_js": "backtest.js",
    "track_js": "track.js",
    "portfolio_js": "portfolio.js",
}
_COMPRESSIBLE_TOKENS = ("javascript", "json", "svg+xml")
_STATIC_CACHE_MAX = 128
_STATIC_CACHE_MAX_BYTES = 2 * 1024 * 1024
_PAGE_CACHE_MAX = 32
_GZIP_MIN_BYTES = 512


def _is_compressible(ctype):
    return ctype.startswith("text/") or any(tok in ctype for tok in _COMPRESSIBLE_TOKENS)

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": ("default-src 'self'; img-src 'self' data:; style-src 'self'; "
                                "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
                                "base-uri 'none'; form-action 'self'"),
    "Cross-Origin-Resource-Policy": "same-origin",
}
mimetypes.add_type("application/manifest+json", ".webmanifest")


def _sanitize(o):
    """Coerce engine output into strict JSON: numpy/pandas → Python, NaN/inf → None,
    dates → ISO strings, non-string dict keys → str."""
    if o is None or isinstance(o, (str, bool, int)):
        return o
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    if isinstance(o, dict):
        return {(k if isinstance(k, str) else str(_sanitize(k))): _sanitize(v) for k, v in o.items()}
    if isinstance(o, (list, tuple, set)):
        return [_sanitize(v) for v in o]
    if isinstance(o, np.ndarray):
        return _sanitize(o.tolist())
    if isinstance(o, np.generic):
        return _sanitize(o.item())
    if pd is not None:
        if isinstance(o, pd.Timestamp):
            return None if pd.isna(o) else o.isoformat()
        if isinstance(o, (pd.Series, pd.DataFrame)):
            return _sanitize(o.to_dict())
    if isinstance(o, (datetime.datetime, datetime.date)):
        return o.isoformat()
    return str(o)


def to_json(payload):
    # "replace": a lone surrogate in third-party text (a name, a post) must not break every reply that carries it
    return json.dumps(_sanitize(payload), ensure_ascii=False, allow_nan=False).encode("utf-8", "replace")


def _printable(text):
    """``text`` with non-printable characters as \\xNN, for the terminal / log (no escape sequences from headers)."""
    return "".join(c if c.isprintable() else "\\x%02x" % ord(c) for c in text)


class PortalApp:
    """Request-independent state: settings + (optional) analysis services."""

    def __init__(self, settings=None, jobs=None, llm=None, scans=None, socials=None, stats=None, valuation=None,
                 tv=None, names=None, portfolio=None):
        self.settings = settings or Settings()
        self.tv = tv  # ui.tradingview.TradingView: the per-ticker chart (None = off)
        self.stats = stats  # ui.stats.StatsRecorder (--lan / --public) or None
        self.jobs = jobs  # ui.jobs.JobManager (step 3+)
        self.llm = llm    # ui.llm.LocalLLMClient (step 4+)
        if portfolio is None and jobs is not None:
            from ui.portfolio import PortfolioAnalyzer
            # the AI verdict uses the ticker overviews' backends: the local model, then Gemini (none with --no-ai)
            portfolio = PortfolioAnalyzer(self.settings, jobs, llm=llm,
                                          gemini=getattr(jobs, "gemini", None) if llm is not None else None)
        self.portfolio = portfolio  # ui.portfolio.PortfolioAnalyzer: the Portfolio Analyzer (with the search)
        if scans is None:
            from ui.scans import ScanArchive
            scans = ScanArchive(self.settings.scans_dir, self.settings.cache_dir, limit=self.settings.scans_limit)
        self.scans = scans  # ui.scans.ScanArchive: the "Latest scans" widget
        self.cards = cards.CardCache()  # link preview images (ui/cards.py)
        self._popular = None  # (computed at, /api/popular's answer)
        if names is None:
            from ui.names import NameIndex
            names = NameIndex(self.settings.cache_dir)  # loads on main()'s start() or the first suggestion
        self.names = names  # ui.names.NameIndex: company-name search for the search box
        if socials is None and self.settings.socials:
            from ui.socials import SocialFeed
            socials = SocialFeed(self.settings.cache_dir, self.settings.social_env_file,
                                 read_at=self.settings.social_read_at, tz=self.settings.social_tz).start()
        self.socials = socials  # ui.socials.SocialFeed: latest X posts (None = profile links only)
        if valuation is None and self.settings.valuation:
            from ui.valuation import MarketValuation
            valuation = MarketValuation(self.settings.cache_dir, run_at=self.settings.valuation_at,
                                        tz=self.settings.valuation_tz, paused=self._yahoo_paused).start()
        self.valuation = valuation  # ui.valuation.MarketValuation: Shiller PE + S&P 500 forward PEG (None = off)
        self.started = time.time()

    def _yahoo_paused(self):
        """The portal's Yahoo circuit breaker is open: the S&P 500 sweep waits so visitors' lookups go first."""
        return self.jobs is not None and bool(self.jobs.cache_stats().get("rate_limited"))

    @property
    def public(self):
        return self.settings.public

    POPULAR_TTL = 300  # seconds the "Most wanted" lists are reused: they move slowly, and every visitor reads them

    def popular(self):
        """/api/popular: the most looked-up tickers this week and this month (ui/stats.py), with company names
        (today's analysis, else the SEC's list). Recomputed at most every ``POPULAR_TTL`` seconds."""
        if self.stats is None:
            return {"enabled": False}
        hit = self._popular
        if hit is not None and time.time() - hit[0] < self.POPULAR_TTL:
            return hit[1]
        out = self.stats.popular(n=10)
        for window in out.values():
            for row in window["top"]:
                entry = self.jobs.lookup(row["ticker"]) if self.jobs is not None else None
                row["name"] = (entry or {}).get("name") or self.names.name(row["ticker"])
        out = {"enabled": True, **out}
        self._popular = (time.time(), out)
        return out

    def health(self):
        out = {"ok": True, "uptime_s": round(time.time() - self.started, 1), "lan": self.settings.lan,
               "benchmark": self.settings.benchmark, "verbose": self.settings.verbose, "public": self.public,
               "features": {"search": self.jobs is not None, "ai": self.llm is not None, "scans": True,
                            "edge": bool(self.settings.edge),
                            "refresh": self.jobs is not None and self.jobs.allow_refresh,
                            "valuation": self.valuation is not None, "tv": self.tv is not None,
                            "popular": self.stats is not None}}
        if self.llm is not None:
            out["ai"] = self.llm.status(block=False)  # never block the page on the LLM probe
            if self.jobs is not None and self.jobs.gemini is not None:
                out["ai"]["offload"] = self.jobs.gemini.model_id
                if not out["ai"].get("available"):  # the local model is down: Gemini writes the overviews
                    out["ai"].update(available=True, local_available=False, checking=False)
            if self.jobs is not None and self.jobs.cache_llm is not None:  # the nightly pre-cache's model
                st = self.jobs.cache_llm.status(block=False)
                out["ai"]["cache_llm"] = {k: st[k] for k in ("available", "checking", "model", "base_url",
                                                             "reasoning", "reason") if k in st}
        if self.tv is not None:
            out["tv"] = self.tv.status()
        if self.jobs is not None:
            out["cache"] = self.jobs.cache_stats()
            if self.settings.enrich_enabled:
                out["enrich"] = self._fmp_budget().status()  # FMP requests in the last 24 h vs the cap
            if getattr(self, "precacher", None) is not None:
                out["precache"] = self.precacher.last  # the last night's run (None until one has run)
        return self._public_health(out) if self.public else out

    def _fmp_budget(self):
        if getattr(self, "_fmp", None) is None:
            from ui.fmp_budget import FmpBudget
            self._fmp = FmpBudget(self.settings.fmp_budget_path, self.settings.fmp_limit)
        return self._fmp

    @staticmethod
    def _public_health(out):
        """What the page needs, minus what visitors have no business seeing: other visitors' tickers
        (cache top / running), this machine's LAN setting and the local model's address."""
        out.pop("lan", None)
        out.pop("enrich", None)  # this machine's FMP quota
        out.pop("precache", None)
        if out.get("tv"):
            out["tv"] = {k: out["tv"][k] for k in ("viewers", "limit", "live", "live_limit") if k in out["tv"]}
        cache = out.get("cache")
        if cache:
            for k in ("top", "running", "ai_running", "inference"):  # inference: this machine's Gemini quota
                cache.pop(k, None)
        ai = out.get("ai")
        if ai:
            out["ai"] = {k: ai[k] for k in ("available", "checking", "model", "model_short", "ctx", "reasoning")
                         if k in ai}
            if not ai.get("available"):
                out["ai"]["reason"] = "local model unavailable"
        return out


def make_handler(app):
    settings = app.settings
    # --public: the visitor reaches the tunnel over HTTPS, so browsers are told to stay on HTTPS
    security_headers = dict(SECURITY_HEADERS, **({"Strict-Transport-Security": "max-age=31536000"} if app.public else {}))

    # Per-server in-memory caches: avoid disk reads, os.stat storms, regex passes, and repeat gzip CPU work.
    cache_lock = threading.Lock()
    file_cache = collections.OrderedDict()  # path -> (mtime_ns, size, raw, gz, etag, last_mod, ctype)
    page_tpl_cache = {}                     # name -> (html_mtime_ns, checked_mono, versioned_html, asset_vers)
    page_resp_cache = collections.OrderedDict()  # (name, tpl_sig, head, boot_bytes) -> (raw, gz, etag)

    def _get_cached_file(path):
        st = os.stat(path)
        sig = (st.st_mtime_ns, st.st_size)
        with cache_lock:
            entry = file_cache.get(path)
            if entry is not None and entry[0] == sig[0] and entry[1] == sig[1]:
                file_cache.move_to_end(path)
                return entry
        with open(path, "rb") as f:
            raw = f.read()
        etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
        last_mod = email.utils.formatdate(st.st_mtime, usegmt=True)
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype.endswith(("javascript", "json")):
            ctype += "; charset=utf-8"
        gz = None
        if _is_compressible(ctype) and len(raw) >= _GZIP_MIN_BYTES:
            cand = gzip.compress(raw, compresslevel=6)
            if len(cand) < len(raw):
                gz = cand
        entry = (st.st_mtime_ns, st.st_size, raw, gz, etag, last_mod, ctype)
        if st.st_size <= _STATIC_CACHE_MAX_BYTES:
            with cache_lock:
                file_cache[path] = entry
                file_cache.move_to_end(path)
                while len(file_cache) > _STATIC_CACHE_MAX:
                    file_cache.popitem(last=False)
        return entry

    def _get_page_template(name):
        """Return (versioned_html, asset_versions, tpl_sig) with a short stat TTL to avoid per-request disk I/O."""
        full = os.path.join(settings.static_dir, name)
        now = time.monotonic()
        with cache_lock:
            hit = page_tpl_cache.get(name)
            if hit is not None and now - hit[1] < 0.5:
                return hit[2], hit[3], hit[4]
        st = os.stat(full)
        with open(full, encoding="utf-8") as f:
            html = f.read()
        asset_vers = {}

        def _ver(fname):
            if fname not in asset_vers:
                try:
                    asset_vers[fname] = format(os.stat(os.path.join(settings.static_dir, fname)).st_mtime_ns, "x")
                except OSError:
                    asset_vers[fname] = ""
            return asset_vers[fname]

        def versioned(m):
            v = _ver(m.group(2))
            return f"{m.group(1)}/static/{m.group(2)}?v={v}{m.group(1)}" if v else m.group(0)

        v_html = ASSET_REF_RE.sub(versioned, html)
        for fname in LAZY_ASSETS.values():
            _ver(fname)
        tpl_sig = (st.st_mtime_ns, tuple(sorted(asset_vers.items())))
        with cache_lock:
            page_tpl_cache[name] = (st.st_mtime_ns, now, v_html, asset_vers, tpl_sig)
        return v_html, asset_vers, tpl_sig

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "LynchPinPortal/1.0"
        sys_version = ""
        timeout = 30  # idle keep-alive sockets from phones are closed after this
        # TCP_NODELAY: headers and body go out as two writes; with Nagle's algorithm on, the body waits
        # for the client's delayed ACK (~40-50 ms per keep-alive response). See ui/tests/test_benchmark.py.
        disable_nagle_algorithm = True

        # ── plumbing ─────────────────────────────────────────────────────────────
        def log_message(self, fmt, *args):  # quieter, single-line access log
            line = _printable((fmt % args).encode("ascii", "backslashreplace").decode("ascii"))
            line = PORTFOLIO_QUERY_RE.sub(r"\1?…", line)  # a portfolio's positions (amounts) stay out of the log
            sys.stderr.write(f"[{self.log_date_time_string()}] {self.client_addr()} {line}\n")

        def log_error(self, fmt, *args):
            if fmt.startswith("Request timed out"):  # a keep-alive socket idle for `timeout`, closed: routine
                return
            self.log_message(fmt, *args)

        def send_response(self, code, message=None):
            self._code = code  # for the stats page
            super().send_response(code, message)

        def send_error(self, code, message=None, explain=None):
            """The stdlib's own errors (malformed request, unknown method, oversized headers) as JSON, with the
            security headers its HTML pages lack; the connection is closed."""
            self.close_connection = True
            if self.request_version == "HTTP/0.9":  # a one-word request line: older Pythons would answer it with
                self.request_version = "HTTP/1.0"  # a bare body, no status line and none of the headers below
            try:
                phrase = HTTPStatus(code).phrase
            except ValueError:
                phrase = "error"
            body = to_json({"error": message or phrase, "status": int(code)})
            self.send_response(code, phrase)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            for k, v in security_headers.items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD" and code >= 200 and code not in (HTTPStatus.NO_CONTENT, HTTPStatus.NOT_MODIFIED):
                self.wfile.write(body)

        def _begin(self):
            self._code = self._reason = None  # one handler serves every request of a keep-alive connection
            self._action = False  # set by _get for what a visitor did (counted as a request on the stats page)
            self._t0, self._t0_mono = time.time(), time.monotonic()
            # The portal never reads a request body, so one left on a keep-alive connection would be parsed as the
            # next request: request smuggling through cloudflared's pooled connections (another visitor would get
            # the smuggled request's answer). A request with a body is answered, then its connection is closed.
            self._body = self.headers.get("Transfer-Encoding") is not None or \
                self.headers.get("Content-Length", "0").strip() != "0"
            if self._body:
                self.close_connection = True

        _marked = None  # (visitor, hour) this connection last marked for DAU / MAU
        _body = False  # the request carries a body (set by _begin)

        def _record(self):
            """Count this request on the stats page (--lan / --public): its minute, if refused why, and if served
            its visitor (DAU / MAU)."""
            if app.stats is not None and self._code is not None:
                refused = self._reason is not None or self._code in DEFAULT_REASON
                if self._action or refused:  # every refused request counts, under its reason
                    app.stats.hit(self._code, self._reason, ts=self._t0)
                if self._code < 400:
                    mark = (self._visitor(), int(self._t0 // 3600))
                    if mark != self._marked:  # a keep-alive connection's visitor: once an hour is enough
                        self._marked = mark
                        app.stats.visit(mark[0], ts=self._t0)

        def _visitor(self):
            """The source IP for DAU / MAU: the peer, or behind a tunnel on this machine (cloudflared) the
            visitor's CF-Connecting-IP. The header is only trusted from loopback, so the LAN can't set it."""
            peer = self.client_address[0]
            if peer.startswith("127.") or peer == "::1":
                cf = self.headers.get("CF-Connecting-IP")
                ip = _ip(cf.strip()) if cf else None  # parsing "" raises inside ipaddress: µs per request
                if ip is not None:
                    return netguard.visitor_key(ip)  # an IPv6 visitor is its /64: no 2^64 rows from one line
            return peer

        def client_addr(self):
            """The visitor's IP. With --public the peer is always the local tunnel (cloudflared), which
            passes the real address in CF-Connecting-IP; the header is only trusted from loopback."""
            peer = self.client_address[0]
            headers = getattr(self, "headers", None)  # unset when the request line itself was malformed
            if app.public and headers is not None and (_ip(peer) is not None and _ip(peer).is_loopback):
                ip = _ip((headers.get("CF-Connecting-IP") or "").strip())
                if ip is not None:
                    return ip
            return peer

        def client_ip(self):
            """The visitor for per-visitor limits: client_addr, an IPv6 visitor through the tunnel as its /64
            (netguard.visitor_key)."""
            ip = self.client_addr()
            return ip if isinstance(ip, str) else netguard.visitor_key(ip)

        def _wants_gzip(self):
            return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

        def _send(self, status, body, ctype, cache="no-store", extra=None, pre_gz=None):
            hdrs = dict(security_headers, **(extra or {}))  # extra overrides a default
            if "Content-Encoding" not in hdrs and _is_compressible(ctype) and (pre_gz is not None or len(body) >= _GZIP_MIN_BYTES):
                vary = hdrs.get("Vary")
                if not vary:
                    hdrs["Vary"] = "Accept-Encoding"
                elif "accept-encoding" not in vary.lower():
                    hdrs["Vary"] = f"{vary}, Accept-Encoding"
                if self._wants_gzip():
                    gz = pre_gz if pre_gz is not None else gzip.compress(body, compresslevel=5)
                    if len(gz) < len(body):
                        body = gz
                        hdrs["Content-Encoding"] = "gzip"
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            for k, v in hdrs.items():
                self.send_header(k, v)
            if self._body:  # tell the tunnel not to reuse this connection (see _begin)
                self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def send_json(self, payload, status=HTTPStatus.OK):
            self._send(status, to_json(payload), "application/json; charset=utf-8")

        def send_error_json(self, status, message):
            self.send_json({"error": message, "status": int(status)}, status)

        def send_file(self, path, cache):
            """Serve a file with ETag / Last-Modified validators (304 on a match), RAM cache, and gzip."""
            try:
                mtime_ns, size, raw, gz, etag, last_mod, ctype = _get_cached_file(path)
            except OSError:
                return self.send_error_json(HTTPStatus.NOT_FOUND, "not found")
            validators = {"ETag": etag, "Last-Modified": last_mod}
            if _is_compressible(ctype) and (gz is not None or size >= _GZIP_MIN_BYTES):
                validators["Vary"] = "Accept-Encoding"
            inm = self.headers.get("If-None-Match")
            ims = self.headers.get("If-Modified-Since")
            fresh = False
            if inm is not None:
                fresh = etag in [t.strip() for t in inm.split(",")] or inm.strip() == "*"
            elif ims:
                try:
                    fresh = int(mtime_ns // 1_000_000_000) <= email.utils.parsedate_to_datetime(ims).timestamp()
                except (TypeError, ValueError, IndexError, OverflowError):
                    fresh = False
            if fresh:
                return self._send_not_modified(cache, validators)
            self._send(HTTPStatus.OK, raw, ctype, cache=cache, extra=validators, pre_gz=gz)

        def _send_not_modified(self, cache, validators):
            self.send_response(HTTPStatus.NOT_MODIFIED)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", cache)
            for k, v in validators.items():
                self.send_header(k, v)
            for k, v in security_headers.items():
                self.send_header(k, v)
            self.end_headers()

        def _boot_payload(self, query, asset_vers):
            """Stable, non-blocking initial page state embedded in index.html (<script type="application/json">)
            so the browser boots immediately without waiting on /api/health, /api/scans, /api/socials,
            /api/valuation or /api/popular. Excludes volatile timers (uptime_s) so 304 ETags stay stable."""
            assets = {
                k: (f"/static/{fname}?v={asset_vers[fname]}" if asset_vers.get(fname) else f"/static/{fname}")
                for k, fname in LAZY_ASSETS.items()
            }
            payload = {
                "features": {
                    "search": app.jobs is not None, "ai": app.llm is not None, "scans": True,
                    "edge": bool(settings.edge),
                    "refresh": app.jobs is not None and app.jobs.allow_refresh,
                    "valuation": app.valuation is not None, "tv": app.tv is not None,
                    "popular": app.stats is not None,
                },
                "verbose": bool(settings.verbose),
                "public": bool(app.public),
                "benchmark": settings.benchmark,
                "assets": assets,
            }
            if not (query.get("t") or query.get("pf") or query.get("scan")):
                if app.socials is not None:
                    socials = app.socials.snapshot()
                else:
                    from ui.socials import HANDLE
                    socials = {"handle": HANDLE, "x": [], "refreshing": False}
                payload["home"] = {
                    "scans": app.scans.summaries(),
                    "socials": socials,
                    "valuation": app.valuation.snapshot() if app.valuation is not None else {"enabled": False},
                    "popular": app.popular() if app.stats is not None else {"enabled": False},
                }
            return payload

        def send_page(self, name, head="", query=None):
            """An HTML page of static_dir whose /static/*.js and *.css references carry ?v=<that file's version>.
            Through the tunnel, Cloudflare's Browser Cache TTL turns the scripts' no-cache into max-age=14400,
            so a browser could run a script 4 hours old; the page itself passes through uncached (no-cache)
            and names the current file. Its ETag is the served bytes', so a 304 still means the same page."""
            try:
                v_html, asset_vers, tpl_sig = _get_page_template(name)
            except OSError:
                return self.send_error_json(HTTPStatus.NOT_FOUND, "not found")

            boot_bytes = b""
            if name == "index.html" and query is not None:
                boot_bytes = to_json(self._boot_payload(query, asset_vers)).replace(b"</", b"<\\/")

            resp_key = (name, tpl_sig, head, boot_bytes)
            with cache_lock:
                cached = page_resp_cache.get(resp_key)
                if cached is not None:
                    page_resp_cache.move_to_end(resp_key)
            if cached is None:
                html = v_html
                inject = head
                if boot_bytes:
                    inject += '<script id="boot" type="application/json">' + boot_bytes.decode("utf-8") + "</script>"
                if inject:  # per-URL tags (link preview cards) + boot JSON at the end of <head>
                    html = html.replace("</head>", inject + "</head>", 1)
                body = html.encode("utf-8")
                gz = gzip.compress(body, compresslevel=6)
                if len(gz) >= len(body):
                    gz = None
                etag = f'"{hashlib.sha1(body).hexdigest()[:20]}"'
                cached = (body, gz, etag)
                with cache_lock:
                    page_resp_cache[resp_key] = cached
                    page_resp_cache.move_to_end(resp_key)
                    while len(page_resp_cache) > _PAGE_CACHE_MAX:
                        page_resp_cache.popitem(last=False)

            body, gz, etag = cached
            validators = {"ETag": etag, "Vary": "Accept-Encoding"}
            inm = self.headers.get("If-None-Match")
            if inm is not None and (etag in [t.strip() for t in inm.split(",")] or inm.strip() == "*"):
                return self._send_not_modified("no-cache", validators)
            self._send(HTTPStatus.OK, body, "text/html; charset=utf-8", cache="no-cache", extra=validators, pre_gz=gz)

        def _refuse(self, message, hint, reason=None):
            self._reason = reason
            key = (self.client_address[0], message)
            if key not in _REFUSED:  # explain once per client, not on every request
                _REFUSED.add(key)
                sys.stderr.write(_printable(f"⛔ {self.client_address[0]}: {message} — {hint}") + "\n")
            self.send_error_json(HTTPStatus.FORBIDDEN, message)
            return False

        def _guard(self):
            ip = self.client_address[0]
            if app.public:  # only the tunnel on this machine
                if _ip(ip) is None or not _ip(ip).is_loopback:
                    return self._refuse("served through the local tunnel only (--public)",
                                        "point cloudflared at http://127.0.0.1:<port>", "tunnel_only")
            elif not is_local_client(ip):
                return self._refuse("local network only",
                                    f"to allow it restart with --allow-net {ip}/32 (or its CIDR range)", "outside_lan")
            # Another site's page in a browser here or on the LAN could start lookups and AI overviews with a blind
            # <img src=http://127.0.0.1:8765/api/ticker/X?refresh=1>: network position isn't consent. Browsers say
            # where a request comes from; the portal's own pages are same-origin, a typed URL or bookmark "none".
            if self.path.startswith("/api/") and \
                    (self.headers.get("Sec-Fetch-Site") or "").lower() in ("cross-site", "same-site"):
                return self._refuse("cross-site request", "a page on another site asked for an API route; only the "
                                    "portal's own pages may (Sec-Fetch-Site)", "cross_site")
            # --public: any Host name, unless --allow-host names the public ones: then a web page that rebinds its
            # own domain to 127.0.0.1 in a browser on this machine (and could set CF-Connecting-IP) is refused too.
            if app.public and not netguard.extra_allowed()[1]:
                return True
            host = self.headers.get("Host", "")
            if not is_allowed_host(host):
                name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
                return self._refuse("unexpected Host header",
                                    f"Host was {host!r}; to allow it restart with --allow-host {name}", "foreign_host")
            return True

        # ── verbs ────────────────────────────────────────────────────────────────
        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            self._begin()
            try:
                self._get()
            finally:
                self._record()

        def _get(self):
            if not self._guard():
                return
            if self._body:
                self._reason = "request_body"
                return self.send_error_json(HTTPStatus.BAD_REQUEST, "request body not accepted")
            url = urlsplit(self.path)
            path, query = url.path, parse_qs(url.query)
            # The stats page counts what visitors do: open the portal, open a scan thread, look up a ticker (↻ Refresh
            # included). What the page then fetches on its own is not counted: its files and images, the scan list
            # and X feed, the AI overview and its stream, the deep-dive prompt, health checks and polls (?poll=1).
            poll = query.get("poll", ["0"])[0] == "1"
            self._action = path in ("/", "/index.html") or (bool(USER_ACTION_RE.match(path)) and not poll)
            try:
                self.route(path, query)
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                self.close_connection = True  # client went away (phone locked mid-request)
            except Exception as e:  # never leak a traceback to the client
                sys.stderr.write(f"❌ {path}: {type(e).__name__}: {e}\n")
                try:
                    self.send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "internal error")
                except OSError:
                    self.close_connection = True

        def do_POST(self):
            self._begin()
            try:
                if self._guard():
                    self.send_error_json(HTTPStatus.METHOD_NOT_ALLOWED, "read-only portal")
            finally:
                self._record()

        do_PUT = do_DELETE = do_PATCH = do_POST

        # ── routes ───────────────────────────────────────────────────────────────
        def route(self, path, query):
            if path in ("/", "/index.html"):
                return self.send_page("index.html", head=self.link_meta(query), query=query)
            if path == "/api/suggest":
                return self.route_suggest(query)
            if path.startswith("/card/"):
                return self.route_card(path[len("/card/"):])
            if path == "/api/health":
                return self.send_json(app.health())
            if path.startswith("/api/ticker/"):
                return self.route_ticker(path[len("/api/ticker/"):], query)
            if path.startswith("/api/tv/"):
                return self.route_tv(path[len("/api/tv/"):], query)
            if path in ("/api/portfolio", "/api/portfolio/ai", "/api/portfolio/deepdive", "/api/portfolio/backtest"):
                return self.route_portfolio(path, query)
            if path.startswith("/portfolio/"):
                return self.route_portfolio_plot(path[len("/portfolio/"):])
            if path.startswith("/plots/"):
                return self.route_plot(path[len("/plots/"):])
            if path == "/api/scans":
                return self.send_json(app.scans.summaries())
            if path.startswith("/api/scans/"):
                scan = app.scans.get(path[len("/api/scans/"):])
                if scan is None:
                    return self.send_error_json(HTTPStatus.NOT_FOUND, "no such scan")
                return self.send_json(scan)
            if path.startswith("/scans/"):
                return self.route_scan_image(path[len("/scans/"):])
            if path == "/api/socials":
                if app.socials is None:
                    from ui.socials import HANDLE
                    return self.send_json({"handle": HANDLE, "x": [], "refreshing": False})
                return self.send_json(app.socials.snapshot())
            if path.startswith("/social/"):
                img = app.socials.image_path(path[len("/social/"):]) if app.socials is not None else None
                if not img:
                    return self.send_error_json(HTTPStatus.NOT_FOUND, "not found")
                return self.send_file(img, "public, max-age=86400")
            if path == "/api/popular":
                return self._send(HTTPStatus.OK, to_json(app.popular()), "application/json; charset=utf-8",
                                  cache="public, max-age=300")
            if path == "/api/valuation":
                return self.send_json(app.valuation.snapshot() if app.valuation is not None else {"enabled": False})
            if path.startswith("/valuation/"):  # URLs carry ?v=<chart mtime>: a redrawn chart gets a new URL
                img = app.valuation.image_path(path[len("/valuation/"):]) if app.valuation is not None else None
                if not img:
                    return self.send_error_json(HTTPStatus.NOT_FOUND, "not found")
                return self.send_file(img, "public, max-age=604800")
            if path == "/api/cache":
                if app.jobs is None or app.public:
                    return self.send_error_json(HTTPStatus.NOT_FOUND, "search disabled")
                return self.send_json(app.jobs.cache_stats())
            if path.startswith("/static/"):
                rel = path[len("/static/"):]
                if not STATIC_FILE_RE.match(rel):
                    return self.send_error_json(HTTPStatus.NOT_FOUND, "not found")
                full = os.path.join(settings.static_dir, rel)
                # Versioned JS/CSS (?v=<mtime_ns>) are immutable (zero repeat-visit revalidations);
                # unversioned code/styles revalidate via 304; images cache for a day.
                if rel.endswith((".js", ".css")):
                    v = (query.get("v") or [""])[0]
                    cache = "no-cache"
                    if v:
                        try:
                            if v == format(os.stat(full).st_mtime_ns, "x"):
                                cache = "public, max-age=31536000, immutable"
                        except OSError:
                            pass
                elif rel.endswith((".html", ".webmanifest")):
                    cache = "no-cache"
                else:
                    cache = "public, max-age=86400"
                return self.send_file(full, cache)
            if path in ("/manifest.webmanifest", "/favicon.ico"):
                if path.endswith("webmanifest"):
                    return self.send_file(os.path.join(settings.static_dir, "manifest.webmanifest"), "no-cache")
                return self.send_file(os.path.join(settings.static_dir, "img/favicon.png"), "public, max-age=86400")
            return self.send_error_json(HTTPStatus.NOT_FOUND, "not found")

        def route_ticker(self, rest, query):
            if app.jobs is None:
                return self.send_error_json(HTTPStatus.NOT_FOUND, "search disabled")
            parts = rest.split("/")
            sym = parts[0].strip().upper()
            if not TICKER_RE.match(sym) or parts[1:] not in ([], ["ai"], ["ai", "stream"], ["deepdive"], ["track"]):
                return self.send_error_json(HTTPStatus.BAD_REQUEST, "invalid ticker symbol")
            if parts[1:] == ["track"]:  # past weekly valuations (ui/track.py); never starts an analysis
                if app.jobs.track is None:
                    return self.send_error_json(HTTPStatus.NOT_FOUND, "no track record on this server")
                return self.send_json(app.jobs.track.report(sym, current=app.jobs.lookup(sym)))
            if parts[1:] == ["deepdive"]:
                dd = app.jobs.deep_dive(sym)
                if dd is None:
                    return self.send_error_json(HTTPStatus.NOT_FOUND, "analyse this ticker first")
                return self.send_json(dd)
            if len(parts) >= 2 and app.llm is None:
                return self.send_error_json(HTTPStatus.NOT_FOUND, "AI disabled")
            if len(parts) == 3:
                return self.route_ai_stream(sym)
            if len(parts) == 2:
                snap = app.jobs.request_ai(sym, refresh=query.get("refresh", ["0"])[0] == "1")
                if snap.get("status") == "busy":
                    self._reason = snap.get("reason")
                    return self._send(HTTPStatus.TOO_MANY_REQUESTS, to_json(snap),
                                      "application/json; charset=utf-8",
                                      extra={"Retry-After": str(snap.get("retry_after", 15))})
                return self.send_json(snap)
            refresh, poll = query.get("refresh", ["0"])[0] == "1", query.get("poll", ["0"])[0] == "1"
            snap = app.jobs.request(sym, refresh=refresh, poll=poll, client=self.client_ip() if app.public else None)
            if snap.get("status") == "busy":
                self._reason = snap.get("reason")
                return self._send(HTTPStatus.TOO_MANY_REQUESTS, to_json(snap), "application/json; charset=utf-8",
                                  extra={"Retry-After": str(snap.get("retry_after", 10))})
            self.send_json(snap)
            if app.stats is not None and not poll and snap.get("status") in ("done", "nodata", "error"):
                # answered at once (cache, or a just-finished job); queued lookups are timed by the job
                app.stats.query(sym, "cache" if snap.get("cached") else "recent", snap["status"],
                                time.monotonic() - self._t0_mono, ts=self._t0)

        def route_portfolio(self, path, query):
            """/api/portfolio?m=pct|amt&p=SYM:VALUE,... → the portfolio X-ray (ui/portfolio.py), ``running`` while its
            positions are analysed (the page polls with &poll=1); /api/portfolio/ai?k=KEY → its AI verdict with the
            generation metrics; /api/portfolio/deepdive?k=KEY → its Portfolio Deep Dive Prompt;
            /api/portfolio/backtest?k=KEY → its 5Y backtest against VOO / QQQ / SCHD / SMH / IGV (ui/backtest.py)."""
            pf = app.portfolio
            if pf is None:
                return self.send_error_json(HTTPStatus.NOT_FOUND, "search disabled")
            from ui.portfolio import KEY_RE, PortfolioError, parse_positions
            if path.endswith(("/ai", "/deepdive", "/backtest")):
                key = query.get("k", [""])[0]
                if not KEY_RE.match(key):
                    return self.send_error_json(HTTPStatus.BAD_REQUEST, "invalid portfolio key")
                if path.endswith("/ai"):
                    snap = pf.request_ai(key, client=self.client_ip() if app.public else None)
                    if snap.get("status") == "busy":
                        self._reason = snap["reason"]
                        return self._send(HTTPStatus.TOO_MANY_REQUESTS, to_json(snap),
                                          "application/json; charset=utf-8",
                                          extra={"Retry-After": str(snap["retry_after"])})
                    return self.send_json(snap)
                dd = pf.backtest(key) if path.endswith("/backtest") else pf.deep_dive(key)
                if dd is None:
                    return self.send_error_json(HTTPStatus.NOT_FOUND, "analyze this portfolio first")
                return self.send_json(dd)
            try:
                positions = parse_positions(query.get("p", [""])[0][:2000], query.get("m", ["pct"])[0])
            except PortfolioError as e:
                return self.send_error_json(HTTPStatus.BAD_REQUEST, str(e))
            snap = pf.analyze(positions, poll=query.get("poll", ["0"])[0] == "1",
                              client=self.client_ip() if app.public else None)
            self.send_json(snap)

        def route_portfolio_plot(self, name):
            """/portfolio/KEY.png = the X-ray donut (lightbox), /portfolio/KEY.jpg = its preview."""
            if app.portfolio is None or not name.endswith((".png", ".jpg")):
                return self.send_error_json(HTTPStatus.NOT_FOUND, "not found")
            path = app.portfolio.plot_path(name[:-4], preview=name.endswith(".jpg"))
            if not path:
                return self.send_error_json(HTTPStatus.NOT_FOUND, "no chart")
            return self.send_file(path, "private, max-age=86400")

        def route_tv(self, rest, query):
            """The trading view: /api/tv/SYM?i=CODE&s=SID (candles + indicators, gzip JSON) and /api/tv/release?s=SID
            (the page closed its chart: its place goes to the next viewer)."""
            if app.tv is None:
                return self.send_error_json(HTTPStatus.NOT_FOUND, "trading view disabled")
            sid = query.get("s", [""])[0]
            if sid and not tradingview.SID_RE.match(sid):
                return self.send_error_json(HTTPStatus.BAD_REQUEST, "invalid viewer id")
            if rest == "release":
                app.tv.release(self.client_ip(), sid)
                return self.send_json({"ok": True})
            sym, _, sub = rest.strip().partition("/")
            sym = sym.upper()
            if not TICKER_RE.match(sym) or sub not in ("", "live"):
                return self.send_error_json(HTTPStatus.BAD_REQUEST, "invalid ticker symbol")
            if sub == "live":  # the live last candle
                r = app.tv.live(sym, ip=self.client_ip(), sid=sid, ext=query.get("x", ["0"])[0] == "1")
            else:
                    r = app.tv.chart(sym, query.get("i", [tvdata.DEFAULT_INTERVAL])[0], ip=self.client_ip(), sid=sid,
                                 if_none_match=self.headers.get("If-None-Match"), ext=query.get("x", ["0"])[0] == "1")
            extra = dict(r.headers)
            if r.status in (200, 304) and r.etag:
                extra.update(ETag=r.etag, Vary="Accept-Encoding")
            if r.status == 304:
                self.send_response(HTTPStatus.NOT_MODIFIED)
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-cache")
                for k, v in list(security_headers.items()) + list(extra.items()):
                    self.send_header(k, v)
                self.end_headers()
                return
            if r.status != 200:
                self._reason = r.reason if r.status == 429 else None  # a refusal (stats page); Yahoo's trouble isn't
                if r.retry_after:
                    extra["Retry-After"] = str(r.retry_after)
                payload = {"error": r.error, "status": r.status}
                if r.retry_after:
                    payload["retry_after"] = r.retry_after
                return self._send(r.status, to_json(payload), "application/json; charset=utf-8", extra=extra)
            gz = "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
            if gz:
                extra["Content-Encoding"] = "gzip"
            # no-cache: the browser keeps the chart and revalidates it (304 while the series is unchanged)
            self._send(HTTPStatus.OK, r.body(gz), "application/json; charset=utf-8", cache="no-cache", extra=extra)

        def route_ai_stream(self, sym):
            """Server-Sent Events: the AI overview token by token, with TTFT / tok/s metrics."""
            from ui.jobs import AI_STREAMS_FULL  # loaded with app.jobs already
            events = app.jobs.ai_events(sym, client=self.client_ip() if app.public else None)
            if events is None:
                return self.send_error_json(HTTPStatus.NOT_FOUND, "no AI overview in progress")
            if events is AI_STREAMS_FULL:  # the page falls back to polling /ai, which carries the live text too
                self._reason = "ai_streams"
                return self._send(HTTPStatus.TOO_MANY_REQUESTS,
                                  to_json({"error": "too many live AI streams — following by polling instead",
                                           "status": 429}), "application/json; charset=utf-8",
                                  extra={"Retry-After": "10"})
            try:
                self._stream_ai(events)
            finally:
                events.close()

        def _stream_ai(self, events):
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")  # no Content-Length: the body ends when we close
            for k, v in security_headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.close_connection = True
            if self.command == "HEAD":
                return
            self.wfile.write(b"retry: 2000\n\n")
            for event, data in events:
                if event == "ping":
                    chunk = b": ping\n\n"
                else:
                    chunk = b"event: " + event.encode("ascii") + b"\ndata: " + to_json(data) + b"\n\n"
                self.wfile.write(chunk)
                self.wfile.flush()

        def route_suggest(self, query):
            """/api/suggest?q=micro → up to 8 {ticker, name, match, cached?}, best first (ui/names.py). A name
            maps to its ticker; the page then looks the ticker up as usual, so today's cache answers it."""
            if app.jobs is None:
                return self.send_error_json(HTTPStatus.NOT_FOUND, "not found")
            q = (query.get("q") or [""])[0]
            cached = lambda t: app.jobs.lookup(t)  # noqa: E731 (no side effects: a peek, never a lookup)
            results = app.names.search(q, cached=cached) if len(q) <= 60 else []
            self._send(HTTPStatus.OK, to_json({"q": q, "results": results, "names": app.names.size}),
                       "application/json; charset=utf-8", cache="private, max-age=60")

        def link_meta(self, query):
            """The page's link preview tags (ui/cards.py): absolute URLs on the Host this request came to (the
            guard has vetted it), https behind the --public tunnel."""
            base = cards.origin(self.headers.get("Host"), https=app.public)
            if base is None:
                return ""
            lookup = app.jobs.lookup if app.jobs is not None else None
            try:
                return cards.link_meta(base, query, lookup=lookup, scans=app.scans, ticker_re=TICKER_RE)
            except Exception as e:  # a card must never break the page
                sys.stderr.write(f"⚠️  link preview: {type(e).__name__}: {e}\n")
                return ""

        def route_card(self, name):
            """/card/SYM.jpg = a ticker's link preview image from today's cached analysis (never starts one),
            /card/home.jpg = the portal's. Public and embeddable: crawlers and chat apps fetch it."""
            if not name.endswith(".jpg"):
                return self.send_error_json(HTTPStatus.NOT_FOUND, "not found")
            sym = name[:-4].upper()
            if sym == "HOME":
                key, render = ("", "home"), lambda: cards.render_generic()
            elif TICKER_RE.match(sym):
                entry = app.jobs.lookup(sym) if app.jobs is not None else None
                key, render = (sym, cards.card_version(entry)), lambda: cards.render_ticker(sym, entry)
            else:
                return self.send_error_json(HTTPStatus.NOT_FOUND, "not found")
            body = app.cards.get(key, render)
            self._send(HTTPStatus.OK, body, "image/jpeg", cache="public, max-age=3600",
                       extra={"Cross-Origin-Resource-Policy": "cross-origin"})

        def route_plot(self, name):
            """/plots/SYM.png = full 300-dpi chart (lightbox), /plots/SYM.jpg = inline preview."""
            if app.jobs is None or not name.endswith((".png", ".jpg")):
                return self.send_error_json(HTTPStatus.NOT_FOUND, "not found")
            sym = name[:-4].upper()
            if not TICKER_RE.match(sym):
                return self.send_error_json(HTTPStatus.NOT_FOUND, "not found")
            path = app.jobs.plot_path(sym, preview=name.endswith(".jpg"))
            if not path:
                return self.send_error_json(HTTPStatus.NOT_FOUND, "no plot yet")
            return self.send_file(path, "private, max-age=86400")

        def route_scan_image(self, rest):
            """/scans/KIND/NAME.png = archived chart (lightbox), /scans/KIND/NAME.jpg = smaller preview.
            URLs carry ?v=<scan version>, so a browser may keep them; next week's scan gets a new URL."""
            kind, _, name = rest.partition("/")
            path = app.scans.image_path(kind, name)
            if not path:
                return self.send_error_json(HTTPStatus.NOT_FOUND, "not found")
            return self.send_file(path, "public, max-age=604800")

    return Handler


_REFUSED = set()


class StatsApp:
    """The stats server's state: the portal's recorder. The stats page has the portal's LAN guard (never
    the --public one), and its own requests are not recorded."""
    public = False
    stats = None

    def __init__(self, settings, recorder):
        self.settings, self.recorder = settings, recorder


def make_stats_handler(app):
    """The stats page: the portal's handler (guard, static files, headers) with its own routes."""
    settings = app.settings

    class StatsHandler(make_handler(app)):
        server_version = "LynchPinStats/1.0"

        def _guard(self):
            """LAN / Tailscale clients only. With --public, cloudflared runs on this machine and connects from
            loopback, so loopback is refused; anything carrying Cloudflare's headers is refused in any mode.
            The stats page stays off the internet even if a tunnel is pointed at it."""
            ip = _ip(self.client_address[0])
            if settings.public and (ip is None or ip.is_loopback):
                return self._refuse("LAN / Tailscale only",
                                    f"with --public, loopback is the tunnel's: open http://<lan-ip>:{settings.stats_port}")
            if self.headers.get("CF-Connecting-IP") or self.headers.get("CF-Ray"):
                return self._refuse("not through a tunnel", "the stats page is for the LAN / Tailscale only")
            return super()._guard()

        def route(self, path, query):
            if path in ("/", "/index.html"):
                return self.send_page("stats.html")
            if path == "/api/stats":
                try:
                    days = int(query.get("days", [app.recorder.retention_days])[0])
                except ValueError:
                    return self.send_error_json(HTTPStatus.BAD_REQUEST, "days must be a number")
                return self.send_json(dict(app.recorder.summary(days), mode="public" if settings.public else "lan",
                                           portal_port=None if settings.public else settings.port))
            if path.startswith("/static/") or path == "/favicon.ico":
                return super().route(path, query)
            return self.send_error_json(HTTPStatus.NOT_FOUND, "not found")

    return StatsHandler


def start_stats_server(settings, recorder):
    """The stats page on all interfaces, port ``settings.stats_port`` (LAN / Tailscale clients only), in a
    thread. Returns the server, or None when the port can't be bound (the portal runs on without it)."""
    try:
        httpd = PortalServer((settings.stats_bind_host, settings.stats_port),
                             make_stats_handler(StatsApp(settings, recorder)))
    except OSError as e:
        hint = (" (ports below 1024 need root on Linux, and on macOS too for one address (--stats-host): try "
                "--stats-port 8190)") if isinstance(e, PermissionError) else ""
        print(f"⚠️  stats page not started on port {settings.stats_port}: {e.strerror or e}{hint}", flush=True)
        return None
    threading.Thread(target=httpd.serve_forever, name="lynch-stats-http", daemon=True).start()
    return httpd


class PortalServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    # Listen backlog. socketserver's default of 5 overflows when a page load or a few devices open many
    # connections at once; dropped SYNs are retried after 1-3 s. (The OS may cap it, e.g. somaxconn.)
    request_queue_size = 128

    def handle_error(self, request, client_address):
        """A phone locking or a tab closing mid-request is not an error worth a traceback."""
        if isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError, TimeoutError,
                                          ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


def build_app(settings, with_search=True, with_ai=True):
    jobs = llm = stats = None
    if settings.stats_enabled:
        from ui.stats import StatsRecorder
        stats = StatsRecorder(settings.stats_path, retention_days=settings.stats_days,
                              visitor_days=settings.stats_visitor_days)
    gemini = cache_llm = None
    if with_ai:
        try:
            from ui.llm import LocalLLMClient
            llm = LocalLLMClient(settings)
        except ImportError:
            llm = None
    if llm is not None:
        from ui.gemini import GeminiClient
        gemini = GeminiClient.from_settings(settings)  # None without GEMINI_API_KEY or with --no-gemini
        if settings.cache_llm_base_url:
            from ui.llm import CacheLLMClient
            cache_llm = CacheLLMClient(settings)  # the nightly pre-cache's model (--cache-llm-url)
    if with_search:
        try:
            from ui.jobs import JobManager
            from ui.track import TrackRecord
            workers = settings.analysis_workers(with_ai=llm is not None)
            fmp = None
            if settings.public and settings.enrich_enabled:
                from ui.fmp_budget import FmpBudget
                fmp = FmpBudget(settings.fmp_budget_path, settings.fmp_limit)
            jobs = JobManager(settings, llm=llm, workers=workers, processes=workers > 1,
                              # --no-ai: a cached ticker stays cached for the day (no ↻ Refresh, and ?refresh=1 is
                              # ignored), so lookups can't re-spend Yahoo / FMP on it
                              allow_refresh=llm is not None,
                              max_per_client=settings.visitor_analyses if settings.public else None,  # --public: per visitor
                              stats=stats, gemini=gemini, cache_llm=cache_llm,
                              # --public: ↻ Refresh once a day per visitor and ticker, while the FMP budget lasts
                              refresh_once_per_client=settings.public, fmp_budget=fmp,
                              track=TrackRecord(os.path.join(settings.cache_dir, "track_record.sqlite3")))
        except ImportError:
            jobs = None
    if jobs is None:
        llm = None  # AI overview hangs off a ticker job
    tv = None
    if with_search and settings.tv:
        tv = tradingview.TradingView(settings, jobs=jobs, stats=stats)
    return PortalApp(settings, jobs=jobs, llm=llm, stats=stats, tv=tv)


def parse_args(argv=None):
    s = Settings()
    p = argparse.ArgumentParser(description="Lynch Pin Quant Portal (local web UI)")
    p.add_argument("--host", default=s.host, help="bind address (default 127.0.0.1)")
    p.add_argument("--port", type=int, default=s.port)
    p.add_argument("--allow-net", action="append", default=[], metavar="CIDR",
                   help="extra client network(s) beyond private LAN + Tailscale (repeatable, comma-separated)")
    p.add_argument("--allow-host", action="append", default=[], metavar="NAME",
                   help="extra Host name(s) to accept, e.g. a reverse-proxy name (repeatable)")
    p.add_argument("--lan", action="store_true", default=s.lan,
                   help="listen on all interfaces so phones on the same private network can connect")
    p.add_argument("--llm-url", default=s.llm_base_url,
                   help="the online model's OpenAI-compatible base URL (default: port 8000 of LYNCH_SWITCHBOARD, "
                        "Muse Glimmer 1.5; without it LM Studio's http://127.0.0.1:1234)")
    p.add_argument("--llm-model", default=s.llm_model,
                   help="model id (default glimmer_1_5 with LYNCH_SWITCHBOARD; '' = the first model "
                        "the server lists)")
    p.add_argument("--cache-llm-url", default=s.cache_llm_base_url, metavar="URL",
                   help="the nightly pre-cache's model: its AI overviews are written there with --cache-llm-reasoning "
                        "and --precache-parallel streams, then --llm-url is primed again (default: port 8000 of "
                        "LYNCH_SWITCHBOARD, Muse Glimmer 1.5; '' = the online model)")
    p.add_argument("--cache-llm-model", default=s.cache_llm_model,
                   help="model id at --cache-llm-url (default glimmer_1_5 with LYNCH_SWITCHBOARD; "
                        "'' = the first model it lists)")
    p.add_argument("--cache-llm-reasoning",
                   choices=("off", "on", "none", "low", "medium", "high", "xhigh"),
                   default=s.cache_llm_reasoning if s.cache_llm_reasoning in ("off", "on", "none", "low", "medium",
                                                                              "high", "xhigh") else "xhigh",
                   help="thinking effort for nightly pre-cache overviews (default xhigh)")
    p.add_argument("--no-cache-llm", action="store_true", help="the online model writes the pre-cache's overviews too")
    p.add_argument("--llm-ctx", type=int, default=s.llm_ctx, help="context window in tokens (default 65536)")
    p.add_argument("--llm-max-tokens", type=int, default=s.llm_max_tokens)
    p.add_argument("--llm-reasoning", choices=("off", "on", "none", "low", "medium", "high", "xhigh"),
                   default=s.llm_reasoning if s.llm_reasoning in ("off", "on", "none", "low", "medium", "high",
                                                                  "xhigh") else "low",
                   help="thinking for reasoning models: off/none sends reasoning_effort=none, low..xhigh sends that "
                        "effort, on uses server default (default low)")
    p.add_argument("--llm-parallel", type=int, default=s.llm_parallel,
                   help=f"AI overviews generated at once (default {s.llm_parallel}: the switchboard admits 4 per Splash "
                        "model; see ui/README.md, Local AI tuning)")
    p.add_argument("--llm-autoload", action="store_true", default=s.llm_autoload,
                   help="ask LM Studio to load the model with --llm-ctx before the first request")
    p.add_argument("--llm-rpm", type=int, default=s.llm_rpm, metavar="N",
                   help=f"low watermark: AI overviews a minute the local model is given (default {s.llm_rpm}: "
                        "Muse Glimmer 1.5 on Splash 1.9.0 with --llm-reasoning low and --llm-parallel 4; 18 at off; "
                        "6 for Looped Qwen4-35B-A3B at low, 20 at off). Above it, Gemini; above --llm-rpm + "
                        "--gemini-rpm, the Quick overview with a Retry AI button")
    p.add_argument("--gemini-model", default=s.gemini_model,
                   help="Gemini model for overviews above the low watermark (default gemini-flash-lite-latest; "
                        "needs GEMINI_API_KEY)")
    p.add_argument("--gemini-rpm", type=int, default=s.gemini_rpm, metavar="N",
                   help="Gemini overviews a minute (default 15, the free tier's limit per model)")
    p.add_argument("--gemini-rpd", type=int, default=s.gemini_rpd, metavar="N",
                   help="Gemini overviews per Pacific day (default 975: room for the daily scans' backup tier)")
    p.add_argument("--no-gemini", action="store_true", help="local model only: no Gemini offload")
    p.add_argument("--cache-size", type=int, default=s.cache_capacity, help="tickers cached per day (default 2500)")
    p.add_argument("--enrich", choices=("auto", "on", "off"), default=s.enrich,
                   help="FMP growth enrichment: auto = on when FMP_API_KEY is set (default auto)")
    p.add_argument("--fmp-limit", type=int, default=s.fmp_limit, metavar="N",
                   help="FMP requests the portal may make in any rolling 24 h (default 240: the free plan's 250 a "
                        "day minus 10 for the daily scans); past it lookups are not enriched")
    p.add_argument("--precache", type=int, default=s.precache, metavar="N",
                   help="right after the cache resets at midnight, analyse the N most looked-up tickers of the "
                        "last 30 days (--precache-parallel at a time) with AI overviews by --cache-llm-url "
                        "(default 50; 0 = off; needs the stats page, i.e. --lan or --public)")
    p.add_argument("--precache-parallel", type=int, default=s.precache_parallel, metavar="N",
                   help=f"tickers warmed at once by the nightly pre-cache (default {s.precache_parallel}: matches "
                        "the switchboard's 4-stream batch)")
    p.add_argument("--benchmark", default=s.benchmark, help="index for the 6M edge backtest (default SPY)")
    p.add_argument("--edge", action="store_true", default=s.edge,
                   help="run the 6M directional edge backtest for each ticker (off by default: ~2.5 s of CPU a lookup)")
    p.add_argument("--no-ai", action="store_true", help="disable the AI overview")
    p.add_argument("-v", "--verbose", action="store_true", default=s.verbose,
                   help="show the model name, token counts, thinking setting and cache chip on the page "
                        "(default: only an AI on/off dot)")
    p.add_argument("--public", action="store_true", default=s.public,
                   help="serve the internet through a tunnel on this machine (e.g. cloudflared → localhost): any "
                        f"Host name, visitor IPs from CF-Connecting-IP, {s.visitor_analyses} analyses at a time per visitor "
                        "(LYNCH_UI_VISITOR_ANALYSES), "
                        "no /api/cache. The portal listens on loopback only (not with --lan); the stats page "
                        "(--stats-port) answers LAN / Tailscale clients only")
    p.add_argument("--social-read-at", default=s.social_read_at, metavar="HH:MM",
                   help="time of the daily Latest on X read, Pacific time (LYNCH_UI_SOCIAL_TZ; default 09:00, "
                        "before the 1 PM scan posts)")
    p.add_argument("--valuation-at", default=s.valuation_at, metavar="HH:MM",
                   help="time of the US stock market valuation refresh, Pacific time (LYNCH_UI_VALUATION_TZ): the "
                        "Shiller PE each weekday (default 18:00, after the close and the 1 PM scan); the S&P 500 "
                        "forward PEG is swept on Sunday mornings")
    p.add_argument("--no-valuation", action="store_true",
                   help="no US stock market valuation section (no Shiller PE fetch, no nightly S&P 500 sweep)")
    p.add_argument("--stats-port", type=int, default=s.stats_port,
                   help="port of the stats page, with --lan or --public, for LAN / Tailscale clients only "
                        "(default 190)")
    p.add_argument("--stats-host", default=s.stats_host, metavar="ADDR",
                   help="address the stats page listens on (default: all interfaces); this machine's Tailscale IP "
                        "(tailscale ip -4) keeps it off the Wi-Fi a laptop is on")
    p.add_argument("--no-stats", action="store_true", help="no stats page and nothing recorded for it")
    p.add_argument("--tv-viewers", type=int, default=s.tv_viewers, metavar="N",
                   help=f"people who may have the trading view (per-ticker chart) open at once (default {s.tv_viewers}, "
                        "from the benchmark in ui/README.md; 0 = no limit)")
    p.add_argument("--no-tv", action="store_true", help="no trading view (per-ticker chart)")
    p.add_argument("--tv-live", type=int, default=s.tv_live, metavar="N",
                   help=f"people who may use the trading view's live last candle at once (default {s.tv_live}; each live "
                        "ticker costs up to 30 Yahoo requests a minute)")
    p.add_argument("--tv-yahoo-rpm", type=int, default=s.tv_yahoo_rpm, metavar="N",
                   help=f"Yahoo requests the trading view may make a minute (default {s.tv_yahoo_rpm}; 0 = no budget): "
                        "the lookups' share of Yahoo stays theirs")
    p.add_argument("--workers", type=int, default=s.workers,
                   help="tickers analysed at the same time, one process each (default 0 = auto: "
                        f"1 with the AI overview, {CPU_WORKERS} without, fewer if free RAM is short)")
    a = p.parse_args(argv)
    s.host, s.port, s.lan = a.host, a.port, a.lan
    s.llm_base_url, s.llm_model, s.llm_ctx = a.llm_url.rstrip("/"), a.llm_model, a.llm_ctx
    s.cache_llm_base_url = "" if a.no_cache_llm else a.cache_llm_url.strip().rstrip("/")
    s.cache_llm_model = a.cache_llm_model
    s.cache_llm_reasoning = a.cache_llm_reasoning
    s.llm_max_tokens, s.llm_autoload, s.llm_reasoning = a.llm_max_tokens, a.llm_autoload, a.llm_reasoning
    s.llm_parallel = max(1, a.llm_parallel)
    s.llm_rpm = max(0, a.llm_rpm)
    s.gemini = s.gemini and not a.no_gemini
    s.gemini_model, s.gemini_rpm, s.gemini_rpd = a.gemini_model, max(0, a.gemini_rpm), max(0, a.gemini_rpd)
    s.cache_capacity, s.benchmark = max(1, a.cache_size), a.benchmark.upper()
    s.edge = a.edge
    s.enrich = a.enrich
    s.fmp_limit = max(0, a.fmp_limit)
    s.precache = max(0, a.precache)
    s.precache_parallel = max(1, a.precache_parallel)
    s.workers = max(0, a.workers)
    s.tv, s.tv_viewers, s.tv_yahoo_rpm = s.tv and not a.no_tv, max(0, a.tv_viewers), max(0, a.tv_yahoo_rpm)
    s.tv_live = max(0, a.tv_live)
    s.public = a.public
    s.verbose = a.verbose
    s.stats, s.stats_port, s.stats_host = s.stats and not a.no_stats, a.stats_port, a.stats_host.strip()
    if s.stats_enabled and s.stats_port == s.port:
        p.error("--stats-port must differ from --port")
    try:
        from zoneinfo import ZoneInfo
        from ui.socials import parse_hhmm
        parse_hhmm(a.social_read_at)
        ZoneInfo(s.social_tz)
    except (ValueError, KeyError) as e:
        p.error(f"--social-read-at: {e}")
    s.social_read_at = a.social_read_at
    try:
        parse_hhmm(a.valuation_at)
        ZoneInfo(s.valuation_tz)
    except (ValueError, KeyError) as e:
        p.error(f"--valuation-at: {e}")
    s.valuation, s.valuation_at = s.valuation and not a.no_valuation, a.valuation_at
    if s.public and (s.lan or s.host not in LOOPBACK_HOSTS):
        p.error("--public listens on 127.0.0.1 only (the tunnel runs on this machine): drop --lan / --host")
    return s, a


def _lan_addresses():
    """This machine's LAN and Tailscale addresses (UDP connect sends no packet; it only picks the
    interface that would route to the target: a private LAN address, and Tailscale's MagicDNS IP)."""
    import socket
    addrs = set()
    for target in ("10.255.255.255", "100.100.100.100"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((target, 1))
                addrs.add(s.getsockname()[0])
        except OSError:
            pass
    return sorted(a for a in addrs if is_local_client(a) and not a.startswith("127."))


def _interrupt(signum, frame):
    raise KeyboardInterrupt  # SIGTERM (kill, launchd) stops like Ctrl-C: the finally block flushes the stats


def main(argv=None):
    settings, args = parse_args(argv)
    signal.signal(signal.SIGTERM, _interrupt)
    bad = netguard.allow(args.allow_net, args.allow_host)
    bad += netguard.parse_nets([os.environ.get("LYNCH_UI_ALLOWED_NETS", "")])[1]
    if bad:
        print(f"⚠️  ignoring invalid network(s): {', '.join(bad)} (expected CIDR like 100.0.0.0/8)", flush=True)
    app = build_app(settings, with_ai=not args.no_ai)
    httpd = PortalServer((settings.bind_host, settings.port), make_handler(app))
    stats_httpd = start_stats_server(settings, app.stats) if app.stats is not None else None
    print(f"📈 Lynch Pin Quant Portal on http://{settings.bind_host}:{settings.port}", flush=True)
    lan_addrs = _lan_addresses() if settings.lan or stats_httpd is not None else []
    if stats_httpd is not None:
        where = os.path.relpath(settings.stats_path, REPO_ROOT)
        print(f"📊 Stats page on http://{settings.stats_bind_host}:{settings.stats_port} (LAN / Tailscale only"
              f"{', never through the tunnel' if settings.public else ''}; rolling {settings.stats_days}-day window "
              f"in {settings.stats_path if where.startswith('..') else where})", flush=True)
        for a in [settings.stats_host] if settings.stats_host else lan_addrs:
            print(f"   📊 stats: http://{a}:{settings.stats_port} {'over Tailscale' if a.startswith('100.') else 'on your Wi-Fi'}",
                  flush=True)
    if settings.lan:
        print("⚠️  --lan: listening on ALL interfaces with NO authentication. Any device on your private "
              "network or tailnet can use the portal (public IPs and foreign Host headers are refused).", flush=True)
        for a in lan_addrs:
            where = "over Tailscale" if a.startswith("100.") else "on your Wi-Fi"
            print(f"   📱 open http://{a}:{settings.port} {where}", flush=True)
    if settings.public:
        hosts = netguard.extra_allowed()[1]
        print(f"🌐 --public: only the local tunnel can connect; "
              f"{'Host ' + ', '.join(hosts) + ' (or this machine)' if hosts else 'any Host name (--allow-host narrows it)'}; "
              f"visitor IPs from CF-Connecting-IP; {settings.visitor_analyses} analyses at a time per visitor; /api/cache "
              "off; requests with a body refused. No login: put Cloudflare Access in front to restrict who can use it.", flush=True)
    nets, hosts = netguard.extra_allowed()
    if nets or hosts:
        print(f"🔓 Also allowing: {', '.join(nets + hosts)}", flush=True)
    if app.jobs is not None:
        print(f"📈 Growth enrichment: {'on, up to ' + str(settings.fmp_limit) + ' FMP requests per 24 h' if settings.enrich_enabled else 'off'}", flush=True)
        print(f"📈 Analysis workers: {app.jobs.workers}"
              f"{' (one process each)' if app.jobs.processes else ''}"
              f"{' (the AI model runs on this machine; --workers to change)' if settings.workers == 0 and app.jobs.workers == 1 and app.llm is not None else ''}",
              flush=True)
        free = available_mb()
        if settings.workers == 0 and 1 < app.jobs.workers < CPU_WORKERS and free is not None:
            print(f"⚠️  only {free} MB of RAM free: {app.jobs.workers} workers instead of {CPU_WORKERS} "
                  f"(~{WORKER_MB} MB each). Free memory (e.g. unload the LM Studio model) or set --workers.",
                  flush=True)
    if app.tv is not None:
        why = tvdata.native_unavailable_reason()
        print(f"📈 Trading view: up to {settings.tv_viewers or 'any number of'} viewers at once, "
              f"{settings.tv_yahoo_rpm or 'unlimited'} Yahoo requests a minute, {app.tv.fetch_workers} at a time; bars built "
              f"{'natively (ui/native)' if why is None else 'in Python (' + why + ')'}", flush=True)
    if app.jobs is not None:
        app.names.start()  # company names for the search box: the cached SEC list, refreshed weekly in the background
    precacher = None
    if app.jobs is not None and app.stats is not None and settings.precache:
        from ui.precache import Precacher
        precacher = app.precacher = Precacher(app.jobs, app.stats, settings.precache,
                                              parallel=settings.precache_parallel).start()
        cache = app.jobs.cache_llm
        how = f"{settings.precache_parallel} at a time" if settings.precache_parallel > 1 else "one at a time"
        print(f"🌙 Pre-cache: each night after the cache resets, the {settings.precache} most looked-up tickers "
              f"of the last 30 days{' with their AI overviews' if app.llm is not None else ''}, {how}"
              + (f"; overviews by {cache.settings.llm_base_url} model={cache.settings.llm_model or '(auto)'} "
                 f"reasoning={cache.settings.llm_reasoning} (--cache-llm-url), then the online model is primed again"
                 if cache is not None else ""),
              flush=True)
    if app.valuation is not None:
        print(f"📉 Market valuation: the Shiller PE each weekday at {settings.valuation_at}, the S&P 500 forward PEG "
              f"(one constituent at a time) each Sunday at 08:00, {settings.valuation_tz}; now if a run was missed",
              flush=True)
    if app.llm is not None:
        print(f"🧠 AI: {settings.llm_base_url} model={settings.llm_model or '(auto)'} ctx={settings.llm_ctx} "
              f"reasoning={settings.llm_reasoning} parallel={settings.llm_parallel}", flush=True)
        g = app.jobs.gemini if app.jobs is not None else None
        if g is not None:
            b = g.budget.status()
            print(f"🧠 Inference queue: local up to {settings.llm_rpm}/min, then Gemini {g.model_id} up to "
                  f"{settings.gemini_rpm}/min ({b['today']}/{settings.gemini_rpd} used today, Pacific), then the "
                  f"Quick overview (high watermark {app.jobs.inference.high}/min)", flush=True)
        else:
            why = "--no-gemini" if not settings.gemini else "GEMINI_API_KEY not set"
            print(f"🧠 Inference queue: local up to {settings.llm_rpm}/min, then the Quick overview "
                  f"(no Gemini offload: {why})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        if stats_httpd is not None:
            stats_httpd.shutdown()
            stats_httpd.server_close()
        if precacher is not None:
            precacher.stop()
        if app.valuation is not None:
            app.valuation.stop()
        if app.jobs is not None:
            app.jobs.shutdown()
        if app.tv is not None:
            app.tv.shutdown()
        if app.stats is not None:
            app.stats.close()  # writes the last minutes


if __name__ == "__main__":
    main()
