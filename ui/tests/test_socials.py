"""Socials: the cached "Latest on X" feed (fake X, no network) and the profile links."""
import json
import os
import sys
import time
import types

import pytest
from PIL import Image

from ui import socials as soc
from ui.config import Settings
from ui.server import PortalApp
from ui.socials import SocialFeed, read_tokens
from ui.tests.test_server import get, serve

TOKENS = "".join(f'export {k}="{k.lower()}-value"\n' for k in soc.TOKEN_NAMES)


def post(i, image=True):
    return {"id": str(1000 + i), "text": f"$T{i}\n\n🤖: post {i}", "time": "2026-10-05T20:07:54+00:00",
            "url": f"https://x.com/{soc.HANDLE}/status/{1000 + i}", "likes": i, "replies": 1, "reposts": 0,
            "views": 10 * i, "image_src": f"https://pbs.twimg.com/media/{i}.jpg" if image else None}


class FakeX:
    def __init__(self, posts=None, fail=False):
        self.calls, self.posts, self.fail = [], posts if posts is not None else [post(1), post(2, image=False)], fail

    def __call__(self, tok, user_id=None):
        self.calls.append((dict(tok), user_id))
        if self.fail:
            raise RuntimeError("429 Too Many Requests")
        return "42", [dict(p) for p in self.posts]


def fake_download(src, dest):
    Image.new("RGB", (64, 64), (93, 156, 236)).save(dest, "JPEG")


@pytest.fixture
def env_file(tmp_path):
    p = tmp_path / "activate"
    p.write_text("# venv\nexport PATH=/x\n" + TOKENS)
    return str(p)


def test_read_tokens_file_first_then_env(tmp_path, monkeypatch):
    p = tmp_path / "activate"
    p.write_text('export X_API_KEY="from file"\nexport OTHER=1\nexport X_API_SECRET=\n')
    monkeypatch.setenv("X_API_SECRET", "from env")
    monkeypatch.setenv("X_API_KEY", "env loses")
    tok = read_tokens(str(p))
    assert tok == {"X_API_KEY": "from file", "X_API_SECRET": "from env"}
    assert read_tokens(str(tmp_path / "missing")) == {"X_API_KEY": "env loses", "X_API_SECRET": "from env"}


def test_refresh_stores_posts_and_images(tmp_path, env_file):
    x = FakeX()
    feed = SocialFeed(str(tmp_path / "cache"), env_file, fetch=x, download=fake_download)
    feed.refresh()
    assert x.calls[0][0]["X_ACCESS_TOKEN"] == "x_access_token-value" and x.calls[0][1] is None
    snap = feed.snapshot()
    assert [p["url"] for p in snap["x"]] == [f"https://x.com/{soc.HANDLE}/status/1001", f"https://x.com/{soc.HANDLE}/status/1002"]
    assert snap["x"][0]["image"] == "/social/x_1001.jpg" and "image" not in snap["x"][1]
    assert snap["x"][0]["likes"] == 1 and snap["x"][0]["views"] == 10
    assert "image_src" not in json.dumps(snap) and "value" not in json.dumps(snap)  # no remote URLs, no tokens
    assert feed.image_path("x_1001.jpg").endswith("x_1001.jpg")
    for bad in ["x_1002.jpg", "../feed.json", "feed.json", "x_1001.png", "threads_1.jpg"]:
        assert feed.image_path(bad) is None, bad
    # a new server process starts from the disk cache, without calling X
    again = SocialFeed(str(tmp_path / "cache"), env_file, fetch=FakeX(fail=True), download=fake_download)
    assert [p["text"] for p in again.snapshot()["x"]] == [p["text"] for p in snap["x"]]
    assert again.tick() is False  # today's read is on disk
    # refreshing with new posts removes old images
    x.posts = [post(3)]
    feed.refresh()
    assert sorted(f for f in os.listdir(tmp_path / "cache" / "socials") if f.endswith(".jpg")) == ["x_1003.jpg"]


def test_read_day_rolls_over_at_9am_pacific():
    import datetime as dt
    from zoneinfo import ZoneInfo
    assert soc.read_day("09:00", dt.datetime(2026, 10, 5, 8, 59)) == "2026-10-04"
    assert soc.read_day("09:00", dt.datetime(2026, 10, 5, 9, 0)) == "2026-10-05"
    utc = ZoneInfo("UTC")  # a server clock in another zone still reads at 9 AM Pacific (16:00 UTC in PDT)
    assert soc.read_day(now=dt.datetime(2026, 10, 5, 15, 59, tzinfo=utc).astimezone(ZoneInfo(soc.READ_TZ))) == "2026-10-04"
    assert soc.read_day(now=dt.datetime(2026, 10, 5, 16, 0, tzinfo=utc).astimezone(ZoneInfo(soc.READ_TZ))) == "2026-10-05"
    assert soc.read_day() in {(dt.datetime.now(ZoneInfo(soc.READ_TZ)) - dt.timedelta(days=d)).date().isoformat() for d in (0, 1)}
    assert soc.read_day("6:30", dt.datetime(2026, 10, 5, 6, 29)) == "2026-10-04"
    assert soc.read_day("6:30", dt.datetime(2026, 10, 5, 6, 30)) == "2026-10-05"
    for bad in ["25:00", "9:60", "noon", ""]:
        with pytest.raises(ValueError):
            soc.parse_hhmm(bad)
    with pytest.raises(Exception):
        SocialFeed("/tmp/x", "/tmp/y", tz="Mars/Olympus_Mons")


