#!/usr/bin/env python3
"""The stats page's script must parse (a syntax error leaves the page stuck on "Loading…", and the
image tests only check that the page is served) and must tell the days the room was on from the
days it was off, in records with and without the room's own notes. Needs Node.js."""
import re
import subprocess
import sys
import tempfile
from pathlib import Path

# Runs the page's script with stand-ins for the browser, on records for the last five days: one with
# only a short check, as rooms recorded them before they counted them; one with only the room's note
# that it is on; one with nothing; one with a player; and today, with only the note.
DAYS = """
const noon = ago => { const d = new Date(); d.setHours(12, 0, 0, 0); d.setDate(d.getDate() - ago); return d; };
const session = (name, ago, seconds, played) => JSON.stringify({
  name, ip: "192.0.2.1", joined: noon(ago), left: new Date(noon(ago).getTime() + seconds * 1000),
  seconds, ended: "left", played, games: [], ping_ms: 50, rating: "" });
const records = [session("short-check", 4, 0, false), JSON.stringify({ on: noon(3) }),
                 session("generated-player", 1, 600, true), JSON.stringify({ on: noon(0) }), ""].join("\\n");
const view = {};
const element = { classList: { toggle() {} }, dataset: {} };
globalThis.document = { addEventListener() {}, querySelectorAll: () => [],
                        getElementById: id => id === "view" ? view : id === "alltop" ? null : element };
globalThis.window = { addEventListener() {} };
globalThis.location = { hash: "" };
globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.setInterval = () => {};
globalThis.fetch = async () => ({ ok: true, text: async () => records });
setTimeout(() => {
  const title = ago => {
    const day = noon(ago).toLocaleDateString("en-AU", { day: "numeric", month: "short" });
    return (view.innerHTML.match(new RegExp(`title="${day}: ([^"]*)"`)) || [])[1];
  };
  const shown = [4, 3, 2, 1, 0].map(title).join(", ");
  const expected = "0 players, 0 players, no records, 1 player, 0 players";
  if (shown !== expected) { console.error(`days shown as: ${shown}\\nexpected: ${expected}`); process.exit(1); }
}, 50);
"""


def node(path, *options):
    result = subprocess.run(["node", *options, str(path)], capture_output=True, text=True, encoding="utf-8")
    if result.returncode != 0:
        sys.exit(f"stats/index.html {path.stem}:\n{result.stderr}")


page = (Path(__file__).resolve().parent.parent / "stats" / "index.html").read_text(encoding="utf-8")
scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
assert scripts, "no <script> in stats/index.html"
with tempfile.TemporaryDirectory() as tmp:
    for i, script in enumerate(scripts):
        path = Path(tmp) / f"script{i}.js"
        path.write_text(script, encoding="utf-8")
        node(path, "--check")
    path = Path(tmp) / "days.js"
    path.write_text(DAYS + scripts[0], encoding="utf-8")
    node(path)
print(f"stats page: {len(scripts)} script(s) parse, days on and off are told apart")
