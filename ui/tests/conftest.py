import http.server
import os
import socketserver
import sys

import matplotlib

matplotlib.use("Agg")

# Speed up test HTTP server teardown (stdlib defaults to 0.5 s poll_interval) and skip
# reverse-DNS socket.getfqdn("127.0.0.1") calls that can stall for 60 s on macOS.
_ORIG_SERVE_FOREVER = socketserver.BaseServer.serve_forever


def _fast_serve_forever(self, poll_interval=0.01):
    return _ORIG_SERVE_FOREVER(self, poll_interval=poll_interval)


def _fast_server_bind(self):
    socketserver.TCPServer.server_bind(self)
    host, port = self.server_address[:2]
    self.server_name = host if host in ("127.0.0.1", "localhost", "::1") else http.server.socket.getfqdn(host)
    self.server_port = port


socketserver.BaseServer.serve_forever = _fast_serve_forever
http.server.HTTPServer.server_bind = _fast_server_bind

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)


import pytest  # noqa: E402


def _apply_clean_env(mp):
    for k in list(os.environ):
        if k.startswith(("LYNCH_UI_", "LYNCH_LLM_", "LYNCH_CACHE_LLM_", "LYNCH_GEMINI")) or k in ("FMP_API_KEY",
                                                                                                "GEMINI_API_KEY"):
            mp.delenv(k, raising=False)  # never call the real Gemini from a test
    # nor the Mac mini's switchboard: set but empty, so ui.config doesn't read it from the venvs' activate scripts
    # (the LLM defaults are then LM Studio on 127.0.0.1 and no pre-cache model; test_ai.py covers the switchboard's)
    mp.setenv("LYNCH_SWITCHBOARD", "")
    # never read the real posting tokens or call X / Threads from a test (test_socials.py uses fakes)
    mp.setenv("LYNCH_UI_SOCIALS", "0")
    # nor fetch the Shiller PE or sweep the S&P 500 on Yahoo (test_valuation.py uses fakes)
    mp.setenv("LYNCH_UI_VALUATION", "0")
    # the 6M edge is off by default; the tests exercise the full pipeline (test_analysis_edge_off covers the default)
    mp.setenv("LYNCH_UI_EDGE", "1")


@pytest.fixture(scope="session", autouse=True)
def _session_clean_env():
    """Apply clean env defaults before module-scoped fixtures run as well."""
    mp = pytest.MonkeyPatch()
    _apply_clean_env(mp)
    yield
    mp.undo()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """A developer's shell (LYNCH_UI_LAN=1, a custom LLM URL...) must not change test results."""
    _apply_clean_env(monkeypatch)


@pytest.fixture(autouse=True)
def _clean_cli_allowlists(monkeypatch):
    from ui import netguard
    monkeypatch.setattr(netguard, "_CLI_NETS", [])
    monkeypatch.setattr(netguard, "_CLI_HOSTS", set())
