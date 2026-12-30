"""Dashboard page tests: run web/dashboard/app.js in Node with a tiny fake DOM (no browser, no network).

Skipped where Node isn't installed; CI's test job has Node 22.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parent.parent / "web" / "dashboard" / "app.js"
NODE = shutil.which("node")

# Loads app.js into a sandbox whose document hands out fake elements, never runs a request
# (fetch never resolves), then calls one render function and prints the text it drew.
HARNESS = r"""
const vm = require("vm"), fs = require("fs");
const [appPath, fn, arg] = process.argv.slice(2);
const els = {};
function fake(tag) {
  return { tag, textContent: "", className: "", hidden: false, children: [],
           append(...c) { this.children.push(...c); }, replaceChildren(...c) { this.children = c; } };
}
const document = {
  getElementById: (id) => (els[id] = els[id] || fake("div")),
  createElement: (tag) => fake(tag),
  addEventListener() {},
};
const sandbox = { document, fetch: () => new Promise(() => {}), console, URLSearchParams,
                  location: { search: "" }, history: {}, sessionStorage: { getItem: () => null },
                  localStorage: { getItem: () => null } };
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(appPath, "utf8"), sandbox);
sandbox[fn](JSON.parse(arg));
const flat = (e) => [{ text: e.textContent, cls: e.className }, ...e.children.flatMap(flat)];
const box = fn === "renderToday" ? "today-chips" : "intraday";
console.log(JSON.stringify(flat(els[box]).filter((x) => x.text)));
"""


def render(tmp_path, fn: str, data: dict) -> list[dict]:
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS)
    out = subprocess.run([NODE, str(harness), str(APP), fn, json.dumps(data)],
                         capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout)


def session(day, **kw):
    row = {"session": day, "recorded": True, "phase": "done", "outcome": "exited", "symbol": "NVDA",
           "or_low": 139.0, "or_high": 141.0, "rel_volume": 1.8, "filled_qty": 3.5, "avg_entry": 141.2,
           "exit_price": 142.0, "exit_reason": "time", "pnl_before_fees": 2.8, "skipped": {}}
    row.update(kw)
    return row


@pytest.mark.skipif(NODE is None, reason="needs Node")
def test_each_scanner_trade_shows_strict_or_fallback(tmp_path):
    data = {"status": "ok", "sessions": [
        session("2026-12-24", pick_type="fallback", symbol="AMD"),
        session("2026-12-23", pick_type="strict"),
        session("2026-12-22", pick_type=None, symbol="SPY"),
        {"session": "2026-12-21", "recorded": True, "phase": "done", "outcome": "no_pick", "pick_type": None},
    ]}
    lines = render(tmp_path, "renderIntraday", data)
    texts = [x["text"] for x in lines]
    amd = next(x for x in lines if x["text"].startswith("AMD"))
    assert amd["text"].startswith("AMD · fallback pick · range 139–141") and "warn" in amd["cls"]
    nvda = next(x for x in lines if x["text"].startswith("NVDA"))
    assert nvda["text"].startswith("NVDA · strict pick · range") and "warn" not in nvda["cls"]
    spy = next(t for t in texts if t.startswith("SPY"))
    assert "pick" not in spy  # not recorded: no tag, never a guess
    assert not any("pick ·" in t or t.endswith(" pick") for t in texts if t.startswith("2026-12-21"))


@pytest.mark.skipif(NODE is None, reason="needs Node")
def test_today_chip_names_a_fallback_scan(tmp_path):
    data = {"daily": {"status": "ok", "runs": []}, "kill_switches": {"status": "unavailable"},
            "alarms": {"status": "ok", "firing": 0, "alarms": []},
            "intraday": {"status": "ok", "sessions": [session("2026-12-24", pick_type="fallback")]}}
    texts = [x["text"] for x in render(tmp_path, "renderToday", data)]
    assert "Scan 2026-12-24: exited (fallback pick)" in texts
    data["intraday"]["sessions"][0]["pick_type"] = None
    texts = [x["text"] for x in render(tmp_path, "renderToday", data)]
    assert "Scan 2026-12-24: exited" in texts
