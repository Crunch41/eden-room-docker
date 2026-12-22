#!/usr/bin/env python3
"""The stats page's script must parse (a syntax error leaves the page stuck on "Loading…", and the
image tests only check that the page is served) and must show the right things: days the room was on,
off, or missing from the lobby; only the part of a session that lies in the period; new sessions
without fetching the whole file again; the old figures when a refresh fails; who is in the room now;
and the front page for a broken link. Needs Node.js."""
import re
import subprocess
import sys
import tempfile
from pathlib import Path

# Stand-ins for the browser and the server around the page's script. `file` is the sessions file
# (null: the server is down); it is served whole or from a byte on, as BusyBox's httpd does.
BROWSER = r"""
const elements = {};
const element = id => elements[id] ??= { classList: { toggle() {} }, dataset: {}, innerHTML: "" };
globalThis.document = { addEventListener() {}, querySelectorAll: () => [],
                        getElementById: id => id === "alltop" ? null : element(id) };
globalThis.window = { addEventListener() {} };
globalThis.location = { hash: "" };
globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.setInterval = () => {};
let file = "", now = null, served = [];
globalThis.fetch = async (path, { headers } = {}) => {
  if (file === null) throw new TypeError("fetch failed");
  if (path === "data/now.json") return { ok: now !== null, status: now ? 200 : 404, json: async () => now };
  const all = Buffer.from(file), from = headers?.Range ? Number(headers.Range.match(/^bytes=(\d+)-$/)[1]) : 0;
  const partial = headers?.Range && from < all.length;
  const body = partial ? all.subarray(from) : all;
  served.push(body.length);
  return { ok: true, status: partial ? 206 : 200,
           arrayBuffer: async () => body.buffer.slice(body.byteOffset, body.byteOffset + body.length) };
};

const noon = ago => { const d = new Date(); d.setHours(12, 0, 0, 0); d.setDate(d.getDate() - ago); return d; };
const midnight = ago => { const d = noon(ago); d.setHours(0, 0, 0, 0); return d; };
const line = record => JSON.stringify(record) + "\n";
const session = (name, start, seconds, played = true) => line({
  name, ip: "192.0.2.1", joined: start, left: new Date(start.getTime() + seconds * 1000),
  seconds, ended: "left", played, games: played ? [{ name: "Generated game", id: "0000000000000001", seconds }] : [],
  ping_ms: 50, rating: "" });

const view = () => element("view").innerHTML;
const same = (what, shown, expected) => {
  if (shown !== expected) { console.error(`${what}: ${shown}\nexpected: ${expected}`); process.exit(1); }
};
const day = ago => {
  const label = noon(ago).toLocaleDateString("en-AU", { day: "numeric", month: "short" });
  return (view().match(new RegExp(`title="${label}: ([^"]*)"`)) || [])[1];
};
const hoursPlayed = () => (view().match(/Hours played<\/p><b>([^<]*)/) || [])[1];
"""

# Records for the last seven days: one with only a short check, as rooms recorded them before they
# counted them; one with only the room's note that it is on; one with nothing; one with a player;
# one that got no checks, as the note at the end of it says; one that got some; and today.
SCENARIO = r"""
(async () => {
  await load();
  same("days", [6, 5, 4, 3, 2, 1, 0].map(day).join(", "),
       "0 players, 0 players, no records, 1 player, nobody could find the room, 0 players, 0 players");
  same("hours played", hoursPlayed(), "1.0");

  const before = Buffer.byteLength(file);
  file += session("naïve-player", new Date(Date.now() - 3600000), 3600) + '{"name":"half a li';
  served = [];
  await load();
  same("hours after a new session", hoursPlayed(), "2.0");
  same("bytes fetched for it", served.join(), String(Buffer.byteLength(file) - before + 1));
  await load();
  same("hours after a refresh with nothing new", hoursPlayed(), "2.0");

  now = { at: new Date(), players: [{ name: "generated-<b>", joined: new Date(), game: "Generated game" }] };
  await load();
  same("players now", element("status").innerHTML, "In the room now: generated-&lt;b&gt; (Generated game)");
  now = { at: new Date(), players: [] };
  await load();
  same("empty room", element("status").innerHTML, "In the room now: nobody");
  now.at = new Date(Date.now() - 600000);
  await load();
  same("room that stopped writing", element("status").innerHTML, "");

  const saved = file;
  file = null;
  await load();
  same("hours when a refresh fails", hoursPlayed(), "2.0");
  same("note when a refresh fails", element("status").innerHTML.includes("Couldn't refresh. These figures are from Today"), true);
  file = saved.split("\n").slice(2).join("\n");  // cleaned up: shorter
  await load();
  same("hours after the file was replaced", hoursPlayed(), "2.0");
  same("first day after the file was replaced", day(6), "no records");

  // Played for 4 hours, 1 of them in the last 7 days.
  file = session("long-player", new Date(Date.now() - 7 * 86400000 - 3 * 3600000), 4 * 3600);
  state.days = 7;
  await load();
  same("hours in the period", hoursPlayed(), "1.0");
  same("hours of a game in the period", view().includes("</i>1.0h"), true);
  state.days = 0;
  render();
  same("hours in all", hoursPlayed(), "4.0");

  location.hash = "#p=long%";
  render();
  same("a broken link shows the front page", hoursPlayed(), "4.0");
  location.hash = "#p=" + encodeURIComponent("long-player\u0000192.0.x.x");
  render();
  same("a player's page", view().includes("All players"), true);
  process.exit(0);
})().catch(error => { console.error(error); process.exit(1); });
"""
RECORDS = r"""
file = session("short-check", noon(6), 0, false) + line({ on: noon(5) })
     + session("generated-player", noon(3), 3600) + line({ on: midnight(2), checks: 280 })
     + line({ on: midnight(1), checks: 0 }) + line({ on: midnight(0), checks: 250 });
"""


def node(path, *options):
    result = subprocess.run(["node", *options, str(path)], capture_output=True, text=True, encoding="utf-8")
    if result.returncode != 0:
        sys.exit(f"stats/index.html {path.stem}:\n{result.stderr}")


page = (Path(__file__).resolve().parent.parent / "stats" / "index.html").read_text(encoding="utf-8")
scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
assert len(scripts) == 1, "stats/index.html has one <script>"
assert scripts[0].count("\nload();\n") == 1, "the page's script calls load() once"
with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp) / "script.js"
    path.write_text(scripts[0], encoding="utf-8")
    node(path, "--check")
    path = Path(tmp) / "scenario.js"
    path.write_text(BROWSER + RECORDS + scripts[0].replace("\nload();\n", "\n").replace('"use strict";', "", 1) + SCENARIO,
                    encoding="utf-8")
    node(path)
print("stats page: parses, and shows days, periods, refreshes, failures and links as it should")
