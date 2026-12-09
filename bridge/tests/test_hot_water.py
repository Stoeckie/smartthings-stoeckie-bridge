"""Hot water draws from the boiler pipe probe (real data of 4/5-12-2026, trimmed)."""
import stoeckie_bridge as sb

M = 60000


def pts(rows):
    return [(int(m * M), v) for m, v in rows]


def test_shower_and_three_taps():
    # shower: rise to the plateau, flat, then cooling
    shower = [(0, 30.3), (0.5, 35.6), (1, 39.4), (1.5, 42.9), (2, 46.2), (2.5, 48.4), (3, 49.8), (3.5, 50.8),
              (4.3, 51.8), (5.5, 52.8), (8.6, 51.8), (9.4, 50.8), (10.4, 49.8), (12, 48.8)]
    # three short taps, each with its own rise and cooling in between
    taps = [(30, 36.8), (33.3, 38.1), (33.8, 40.2), (34.3, 41.3), (39.4, 40.3), (41.3, 39.3),
            (55, 34.3), (58.4, 35.4), (58.9, 39.2), (59.4, 41.6), (59.9, 42.9), (67.5, 41.9), (69, 40.9),
            (74, 39.9), (74.5, 41.1), (75, 42.3), (79, 41.3), (80.5, 40.3)]
    d = sb.hot_water_events(pts(shower + taps), [(0, "on"), (int(40 * M), "off")], [])
    assert [x["kind"] for x in d] == ["shower", "tap", "tap", "tap"]
    assert d[0]["minutes"] == [5.5, 8.6] and d[0]["peak"] == 52.8 and d[0]["bathroom_light"]
    assert not d[2]["bathroom_light"] and not d[0]["ongoing"]


def test_slow_drift_is_no_draw_and_ongoing():
    assert sb.hot_water_events(pts([(0, 26.5), (30, 26.8), (60, 27.1), (90, 27.5)])) == []
    d = sb.hot_water_events(pts([(0, 27.8), (1.5, 28.8), (2.5, 30.3), (3, 33.4)]), None, [int(2 * M)])
    assert len(d) == 1 and d[0]["ongoing"] and d[0]["bathroom_voice"] and d[0]["kind"] == "tap"


def test_end_estimate_from_the_cooling_line():
    # 9-12-2026 06:44: plateau 52.0 at 06:50:48, first falling reports 51.4 at 06:53:04 and 50.9 at 06:53:34
    s = 6 * 3600 + 44 * 60 + 27
    sec = lambda hh, mm, ss: ((hh * 3600 + mm * 60 + ss) - s) * 1000
    rows = [(0, 20.7), (sec(6, 44, 36), 21.7), (sec(6, 44, 46), 24.1), (sec(6, 46, 7), 41.5), (sec(6, 48, 27), 50.1),
            (sec(6, 49, 43), 51.5), (sec(6, 50, 48), 52.0), (sec(6, 53, 4), 51.4), (sec(6, 53, 34), 50.9),
            (sec(6, 54, 24), 49.9)]
    d = sb.hot_water_events(rows)
    assert len(d) == 1 and d[0]["kind"] == "shower"
    assert d[0]["minutes"] == [6.3, 8.6] and d[0]["minutes_est"] == 8.0   # 06:52:28, 36 s before the first fall
