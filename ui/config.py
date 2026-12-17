"""Runtime settings for the Lynch Pin web UI (env vars, overridable from the CLI)."""
import ipaddress
import os
import re
import shlex
import urllib.parse
from dataclasses import dataclass, field

UI_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(UI_DIR)

# Git-ignored activate scripts whose `export NAME=value` lines hold this machine's keys and addresses (portal's venv first)
LOCAL_ENV_FILES = (os.path.join(REPO_ROOT, "venv-portal", "bin", "activate"),
                   os.path.join(REPO_ROOT, "venv", "bin", "activate"))


def local_env(name, files=None):
    """``name`` from the environment (even empty), else from the first ``export name=value`` line of ``files``
    (default LOCAL_ENV_FILES), else ""."""
    if name in os.environ:
        return os.environ[name].strip()
    for path in LOCAL_ENV_FILES if files is None else files:
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    m = re.match(r"^\s*export\s+" + re.escape(name) + r"=(.*)$", line)
                    if m:
                        try:
                            val = shlex.split(m.group(1))
                        except ValueError:
                            continue
                        return val[0].strip() if val else ""
        except OSError:
            pass
    return ""


def switchboard():
    """The Mac mini M6's inference switchboard (github.com/duman190/inference-switchboard), e.g. ``http://<its Tailscale
    IP>``: one model in memory at a time, picked by port. 8001: Looped Qwen4-35B-A3B (default_t3) on Splash (4 streams),
    the online model (reasoning low, 6/min) and nightly pre-cache model (reasoning xhigh, 4 at a time, zero model
    swaps). Set ``LYNCH_SWITCHBOARD`` in the environment or a git-ignored activate script, never in the repo. Unset:
    LM Studio on this machine, as before."""
    return local_env("LYNCH_SWITCHBOARD").rstrip("/")


def _llm_default(env, on_switchboard, otherwise):
    if env in os.environ:
        return os.environ[env]
    sb = switchboard()
    return on_switchboard.format(sb=sb) if sb else otherwise


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_bool(name, default=False):
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


# Analysis workers when the AI overview is off (or set explicitly via --workers): each one is a process
# analysing one ticker at a time. A cold lookup is mostly waiting on Yahoo / SEC, so multiple workers keep
# throughput high (M1 8-core: 10–12 workers ≈ 201–209 cold tickers/min; M6 Mac mini co-located with Splash
# 1.8.1: 4 workers ≈ 374 cold tickers/min plain / 327 with --home, 2 workers ≈ 182/min)...
CPU_WORKERS = min(16, max(2, (os.cpu_count() or 4) * 2))
# ...as long as they fit in RAM: a worker is ~155 MB idle, ~200 MB mid-analysis. Once they swap, every
# stage slows down several times (a model loaded in LM Studio can hold most of an 8 GB Mac).
WORKER_MB = 200


def available_mb():
    """RAM available without swapping, in MB (None when psutil is missing)."""
    try:
        import psutil
    except ImportError:
        return None
    return psutil.virtual_memory().available // (1024 * 1024)


