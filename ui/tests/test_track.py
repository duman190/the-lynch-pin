"""Valuation track record (ui/track.py): one valuation per ticker per week, and /api/ticker/SYM/track."""
import datetime as dt
import http.client
import json
import sqlite3
import threading
import time

import pytest

from ui.analysis import TickerAnalyzer
from ui.config import Settings
from ui.jobs import DayStore, JobManager
from ui.server import PortalApp, PortalServer, make_handler
from ui.tests import fakes
from ui.track import TrackRecord


class Day:
    def __init__(self, d):
        self.d = d

    def __call__(self):
        return self.d


def entry(price, peg=1.5, base="12.0%", status="done", model=2, **st):
    return {"status": status, "price": price, "currency": "USD", "generated_at": 1.0, "model_version": model,
            "stats": dict({"PEG": peg, "Bear": "8.0%", "Base": base, "Bull": 16.5, "growth_pct": 14.0, "history": "ok"}, **st)}


def test_first_valuation_of_each_week_is_kept(tmp_path):
    today = Day(dt.date(2026, 11, 2))  # a Monday
    tr = TrackRecord(str(tmp_path / "t.sqlite3"), today=today)
    assert tr.record("MSFT", entry(400.0)) is True
    today.d = dt.date(2026, 11, 6)  # the same week: kept as it was
    assert tr.record("MSFT", entry(450.0)) is False
    today.d = dt.date(2026, 11, 9)  # the next week
    assert tr.record("MSFT", entry(440.0, peg=1.4, base=11.0, growth_pct=None, **{"5YGrowth": "12.5%"})) is True
    # nothing to keep: no data, no price, no PEG, a PEG history outage
    for bad in (entry(1.0, status="nodata"), entry(None), entry(5.0, peg=None), entry(5.0, history="unavailable"), None):
        assert tr.record("AAPL", bad) is False
    assert tr.rows("AAPL") == []
    rows = tr.rows("MSFT")
    assert rows == [{"date": "2026-11-09", "price": 440.0, "growth": 12.5, "peg": 1.4, "bear": 8.0, "base": 11.0,
                     "bull": 16.5, "model_version": 2},
                    {"date": "2026-11-02", "price": 400.0, "growth": 14.0, "peg": 1.5, "bear": 8.0, "base": 12.0,
                     "bull": 16.5, "model_version": 2}]
    rep = tr.report("MSFT", current=entry(480.0))  # today's analysis sets "since then"
    assert rep["current"] == {"price": 480.0, "date": "2026-11-09", "currency": "USD"}
    assert [r["since_pct"] for r in rep["rows"]] == [9.09, 20.0]
    rep = tr.report("MSFT")  # not analysed today: measured to the newest valuation
    assert rep["current"]["price"] == 440.0 and rep["rows"][-1]["since_pct"] == 10.0
    assert tr.report("NONE") == {"ticker": "NONE", "current": {"price": None, "date": None, "currency": "USD"},
                                 "rows": []}
    tr.close()
    again = TrackRecord(str(tmp_path / "t.sqlite3"), today=today)  # kept on disk
    assert len(again.rows("MSFT")) == 2


def test_a_record_from_before_the_growth_column_is_migrated(tmp_path):
    path = str(tmp_path / "old.sqlite3")
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE valuations (ticker TEXT NOT NULL, week TEXT NOT NULL, date TEXT NOT NULL, ts REAL NOT NULL, "
               "price REAL NOT NULL, peg REAL, bear REAL, base REAL, bull REAL, PRIMARY KEY (ticker, week)) WITHOUT ROWID")
    db.execute("INSERT INTO valuations VALUES ('MSFT', '2026-W44', '2026-10-26', 0, 400, 1.5, 8, 12, 16)")
    db.commit()
    db.close()
    tr = TrackRecord(path, today=Day(dt.date(2026, 11, 2)))
    assert tr.rows("MSFT")[0]["growth"] is None
    assert tr.record("MSFT", entry(410.0)) and tr.rows("MSFT")[0]["growth"] == 14.0
    assert [r["model_version"] for r in tr.rows("MSFT")] == [2, None]  # both columns were missing


# ── which valuation model made each row ──────────────────────────────────────
OLD_ROWS = [("GOOGL", "2026-W50", "2026-12-07", 1.0, 310.0, 1.31, 21.0, 34.8, 44.0, 17.5),
            ("GOOGL", "2026-W51", "2026-12-14", 2.0, 305.0, 1.28, 21.5, 35.2, 44.6, 17.6),
            ("GOOGL", "2026-W52", "2026-12-21", 3.0, 300.0, 1.25, 22.0, 35.9, 45.1, 17.8)]


def old_database(path):
    """A track record from before model versions were recorded."""
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE valuations (ticker TEXT NOT NULL, week TEXT NOT NULL, date TEXT NOT NULL, ts REAL NOT NULL, "
               "price REAL NOT NULL, peg REAL, bear REAL, base REAL, bull REAL, growth REAL, "
               "PRIMARY KEY (ticker, week)) WITHOUT ROWID")
    db.executemany("INSERT INTO valuations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", OLD_ROWS)
    db.commit()
    db.close()
    return path


def stored(path):
    db = sqlite3.connect(path)
    try:
        return db.execute("SELECT * FROM valuations ORDER BY ticker, week").fetchall()
    finally:
        db.close()


def versions(tr, sym="GOOGL"):
    return [r["model_version"] for r in tr.rows(sym)]