def test_one_x_read_per_day_and_page_views_never_call_x(tmp_path, env_file, monkeypatch):
    x = FakeX()
    feed = SocialFeed(str(tmp_path / "cache"), env_file, fetch=x, download=fake_download)
    for _ in range(3):
        assert feed.snapshot()["x"] == []
    assert x.calls == []
    assert feed.tick() is True  # startup: no read yet today
    for _ in range(5):
        assert feed.tick() is False and len(feed.snapshot()["x"]) == 2
    assert len(x.calls) == 1
    monkeypatch.setattr(soc, "read_day", lambda read_at, tz: "2099-01-01")  # 9 AM the next day
    assert feed.tick() is True and feed.tick() is False
    assert len(x.calls) == 2 and x.calls[1][1] == "42"  # user id remembered: no second get_me


def test_background_thread_reads_on_schedule(tmp_path, env_file):
    x = FakeX()
    feed = SocialFeed(str(tmp_path / "cache"), env_file, fetch=x, download=fake_download).start(every_s=0.01)
    try:
        for _ in range(300):
            if feed.snapshot()["x"]:
                break
            time.sleep(0.01)
        time.sleep(0.05)
        assert len(feed.snapshot()["x"]) == 2 and len(x.calls) == 1  # once, despite many checks
    finally:
        feed.stop()


def test_page_shows_at_most_5_posts(tmp_path, env_file):
    feed = SocialFeed(str(tmp_path / "cache"), env_file, fetch=FakeX([post(i) for i in range(1, 8)]), download=fake_download)
    feed.refresh()
    assert [p["url"][-4:] for p in feed.snapshot()["x"]] == ["1001", "1002", "1003", "1004", "1005"]


def tweet(i, text="hi", reply_to=None, media=None):
    return types.SimpleNamespace(id=i, text=text, created_at=None, in_reply_to_user_id=reply_to,
                                 attachments={"media_keys": [media]} if media else None, public_metrics={"like_count": 1})


@pytest.fixture
def x_pages(monkeypatch):
    """fetch_x against a fake tweepy: ``x_pages([tweets], ...)`` sets the pages X answers with, one per request
    (the last has no next_token), and returns the list the requests' parameters are recorded in."""
    def use(*pages):
        calls = []

        class Client:
            def __init__(self, **kw):
                pass

            def get_users_tweets(self, user_id, **kw):
                n = len(calls)
                calls.append(kw)
                assert kw.get("pagination_token") == (f"p{n}" if n else None)
                keys = [k for t in pages[n] for k in (t.attachments or {}).get("media_keys", [])]
                media = [types.SimpleNamespace(media_key=k, url=f"https://pbs.twimg.com/{k}.jpg", preview_image_url=None)
                         for k in keys]
                return types.SimpleNamespace(data=pages[n] or None, includes={"media": media} if media else {},
                                             meta={"next_token": f"p{n + 1}"} if n + 1 < len(pages) else {})
        monkeypatch.setitem(sys.modules, "tweepy", types.SimpleNamespace(Client=Client))
        return calls
    return use


def fetch_ids():
    user, posts = soc.fetch_x({k: "t" for k in soc.TOKEN_NAMES}, user_id="42")
    assert user == "42"
    return [int(p["id"]) for p in posts]


def test_x_text_is_unescaped(x_pages):
    x_pages([tweet(7, "R&amp;D &lt;3 &gt; $AMD")])
    _, posts = soc.fetch_x({k: "t" for k in soc.TOKEN_NAMES}, user_id="42")
    assert posts[0]["text"] == "R&D <3 > $AMD" and posts[0]["url"].endswith("/status/7")


def test_replies_and_reposts_are_left_out_in_one_small_read(x_pages):
    calls = x_pages([tweet(i) for i in range(9, 4, -1)], [tweet(1)])
    assert fetch_ids() == [9, 8, 7, 6, 5]
    assert len(calls) == 1 and calls[0]["max_results"] == 5  # the widget is full: no second paid request
    assert set(calls[0]["exclude"]) == {"retweets", "replies"}


