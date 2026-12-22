"""Auto Mode change rules: level signals get their value, shade rules are split (position with value, state without)."""
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("STBRIDGE_DATA", tempfile.mkdtemp())
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import stoeckie_bridge as sb  # noqa: E402

ZONE = "zone-1"


def ch(dev, cap, attr, cid="c1"):
    return {"changes": {"id": cid, "operand": {"device": {"devices": [dev], "component": "main", "capability": cap,
            "attribute": attr, "trigger": "Always"}, "type": "device"}}, "type": "changes"}


def then(src, extra=None):
    args = [{"string": src, "type": "string"}] + ([extra] if extra else [])
    return [{"command": {"id": "k1", "devices": [ZONE], "commands": [{"component": "main",
            "capability": "silvervalley08660.autoSignal", "command": "signal", "arguments": args}]}, "type": "command"}]


def block(cond, src, extra=None):
    return {"if": {**cond, "id": "i1", "then": then(src, extra), "sequence": {"then": "Parallel", "else": "Parallel"}},
            "type": "if"}


def args_of(act):
    return act["if"]["then"][0]["command"]["commands"][0]["arguments"]


def test_lamp_level_gets_its_value_and_on_off_stays():
    acts = [block(ch("lamp", "switch", "switch"), "light:Lamp"), block(ch("lamp", "switchLevel", "level"), "level:Lamp")]
    out, n = sb.auto_signal_values(acts)
    assert n == 1 and len(out) == 2 and out[0] == acts[0]
    a = args_of(out[1])
    assert a[0] == {"string": "level:Lamp", "type": "string"}
    assert a[1] == {"device": {"devices": ["lamp"], "component": "main", "capability": "switchLevel",
                               "attribute": "level", "trigger": "Never"}, "type": "device"}
    assert out[1]["if"]["changes"]["operand"]["device"]["trigger"] == "Always"


def test_shade_is_split_into_position_with_value_and_state_without():
    cond = {"or": [ch("s", "windowShadeLevel", "shadeLevel", "a"), ch("s", "windowShade", "windowShade", "b")], "type": "or"}
    out, n = sb.auto_signal_values([block(cond, "shade:Slide")])
    assert n == 1 and len(out) == 2
    assert out[0]["if"]["changes"]["operand"]["device"]["attribute"] == "shadeLevel" and len(args_of(out[0])) == 2
    assert args_of(out[0])[1]["device"]["attribute"] == "shadeLevel"
    assert out[1]["if"]["changes"]["operand"]["device"]["attribute"] == "windowShade"
    assert args_of(out[1]) == [{"string": "shade:Slide", "type": "string"}]
    assert "'id':" not in str(out)                    # no id used twice


def test_shade_with_a_position_window_from_before_is_split_too():
    lvl = {"devices": ["s"], "component": "main", "capability": "windowShadeLevel", "attribute": "shadeLevel", "trigger": "Never"}
    gt = {"greaterThan": {"left": {"device": lvl, "type": "device"}, "right": {"integer": 5, "type": "integer"}}, "type": "greaterThan"}
    cond = {"or": [ch("s", "windowShade", "windowShade", "b"),
                   {"and": [ch("s", "windowShadeLevel", "shadeLevel", "a"), gt], "type": "and"}], "type": "or"}
    out, n = sb.auto_signal_values([block(cond, "shade:Slide")])
    assert n == 1 and len(out) == 2 and "greaterThan" not in str(out)
    assert len(args_of(out[0])) == 2 and len(args_of(out[1])) == 1


def test_done_twice_changes_nothing_more():
    cond = {"or": [ch("s", "windowShadeLevel", "shadeLevel", "a"), ch("s", "windowShade", "windowShade", "b")], "type": "or"}
    acts = [block(cond, "shade:Slide"), block(ch("lamp", "switchLevel", "level"), "level:Lamp")]
    once, n1 = sb.auto_signal_values(acts)
    twice, n2 = sb.auto_signal_values(once)
    assert n1 == 2 and n2 == 0 and twice == once


def test_other_kinds_and_shades_without_a_position_stay_as_they_are():
    acts = [block(ch("t", "thermostatHeatingSetpoint", "heatingSetpoint"), "heat:Room"),
            block(ch("b", "button", "button"), "button:Hall"),
            block(ch("s", "windowShade", "windowShade"), "shade:Screen"),
            {"if": {"equals": {}, "then": [{"command": {"devices": ["x"], "commands": [
                {"component": "main", "capability": "switch", "command": "on"}]}, "type": "command"}]}, "type": "if"}]
    out, n = sb.auto_signal_values(acts)
    assert n == 0 and out == acts


def test_tool_is_listed():
    assert any(t["name"] == "auto_signal_values" for t in sb.CLAUDE_TOOLS)


def test_delete_routine_needs_the_matching_id_and_name():
    import asyncio
    calls, urls = [], []

    class FakeST:
        async def load(self):
            return {"loc": {"locationId": "L"}}

        async def all(self, url):
            return [{"id": "api1", "name": "API rule"}]

        async def call(self, method, url, body=None):
            calls.append(method)
            urls.append(url)
            return {"id": "r1", "name": "zz Test"} if method == "GET" else None

    old, sb.ST_CLOUD = sb.ST_CLOUD, FakeST()
    try:
        fn = sb.st_tool
        try:
            asyncio.run(fn("delete_routine", {"id": "r1", "name": "other"}))
            assert False
        except ValueError:
            pass
        assert calls == ["GET"]
        r = asyncio.run(fn("delete_routine", {"id": "r1", "name": "zz Test"}))
        assert r["deleted"] == "zz Test" and calls[-1] == "DELETE"
        assert urls[-1].startswith("https://client.smartthings.com/rules/r1")
        # a rule made through the public API is deleted there, and only with its exact name
        n = len(calls)
        try:
            asyncio.run(fn("delete_routine", {"id": "api1", "name": "other"}))
            assert False
        except ValueError:
            pass
        assert len(calls) == n
        r = asyncio.run(fn("delete_routine", {"id": "api1", "name": "API rule"}))
        assert r["deleted"] == "API rule" and calls[n:] == ["DELETE"] and urls[-1].startswith("/rules/api1")
    finally:
        sb.ST_CLOUD = old
