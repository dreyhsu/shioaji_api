from concurrent.futures import ThreadPoolExecutor

import pandas as pd
from fastapi.testclient import TestClient

import dashboard
import dashboard_trend_speed as feature
import db
from market_health import SessionCalendar
from session_bars import add_sessions
from trend_speed import TrendSpeed


CODE = "TMFR1"
DAY = pd.Timestamp("2026-11-02 08:45")
NIGHT = pd.Timestamp("2026-11-02 15:00")


def write_bars(path, start, count, skip=()):
    rows = [
        dict(minute_start=start + pd.Timedelta(minutes=i), open=100 + i, high=102 + i,
             low=99 + i, close=101 + i, volume=1)
        for i in range(count) if i not in skip
    ]
    with db.session(path) as conn:
        db.upsert_minute_bars(conn, CODE, add_sessions(pd.DataFrame(rows)))


def calendar():
    return SessionCalendar(dict(
        source="test exchange session evidence", coverage_start="2026-11-02", coverage_end="2026-11-04",
        sessions=[dict(start=str(DAY), end="2026-11-02 13:45"),
                  dict(start=str(NIGHT), end="2026-11-03 05:00")],
        confirmed_empty_minutes=[dict(code=CODE, minute_start="2026-11-02 12:45", evidence="no trade")],
    )).for_code(CODE)


def test_disk_cache_appends_and_rebuilds_after_corrections(tmp_path, monkeypatch):
    path = tmp_path / "tmf.db"
    write_bars(path, DAY, 240)
    cal = calendar()
    read = feature._closed_bars
    scans = []

    def counted(conn, code, slots, empty, state):
        scans.append(len(slots))
        return read(conn, code, slots, empty, state)

    monkeypatch.setattr(feature, "_closed_bars", counted)
    open_chart = lambda now, **kwargs: feature.load_chart(path, CODE, "production", pd.Timestamp(now), cal, "v1", **kwargs)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(open_chart, ["2026-11-02 12:45"] * 2))
    etag, first = responses[0]
    assert responses[1] == responses[0]
    assert first["timeframe"] == "15m"
    assert len(first["bars"]) == 16
    bar = first["bars"][0]
    assert bar["time"] == int(DAY.tz_localize("Asia/Taipei").timestamp())
    assert [bar[k] for k in ("open", "high", "low", "close", "volume")] == [100, 116, 99, 115, 15]
    assert (tmp_path / "dashboard_15m_cache.db").is_file()
    assert scans == [16]

    write_bars(path, DAY + pd.Timedelta(minutes=240), 14, skip=(0,))
    assert open_chart("2026-11-02 12:59", etags=[etag]) == (etag, None)
    assert scans == [16]

    write_bars(path, DAY + pd.Timedelta(minutes=254), 1)
    second_etag, second = open_chart("2026-11-02 13:00")
    assert second_etag != etag
    assert [(bar["end"] - bar["time"], bar["no_trade"]) for bar in second["bars"]] == [(900, 0)] * 16 + [(900, 1)]
    assert second["bars"][-1]["volume"] == 14
    assert open_chart("2026-11-02 13:01", before=second["bars"][-1]["time"])[1]["bars"] == first["bars"]
    assert scans == [16, 1]

    with db.session(path) as conn:
        conn.execute("UPDATE minute_bars SET high=999 WHERE code=? AND minute_start=?", (CODE, str(DAY)))
        conn.commit()
    _, revised = open_chart("2026-11-02 13:46")
    assert revised["bars"][0]["high"] == 999
    assert scans == [16, 1, 17]

    _, recalculated = feature.load_chart(path, CODE, "simulation", DAY + pd.Timedelta(hours=5), cal, "v1")
    assert recalculated["bars"] == revised["bars"]


def test_speed_uses_each_closed_quarter_hour_after_cache_resume(tmp_path):
    path = tmp_path / "tmf.db"
    midpoint = DAY + pd.Timedelta(minutes=150)
    write_bars(path, DAY, 150)
    feature.load_chart(path, CODE, "production", midpoint, calendar(), "v1")
    # Restart the price ramp to force a trend crossing after warm-up.
    write_bars(path, midpoint, 150)
    _, page = feature.load_chart(path, CODE, "production", DAY + pd.Timedelta(hours=5), calendar(), "v1")
    indicator = TrendSpeed()
    expected = [indicator.step(100 + i, 115 + i)["speed"] for i in list(range(0, 150, 15)) * 2]
    assert any(speed is not None for speed in expected)
    assert [bar["speed"] for bar in page["bars"]] == expected


def test_night_rollover_missing_data_and_repair(tmp_path):
    path = tmp_path / "tmf.db"
    write_bars(path, NIGHT, 840, skip=(490,))
    now = pd.Timestamp("2026-11-03 05:00")
    _, page = feature.load_chart(path, CODE, "production", now, calendar(), "v1")
    assert [bar["end"] - bar["time"] for bar in page["bars"]] == [900] * 56
    assert page["bars"][36]["time"] == int(pd.Timestamp("2026-11-03", tz="Asia/Taipei").timestamp())
    assert all(bar["night"] for bar in page["bars"])
    assert page["bars"][32]["missing"] == 1
    assert "close" not in page["bars"][32]
    write_bars(path, NIGHT + pd.Timedelta(minutes=490), 1)
    _, repaired = feature.load_chart(path, CODE, "production", now, calendar(), "v1")
    assert all("close" in bar for bar in repaired["bars"])


