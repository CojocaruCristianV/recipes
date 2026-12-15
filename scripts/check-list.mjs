// Tests the shopping list logic (the LIST block in index.html): adding items, duplicates,
// ticking, resetting, removing bought items and the shopping-trip lifecycle.
//
// Usage: node scripts/check-list.mjs [index.html]
// Exits with 1 when a check fails. No dependencies.

import { readFileSync } from "node:fs";
import vm from "node:vm";

const htmlPath = process.argv[2] || "index.html";
const html = readFileSync(htmlPath, "utf8");
const START = "/* ---- shopping list: items and trips (start) ---- */";
const END = "/* ---- shopping list: items and trips (end) ---- */";
const a = html.indexOf(START), b = html.indexOf(END);
if (a < 0 || b < a) {
  console.log("ERROR " + htmlPath + ": the shopping list block was not found (its start / end comments are missing)");
  process.exit(1);
}
const fold = (s) => String(s || "").normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase();
const LIST = vm.runInContext(html.slice(a, b) + "\nLIST;", vm.createContext({ fold }));

let failed = 0, passed = 0;
function check(name, cond, info) {
  if (cond) { passed++; return; }
  failed++;
  console.log("FAIL  " + name + (info !== undefined ? "  " + JSON.stringify(info) : ""));
}
const H = 3600000;

// ----- adding -----
{
  const g = [];
  let r = LIST.add(g, "A", "Soup", ["2 carrots"]);
  check("add one item", r.added === 1 && g.length === 1 && g[0].items.length === 1, r);
  r = LIST.add(g, "A", "Soup", ["1 onion", "2 cloves garlic", "salt"]);
  check("add several items in one operation", r.added === 3 && g[0].items.length === 4, r);
  r = LIST.add(g, "A", "Soup", ["2 Carrots", "  salt "]);
  check("no duplicates (case and spaces ignored)", r.added === 0 && r.already === 2 && g[0].items.length === 4, r);
  r = LIST.add(g, "A", "Soup", ["pepper", "pepper"]);
  check("same line twice in one add is added once", r.added === 1 && r.already === 1, r);
  r = LIST.add(g, "B", "Bread", ["salt"]);
  check("same text from another recipe is its own group", r.added === 1 && g.length === 2 && g[0].id === "B", r);
  check("status open", LIST.status(g, "A", "salt") === "open");
  check("status unknown", LIST.status(g, "A", "sugar") === "");
  g[1].items[0].c = true;
  check("status done", LIST.status(g, "A", "2 carrots") === "done");
  r = LIST.add(g, "A", "Soup", ["2 carrots"]);
  check("adding a ticked item again unticks it", r.unticked === 1 && r.added === 0 && !g[1].items[0].c, r);
  check("quantities kept as written", g[1].items[0].t === "2 carrots");
  r = LIST.add(g, "A", "", ["", "   "]);
  check("empty lines ignored", r.added === 0 && g[1].name === "Soup", r);
}

// ----- ticking, reset, remove -----
{
  const g = [];
  LIST.add(g, "A", "Soup", ["a", "b", "c"]);
  LIST.add(g, "B", "Bread", ["d"]);
  g[0].items[0].c = true; g[1].items[1].c = true;
  check("ticked count", LIST.ticked(g) === 2 && LIST.total(g) === 4);
  check("untickAll", LIST.untickAll(g) === 2 && LIST.ticked(g) === 0 && LIST.total(g) === 4);
  g[0].items[0].c = true; g[1].items[0].c = true;
  const n = LIST.removeTicked(g);
  check("removeTicked removes bought items and empty groups", n === 2 && g.length === 1 && g[0].id === "A" && g[0].items.length === 2, g);
}

// ----- trips -----
{
  const g = [];
  LIST.add(g, "A", "Soup", ["a", "b", "c"]);
  const t0 = 1_000_000_000_000;
  let b = LIST.beginTick(g, null, t0);
  check("first tick starts a trip", b.trip.start === t0 && b.reset === 0, b);
  g[0].items[0].c = true;
  let trip = b.trip;
  b = LIST.beginTick(g, trip, t0 + 2 * H);
  check("ticks are kept during an active trip", b.reset === 0 && g[0].items[0].c && b.trip.start === t0 && b.trip.last === t0 + 2 * H, b);
  g[0].items[1].c = true;
  trip = b.trip;
  check("trip active within the idle time", LIST.active(trip, t0 + 2 * H + LIST.TRIP_IDLE_MS - 1));
  check("trip over after the idle time", !LIST.active(trip, t0 + 2 * H + LIST.TRIP_IDLE_MS));
  const later = t0 + 2 * H + LIST.TRIP_IDLE_MS + 1;
  b = LIST.beginTick(g, trip, later);
  check("new trip resets the last trip's ticks", b.reset === 2 && LIST.ticked(g) === 0 && b.trip.start === later, b);
  check("no trip: not active", !LIST.active(null, later));
}

// ----- the same list on another device (exported / imported JSON) -----
{
  const g = [];
  LIST.add(g, "A", "Soup", ["a", "b"]);
  g[0].items[0].c = true;
  const copy = JSON.parse(JSON.stringify(g));
  check("list survives a JSON round trip", LIST.status(copy, "A", "a") === "done" && LIST.status(copy, "A", "b") === "open");
}

console.log((failed ? "FAILED" : "OK   ") + "  shopping list: " + passed + " passed, " + failed + " failed");
process.exit(failed ? 1 : 0);