def test_a_fresh_database_keeps_the_model_version(tmp_path):
    path = str(tmp_path / "new.sqlite3")
    tr = TrackRecord(path, today=Day(dt.date(2026, 12, 28)))
    assert tr.record("GOOGL", entry(300.0, model=2))
    assert tr.record("MSFT", entry(300.0, model=None))  # an analysis that doesn't say: unknown, not a guess
    assert versions(tr) == [2] and versions(tr, "MSFT") == [None]
    assert tr.report("GOOGL")["rows"][0]["model_version"] == 2


def test_migrating_an_old_database_leaves_its_rows_alone(tmp_path):
    path = old_database(str(tmp_path / "old.sqlite3"))
    tr = TrackRecord(path, today=Day(dt.date(2026, 12, 23)))
    assert stored(path) == [r + (None,) for r in OLD_ROWS]
    # the week the model changed: its first analysis stays, whatever the new model says
    assert tr.record("GOOGL", entry(300.0, base="27.2%", model=2)) is False
    assert stored(path) == [r + (None,) for r in OLD_ROWS]


def test_the_migration_runs_on_every_start(tmp_path):
    path, today = old_database(str(tmp_path / "old.sqlite3")), Day(dt.date(2026, 12, 28))
    tr = TrackRecord(path, today=today)
    assert tr.record("GOOGL", entry(303.0, model=2))
    tr.close()
    before = stored(path)
    for _ in range(2):
        tr = TrackRecord(path, today=today)
        assert versions(tr) == [2, None, None, None]
        tr.close()
    assert stored(path) == before


def test_two_portals_migrating_one_file_at_once(tmp_path):
    path = old_database(str(tmp_path / "old.sqlite3"))

    class Late(TrackRecord):
        """Reads the columns just before another portal adds the missing one."""
        first = True

        def _columns(self):
            cols = super()._columns()
            if self.first and "model_version" not in cols:
                self.first = False
                TrackRecord(path).close()
            return cols

    tr = Late(path)
    assert not tr.first and versions(tr) == [None, None, None]


def test_a_record_of_mixed_versions(tmp_path):
    today = Day(dt.date(2026, 12, 28))
    tr = TrackRecord(old_database(str(tmp_path / "old.sqlite3")), today=today)
    for day, price, model in ((dt.date(2026, 12, 28), 303.0, 2), (dt.date(2027, 1, 4), 309.0, 2),
                              (dt.date(2027, 1, 11), 315.0, 3)):
        today.d = day
        assert tr.record("GOOGL", entry(price, model=model))
    rep = tr.report("GOOGL", current=entry(330.0, model=3))
    assert [r["model_version"] for r in rep["rows"]] == [3, 2, 2, None, None, None]  # None is never filled in
    assert [r["since_pct"] for r in rep["rows"]] == [4.76, 6.8, 8.91, 10.0, 8.2, 6.45]  # prices compare across versions


def test_a_record_without_any_version(tmp_path):
    tr = TrackRecord(old_database(str(tmp_path / "old.sqlite3")), today=Day(dt.date(2026, 12, 23)))
    rep = tr.report("GOOGL", current=entry(330.0))
    assert [r["model_version"] for r in rep["rows"]] == [None, None, None]
    assert [r["base"] for r in rep["rows"]] == [35.9, 35.2, 34.8] and rep["rows"][0]["since_pct"] == 10.0


def test_the_real_engine_says_which_model_it_is():
    from engine.lynch_pin_core import MODEL_VERSION
    from ui.analysis import _default_backends
    assert isinstance(MODEL_VERSION, int) and _default_backends()["model_version"] == MODEL_VERSION


@pytest.fixture
def portal(tmp_path):
    s = Settings()
    s.cache_dir = str(tmp_path / "cache")
    track = TrackRecord(str(tmp_path / "track.sqlite3"))
    jm = JobManager(s, analyzer=TickerAnalyzer(s, backends=fakes.backends()), store=DayStore(), deadline=30,
                    track=track)
    httpd = PortalServer(("127.0.0.1", 0), make_handler(PortalApp(s, jobs=jm)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd, jm
    httpd.shutdown()
    httpd.server_close()
    jm.shutdown()


def get(httpd, path):
    c = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
    c.request("GET", path)
    r = c.getresponse()
    body = json.loads(r.read())
    c.close()
    return r, body


def test_an_analysis_lands_in_the_track_record(portal):
    httpd, jm = portal
    r, d = get(httpd, "/api/ticker/MSFT/track")
    assert r.status == 200 and d["rows"] == []  # never starts an analysis
    assert jm.lookup("MSFT") is None
    t0 = time.time()
    while jm.request("MSFT")["status"] not in ("done", "nodata", "error") and time.time() - t0 < 10:
        time.sleep(0.02)
    r, d = get(httpd, "/api/ticker/msft/track")
    entry = jm.lookup("MSFT")
    assert r.status == 200 and len(d["rows"]) == 1
    row = d["rows"][0]
    assert row["price"] == entry["price"] and row["peg"] == entry["stats"]["PEG"] and row["since_pct"] == 0.0
    assert row["growth"] is not None
    assert row["model_version"] == 2
    assert get(httpd, "/api/ticker/MSFT")[1]["data"]["model_version"] == 2  # the page compares its own with the rows'
    assert d["current"]["price"] == entry["price"]
    assert get(httpd, "/api/ticker/MSFT/track/x")[0].status == 400