def test_longer_timeframes_follow_sessions_and_trading_days(tmp_path):
    path = tmp_path / "tmf.db"
    friday, monday = pd.Timestamp("2026-11-06 15:00"), pd.Timestamp("2026-11-09 08:45")
    write_bars(path, friday, 840)
    write_bars(path, monday, 300)
    week = SessionCalendar(dict(
        source="test exchange session evidence", coverage_start="2026-11-06", coverage_end="2026-11-11",
        sessions=[dict(start=str(friday), end="2026-11-07 05:00"), dict(start=str(monday), end="2026-11-09 13:45"),
                  dict(start="2026-11-09 15:00", end="2026-11-10 05:00"),
                  dict(start="2026-11-10 08:45", end="2026-11-10 13:45")],
    )).for_code(CODE)
    epoch = lambda stamp: int(pd.Timestamp(stamp).tz_localize("Asia/Taipei").timestamp())
    # Both the published calendar and observed sessions (Mock, older history).
    for mode, cal in (("production", week), ("mock", None)):
        page = lambda timeframe, now: feature.load_chart(
            path, CODE, mode, pd.Timestamp(now), cal, "v1", timeframe)[1]
        close = "2026-11-09 13:45"
        assert [(bar["end"] - bar["time"]) // 60 for bar in page("1h", close)["bars"]] == [60] * 19
        assert [(bar["end"] - bar["time"]) // 60 for bar in page("4h", close)["bars"]] == [240] * 3 + [120, 240, 60]
        assert page("1d", "2026-11-09 13:44")["bars"] == []
        daily = page("1d", close)["bars"]
        assert len(daily) == 1
        # Friday night belongs to Monday, which also supplies the bar's date.
        assert (daily[0]["time"], daily[0]["end"]) == (epoch(monday), epoch(close))
        assert [daily[0][key] for key in ("open", "high", "low", "close", "volume")] == [100, 941, 99, 400, 1140]

    write_bars(path, pd.Timestamp("2026-11-09 15:00"), 840, skip=(7,))
    write_bars(path, pd.Timestamp("2026-11-10 08:45"), 300)
    resumed = feature.load_chart(path, CODE, "production", pd.Timestamp("2026-11-10 13:45"), week, "v1", "1d")[1]
    assert resumed["bars"][0] == daily[0]
    assert resumed["bars"][1]["missing"] == 1


def test_dashboard_routes_mock_cache_without_reusing_pre_reset_bars(tmp_path, monkeypatch):
    path = tmp_path / "mock.db"
    write_bars(path, DAY, 290)
    monkeypatch.setitem(dashboard.CONFIG, "db_path", path)
    monkeypatch.setitem(dashboard.CONFIG, "mode", "mock")
    monkeypatch.setitem(dashboard.CONFIG, "code", CODE)
    clock = [pd.Timestamp("2026-11-02 13:35")]
    monkeypatch.setattr(dashboard, "_dashboard_now", lambda: clock[0])
    client = TestClient(dashboard.app)
    settings = dashboard.DashboardConfig(timeframes={"15m": {"visible_bars": 95}})
    monkeypatch.setitem(dashboard.CONFIG, "dashboard_settings", settings)
    html = client.get("/").text
    assert 'data-trend-timeframe="1d" data-visible-bars="120"' in html
    assert "波段統計" not in html
    assert 'data-visible-bars="95"' in html
    endpoint = "/api/chart/15m-trend-speed"
    page = client.get(endpoint)
    assert page.status_code == 200
    assert page.json()["timeframe"] == "15m"
    assert len(page.json()["bars"]) == 19
    assert client.get(endpoint, headers={"If-None-Match": page.headers["ETag"]}).status_code == 304
    assert client.get(endpoint + "?since=0&before=1").status_code == 422
    assert client.get("/api/chart?timeframe=4h").status_code == 422
    for timeframe, count in {"1h": 4, "4h": 1, "1d": 0}.items():
        other = client.get(f"/api/chart/{timeframe}-trend-speed").json()
        assert (other["timeframe"], len(other["bars"])) == (timeframe, count)
    assert client.get("/api/chart/5m-trend-speed").status_code == 422

    with db.session(path) as conn:
        conn.execute("DELETE FROM minute_bars WHERE code=?", (CODE,))
        conn.commit()
    write_bars(path, DAY, 14)
    clock[0] = DAY + pd.Timedelta(minutes=14)
    reset = client.get(endpoint, headers={"If-None-Match": page.headers["ETag"]})
    assert reset.status_code == 200
    assert reset.json()["bars"] == []


def test_indicator_checkpoint_matches_single_pass():
    from dataclasses import asdict

    bars = [(100 + i % 21, 101 + (i * 7) % 23) for i in range(350)]
    full = TrendSpeed()
    expected = [full.step(*bar) for bar in bars]
    split = TrendSpeed()
    head = [split.step(*bar) for bar in bars[:157]]
    resumed = TrendSpeed(**asdict(split))
    assert head + [resumed.step(*bar) for bar in bars[157:]] == expected
    assert any(row["speed"] is not None for row in expected[157:])