def auto_workers(free_mb=None):
    """Default workers: CPU_WORKERS, fewer when free RAM can't hold them (never below 2)."""
    free_mb = available_mb() if free_mb is None else free_mb
    if free_mb is None:
        return CPU_WORKERS
    return max(2, min(CPU_WORKERS, int(free_mb // WORKER_MB)))


def _enrich_mode(value):
    v = (value or "auto").strip().lower()
    if v in ("1", "true", "yes", "on"):
        return "on"
    if v in ("0", "false", "no", "off"):
        return "off"
    return "auto"


@dataclass
class Settings:
    # HTTP listener. Loopback by default; --lan opts into 0.0.0.0 (private-network clients only).
    host: str = field(default_factory=lambda: os.environ.get("LYNCH_UI_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: _env_int("LYNCH_UI_PORT", 8765))
    lan: bool = field(default_factory=lambda: _env_bool("LYNCH_UI_LAN"))
    # Served to the internet through a tunnel on this machine (e.g. cloudflared → 127.0.0.1): any Host
    # header, the visitor's IP from CF-Connecting-IP, visitor_analyses at a time per visitor, less metadata.
    public: bool = field(default_factory=lambda: _env_bool("LYNCH_UI_PUBLIC"))
    # -v: the page shows the local model's name, its token counts and thinking setting, and the cache
    # chip. Off by default: the header shows only "AI" with a green/red dot.
    verbose: bool = field(default_factory=lambda: _env_bool("LYNCH_UI_VERBOSE"))
    # Stats page (ui/stats.py): a second server with --lan or --public, on its own port, for LAN / Tailscale
    # clients only. It keeps a rolling window of stats_days days in cache_dir/stats.sqlite3, and
    # stats_visitor_days of DAU / MAU.
    stats: bool = field(default_factory=lambda: _env_bool("LYNCH_UI_STATS", True))
    stats_port: int = field(default_factory=lambda: _env_int("LYNCH_UI_STATS_PORT", 190))
    # The stats page's address: empty = all interfaces; one address, e.g. this machine's Tailscale IP, keeps it off
    # whatever Wi-Fi a laptop is on
    stats_host: str = field(default_factory=lambda: os.environ.get("LYNCH_UI_STATS_HOST", ""))
    stats_days: int = field(default_factory=lambda: _env_int("LYNCH_UI_STATS_DAYS", 30))
    stats_visitor_days: int = field(default_factory=lambda: _env_int("LYNCH_UI_STATS_VISITOR_DAYS", 365))

    # Local LLM (OpenAI-compatible: the switchboard, LM Studio...). Empty model = use the first model the server lists.
    # With LYNCH_SWITCHBOARD: Qwen4-35B-A3B on its port 8001; without: LM Studio on this machine, its first loaded model.
    llm_base_url: str = field(default_factory=lambda: _llm_default(
        "LYNCH_LLM_BASE_URL", "{sb}:8001", "http://127.0.0.1:1234"))
    llm_model: str = field(default_factory=lambda: _llm_default(
        "LYNCH_LLM_MODEL", "mlx-community/Qwen4-35B-A3B-4bit", ""))
    # The nightly pre-cache's model (ui/precache.py): its AI overviews are written on this endpoint instead, with its
    # own reasoning effort (cache_llm_reasoning, default xhigh) and concurrency (precache_parallel, default 4);
    # afterwards the online model above is primed again. Empty = the online model (same reasoning setting).
    # With LYNCH_SWITCHBOARD: Qwen4-35B-A3B on port 8001 at xhigh reasoning (zero model swaps, 4 streams at once).
    cache_llm_base_url: str = field(default_factory=lambda: _llm_default("LYNCH_CACHE_LLM_URL", "{sb}:8001", ""))
    cache_llm_model: str = field(default_factory=lambda: _llm_default(
        "LYNCH_CACHE_LLM_MODEL", "mlx-community/Qwen4-35B-A3B-4bit", ""))
    cache_llm_reasoning: str = field(
        default_factory=lambda: os.environ.get("LYNCH_CACHE_LLM_REASONING", "xhigh").strip().lower())
    llm_ctx: int = field(default_factory=lambda: _env_int("LYNCH_LLM_CTX", 65536))
    # Output budget incl. reasoning tokens of thinking models (the model stops as soon as it is done)
    llm_max_tokens: int = field(default_factory=lambda: _env_int("LYNCH_LLM_MAX_TOKENS", 8192))
    llm_timeout: int = field(default_factory=lambda: _env_int("LYNCH_LLM_TIMEOUT", 600))
    # Thinking models: "off"/"none" sends reasoning_effort="none", "low".."xhigh" sends that effort level
    # (retried without it if the server rejects the field), "on" leaves the server default. Default "low":
    # Looped Qwen4-35B-A3B (default_t3) with low reasoning delivers the sharpest Lynch prose and zero contradictions.
    llm_reasoning: str = field(default_factory=lambda: os.environ.get("LYNCH_LLM_REASONING", "low").strip().lower())
    # AI overviews streamed at once (one AI worker each). Splash and LM Studio batch parallel requests: more streams
    # raise total tokens/s but slow each stream down (see "Local AI tuning" in ui/README.md). 4: the switchboard
    # admits 4 requests per Splash model.
    llm_parallel: int = field(default_factory=lambda: _env_int("LYNCH_LLM_PARALLEL", 4))
    # Ask LM Studio to (JIT-)load the model with llm_ctx context before the first request.
    llm_autoload: bool = field(default_factory=lambda: _env_bool("LYNCH_LLM_AUTOLOAD"))
    # Inference queue (ui/inference_queue.py). Low watermark: AI overviews per minute the local model is given. 6 is
    # Looped Qwen4-35B-A3B (default_t3) on the M6's Splash 1.8.1 with --llm-reasoning low and --llm-parallel 4: a
    # 1-minute burst of 6 all finished within 51.3 s co-located on loopback (48.6 s over Tailscale; 8/min crossed at
    # 69.2–75.2 s; 18/min with reasoning=off at 54.0 s max; ui/README.md, "Benchmark: the M6 Mac mini"). Above it,
    # overviews go to Gemini up to gemini_rpm (high watermark = llm_rpm + gemini_rpm); above that, the Quick overview.
    llm_rpm: int = field(default_factory=lambda: _env_int("LYNCH_LLM_RPM", 6))
    # Gemini offload (ui/gemini.py): on when GEMINI_API_KEY is set. Free tier: 15 requests a minute per model
    # (Google's 429 names the quota); 975 a day leaves room for the daily scans' backup tier.
    gemini: bool = field(default_factory=lambda: _env_bool("LYNCH_GEMINI", True))
    gemini_model: str = field(default_factory=lambda: os.environ.get("LYNCH_GEMINI_MODEL", "gemini-flash-lite-latest"))
    gemini_rpm: int = field(default_factory=lambda: _env_int("LYNCH_GEMINI_RPM", 15))
    gemini_rpd: int = field(default_factory=lambda: _env_int("LYNCH_GEMINI_RPD", 975))
    gemini_timeout: int = field(default_factory=lambda: _env_int("LYNCH_GEMINI_TIMEOUT", 120))

    # Analysis
    benchmark: str = field(default_factory=lambda: os.environ.get("LYNCH_UI_BENCHMARK", "SPY"))
    # The 6M directional edge backtest (~2.5 s of a ~5 s cold lookup, mostly CPU): off by default, --edge turns it on
    edge: bool = field(default_factory=lambda: _env_bool("LYNCH_UI_EDGE"))
    # FMP multi-source growth: auto = on when FMP_API_KEY is set, or on / off
    enrich: str = field(default_factory=lambda: _enrich_mode(os.environ.get("LYNCH_UI_ENRICH", "auto")))
    # Nightly pre-cache (ui/precache.py, needs the stats page: --lan / --public): right after midnight, analyse the
    # N most looked-up tickers of the last 30 days (precache_parallel at a time) with their AI overviews, written by
    # cache_llm when it is up (0 = off)
    precache: int = field(default_factory=lambda: _env_int("LYNCH_UI_PRECACHE", 50))
    precache_parallel: int = field(default_factory=lambda: _env_int("LYNCH_UI_PRECACHE_PARALLEL", 4))
    # FMP requests the portal may make in any rolling 24 h (free plan: 250 a day; 10 left for the daily scans)
    fmp_limit: int = field(default_factory=lambda: _env_int("LYNCH_UI_FMP_LIMIT", 240))
    # --public: cold lookups one visitor (IP; IPv6 /64) may have running or queued at once. 2 of the ~160 a minute
    # the workers manage (2026-10-24) still leaves room for dozens of visitors at once
    visitor_analyses: int = field(default_factory=lambda: _env_int("LYNCH_UI_VISITOR_ANALYSES", 4))
    # Tickers cached per day: 2500 is about what the AI writes in a day at full load before Gemini's daily cap runs
    # out (39 overviews a minute, 24 local at the old default watermark + 15 Gemini, for 975 / 15 = 65 minutes). An
    # entry is ~35 KB of RAM with its AI overview (~21 KB without), so 2500 cost ~85 MB (measured: server RSS +80 MB over 500, and cold lookups
    # with AI off were not slower with a full 2500 cache, see ui/README.md). Charts on disk (~560 KB per ticker, swept
    # at midnight) grow with the distinct tickers analysed that day, not with the capacity: an evicted ticker's
    # chart stays until midnight. FMP is only called on a miss (free plan: 250 calls/day), so a bigger cache never
    # adds FMP calls; it saves Yahoo calls (~12 per cold lookup).
    cache_capacity: int = field(default_factory=lambda: _env_int("LYNCH_UI_CACHE_SIZE", 2500))
    # Tickers analysed at the same time. 0 = auto: 1 with the AI overview on (the local model is the
    # bottleneck and shares the machine), auto_workers() with it off. Above 1, each worker is a process.
    workers: int = field(default_factory=lambda: _env_int("LYNCH_UI_WORKERS", 0))

    # Paths
    static_dir: str = os.path.join(UI_DIR, "static")
    cache_dir: str = field(default_factory=lambda: os.environ.get("LYNCH_UI_CACHE_DIR", os.path.join(UI_DIR, ".cache")))
    # "Latest scans": the threads main.py archives per scan kind (scans/<kind>/scan.json), newest first
    scans_dir: str = field(default_factory=lambda: os.environ.get("LYNCH_UI_SCANS_DIR", os.path.join(REPO_ROOT, "scans")))
    scans_limit: int = field(default_factory=lambda: _env_int("LYNCH_UI_SCANS", 7))
    # Socials: profile links + the latest X posts, read with the posting tokens (from this file, else the environment)
    socials: bool = field(default_factory=lambda: _env_bool("LYNCH_UI_SOCIALS", True))
    # Daily "Latest on X" read: 9 AM Pacific, before the 1 PM scan posts
    social_read_at: str = field(default_factory=lambda: os.environ.get("LYNCH_UI_SOCIAL_READ_AT", "09:00"))
    social_tz: str = field(default_factory=lambda: os.environ.get("LYNCH_UI_SOCIAL_TZ", "America/Los_Angeles"))
    social_env_file: str = field(default_factory=lambda: os.environ.get(
        "LYNCH_UI_SOCIAL_ENV", os.path.join(REPO_ROOT, "venv", "bin", "activate")))
    # US stock market valuation (ui/valuation.py): the Shiller PE each weekday at 6 PM Pacific (after the close and the
    # 1 PM scan), and the S&P 500 forward PEG (a sweep of database/sp500.txt's Yahoo PEGs) on Sunday mornings
    valuation: bool = field(default_factory=lambda: _env_bool("LYNCH_UI_VALUATION", True))
    valuation_at: str = field(default_factory=lambda: os.environ.get("LYNCH_UI_VALUATION_AT", "18:00"))
    valuation_tz: str = field(default_factory=lambda: os.environ.get("LYNCH_UI_VALUATION_TZ", "America/Los_Angeles"))

    # Trading view (ui/tradingview.py): people who may have the per-ticker chart open at once (0 = no limit; the
    # default is the benchmark in ui/README.md), Yahoo requests its fetcher threads make at once, and how long a
    # viewer that stopped polling keeps its place. tv_force_open: market-hours refresh rates at any hour (benchmarks).
    tv: bool = field(default_factory=lambda: _env_bool("LYNCH_UI_TV", True))
    tv_viewers: int = field(default_factory=lambda: _env_int("LYNCH_UI_TV_VIEWERS", 50))
    tv_fetches: int = field(default_factory=lambda: _env_int("LYNCH_UI_TV_FETCHES", 4))
    # Yahoo requests the trading view may make a minute, for everyone (0 = no budget) and on behalf of one viewer
    tv_yahoo_rpm: int = field(default_factory=lambda: _env_int("LYNCH_UI_TV_YAHOO_RPM", 120))
    tv_viewer_rpm: int = field(default_factory=lambda: _env_int("LYNCH_UI_TV_VIEWER_RPM", 20))
    tv_idle: int = field(default_factory=lambda: _env_int("LYNCH_UI_TV_IDLE", 75))
    # live last candle (every 2 s): viewers at once; each live ticker costs up to 30 Yahoo requests a minute
    tv_live: int = field(default_factory=lambda: _env_int("LYNCH_UI_TV_LIVE", 2))
    tv_force_open: bool = field(default_factory=lambda: _env_bool("LYNCH_UI_TV_FORCE_OPEN"))

    @property
    def enrich_enabled(self):
        return self.enrich == "on" or (self.enrich == "auto" and bool(os.environ.get("FMP_API_KEY")))

    def analysis_workers(self, with_ai):
        if self.workers > 0:
            return self.workers
        return 1 if with_ai and self.llm_on_this_machine else auto_workers()

    @property
    def llm_on_this_machine(self):
        """The online model's URL is loopback (LM Studio here): its cores and RAM are the analyses' too, so with the
        AI overview on they run one at a time. A model elsewhere (LYNCH_SWITCHBOARD, --llm-url) leaves this machine to
        the analyses, and the inference queue sends what it can't take to Gemini or the Quick overview."""
        host = urllib.parse.urlsplit(self.llm_base_url or "").hostname or ""
        if host == "localhost":
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False

    @property
    def bind_host(self):
        return "0.0.0.0" if self.lan else self.host

    @property
    def stats_enabled(self):
        return (self.lan or self.public) and self.stats

    @property
    def stats_bind_host(self):
        """All interfaces with --lan or --public: with --public the portal stays on loopback for the tunnel,
        while the stats page answers LAN / Tailscale clients only (ui/server.py: make_stats_handler). --stats-host
        narrows it to one address."""
        if self.stats_host:
            return self.stats_host
        return "0.0.0.0" if self.lan or self.public else self.host

    @property
    def stats_path(self):
        return os.path.join(self.cache_dir, "stats.sqlite3")

    @property
    def fmp_budget_path(self):
        """FMP requests made for enrichment in the last 24 h, shared by the analysis processes (ui/fmp_budget.py)."""
        return os.path.join(self.cache_dir, "fmp_budget.sqlite3")

    @property
    def gemini_budget_path(self):
        """Gemini requests sent per Pacific day, kept across restarts (ui/gemini.py)."""
        return os.path.join(self.cache_dir, "gemini_budget.sqlite3")