def test_a_reply_x_lets_through_is_dropped(x_pages):
    x_pages([tweet(9), tweet(8, reply_to=42), tweet(7, reply_to=1234), tweet(6)])  # 42: the account's own thread
    assert fetch_ids() == [9, 6]


def test_a_short_read_is_topped_up_and_trimmed_to_the_widget(x_pages):
    calls = x_pages([], [tweet(30 - i, media=f"m{i}") for i in range(9)], [tweet(1)])  # first: a thread's replies only
    _, posts = soc.fetch_x({k: "t" for k in soc.TOKEN_NAMES}, user_id="42")
    assert [p["id"] for p in posts] == ["30", "29", "28", "27", "26"]  # no images downloaded for posts not shown
    assert posts[4]["image_src"] == "https://pbs.twimg.com/m4.jpg"  # each page brings its own media
    assert [c["max_results"] for c in calls] == [5, 50]
    assert all(set(c["exclude"]) == {"retweets", "replies"} for c in calls)


def test_reads_stop_at_the_cap_or_the_end_of_the_timeline(x_pages):
    calls = x_pages([tweet(9)], [tweet(8)], [], [tweet(7)])  # a quiet month: never pages through the whole history
    assert fetch_ids() == [9, 8] and len(calls) == len(soc.PAGES) == 3
    calls = x_pages([tweet(9)])  # a new account: no next_token
    assert fetch_ids() == [9] and len(calls) == 1


def test_failed_read_keeps_last_posts_and_waits_an_hour(tmp_path, env_file, monkeypatch):
    feed = SocialFeed(str(tmp_path / "cache"), env_file, fetch=FakeX(), download=fake_download)
    feed.refresh()
    failing = FakeX(fail=True)
    feed._fetch = failing
    monkeypatch.setattr(soc, "read_day", lambda read_at, tz: "2099-01-01")
    feed.tick()
    assert len(failing.calls) == 1 and len(feed.snapshot()["x"]) == 2
    feed.tick()
    assert len(failing.calls) == 1  # no retry within the hour
    feed._failed_at -= soc.RETRY_S + 1
    feed.tick()
    assert len(failing.calls) == 2


def test_failed_image_still_shows_the_post(tmp_path, env_file):
    def broken(src, dest):
        raise OSError("timeout")
    feed = SocialFeed(str(tmp_path / "cache"), env_file, fetch=FakeX(), download=broken)
    feed.refresh()
    assert [("image" in p) for p in feed.snapshot()["x"]] == [False, False]


def test_without_tokens_links_only(tmp_path):
    x = FakeX()
    feed = SocialFeed(str(tmp_path / "cache"), str(tmp_path / "missing"), fetch=x, download=fake_download)
    feed.refresh()
    assert x.calls == [] and feed.snapshot()["x"] == []


# ── HTTP ──────────────────────────────────────────────────────────────────────
@pytest.fixture
def server(tmp_path, env_file):
    s = Settings()
    s.cache_dir = str(tmp_path / "cache")
    feed = SocialFeed(s.cache_dir, env_file, fetch=FakeX(), download=fake_download)
    feed.refresh()
    httpd = serve(PortalApp(s, socials=feed))
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def test_social_routes(server):
    r, body = get(server, "/api/socials")
    d = json.loads(body)
    assert r.status == 200 and d["handle"] == soc.HANDLE and len(d["x"]) == 2
    r, body = get(server, d["x"][0]["image"])
    assert r.status == 200 and r.getheader("Content-Type") == "image/jpeg"
    for path in ["/social/x_1002.jpg", "/social/feed.json", "/social/..%2Ffeed.json", "/social/x_9.jpg"]:
        assert get(server, path)[0].status == 404, path


def test_socials_off_serves_links_only(tmp_path):
    s = Settings()  # conftest sets LYNCH_UI_SOCIALS=0
    s.cache_dir = str(tmp_path / "cache")
    app = PortalApp(s)
    assert app.socials is None
    httpd = serve(app)
    try:
        assert json.loads(get(httpd, "/api/socials")[1]) == {"handle": soc.HANDLE, "x": [], "refreshing": False}
        assert get(httpd, "/social/x_1001.jpg")[0].status == 404
        page = get(httpd, "/")[1].decode()
        for url in ["https://x.com/lynch_pin_quant", "https://www.instagram.com/lynch_pin_quant/",
                    "https://www.threads.com/@lynch_pin_quant", "https://github.com/duman190/the-lynch-pin"]:
            assert f'href="{url}" target="_blank" rel="noopener noreferrer"' in page, url
        assert page.index('id="scans"') < page.index('id="socials"')
        assert get(httpd, "/static/socials.js")[0].status == 200
    finally:
        httpd.shutdown()
        httpd.server_close()
