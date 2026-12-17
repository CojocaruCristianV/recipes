// Checks the week plan helpers (the PLAN block in index.html): the days of the coming week,
// reading a stored plan, planning a recipe on several days, moving it, and which recipes are
// still to cook (and how many times) when the plan goes to the shopping list.
//
// Usage: node scripts/check-plan.mjs [index.html]
// Exits with 1 when an example fails. No dependencies.

import { readFileSync } from "node:fs";
import vm from "node:vm";

const htmlPath = process.argv[2] || "index.html";
const html = readFileSync(htmlPath, "utf8");
const START = "/* ---- week plan (start) ---- */", END = "/* ---- week plan (end) ---- */";
const a = html.indexOf(START), b = html.indexOf(END);
if (a < 0 || b < a) {
  console.log("ERROR " + htmlPath + ": the week plan block was not found (its start / end comments are missing)");
  process.exit(1);
}
const src = html.slice(a, b);
// Older iPhones cannot read look-behind in a pattern, and one such pattern stops the whole site.
if (/\(\?<[=!]/.test(src)) { console.log("FAIL the week plan block uses a look-behind pattern"); process.exit(1); }
const PLAN = vm.runInContext(src + "\nPLAN;", vm.createContext({}));

let passed = 0, failed = 0;
function eq(title, got, want) {
  const g = JSON.stringify(got), w = JSON.stringify(want);
  if (g === w) { passed++; return; }
  failed++;
  console.log("FAIL " + title + "\n  want: " + w + "\n  got:  " + g);
}

// Days: local dates, across a month and a year end.
eq("seven days from 29 Dec", PLAN.days(new Date(2026, 11, 29, 23, 30), 7),
  ["2026-12-29", "2026-12-30", "2026-12-31", "2027-01-01", "2027-01-02", "2027-01-03", "2027-01-04"]);
eq("day key", PLAN.dayKey(new Date(2027, 1, 3)), "2027-02-03");

// A stored plan: unreadable entries and repeats are left out.
eq("clean", PLAN.clean([{ id: "a", day: "2026-12-17" }, { id: "a", day: "2026-12-17" }, { id: "b", day: "" }, { id: "", day: "" },
  { id: "c", day: "tomorrow" }, null, "x", { id: "d", day: "2026-12-18", extra: 1 }]),
  [{ id: "a", day: "2026-12-17" }, { id: "b", day: "" }, { id: "d", day: "2026-12-18" }]);
eq("clean of something that is not a list", PLAN.clean({ a: 1 }), []);

// Planning on several days, and taking a day off again.
{
  const l = [];
  eq("toggle adds", PLAN.toggle(l, "a", "2026-12-17"), true);
  PLAN.toggle(l, "a", "2026-12-19");
  PLAN.toggle(l, "b", "");
  eq("planned on two days", l.filter((e) => e.id === "a").map((e) => e.day), ["2026-12-17", "2026-12-19"]);
  eq("toggle takes off", PLAN.toggle(l, "a", "2026-12-17"), false);
  eq("after taking off", l, [{ id: "a", day: "2026-12-19" }, { id: "b", day: "" }]);
  eq("has", [PLAN.has(l, "a", "2026-12-19"), PLAN.has(l, "a", "2026-12-17")], [true, false]);
}

// Moving: to a free day, and onto a day it is already on (the two become one).
{
  const l = [{ id: "a", day: "2026-12-17" }, { id: "a", day: "2026-12-18" }, { id: "b", day: "" }];
  PLAN.move(l, 2, "2026-12-20");
  eq("move to a free day", l[2], { id: "b", day: "2026-12-20" });
  PLAN.move(l, 0, "2026-12-18");
  eq("move onto the same recipe's day", l, [{ id: "a", day: "2026-12-18" }, { id: "b", day: "2026-12-20" }]);
}

// Still to cook from today: earlier days are left out; any day counts; two days count twice.
{
  const l = [{ id: "old", day: "2026-12-10" }, { id: "a", day: "2026-12-17" }, { id: "b", day: "" }, { id: "a", day: "2026-12-21" },
    { id: "old", day: "2026-12-16" }, { id: "c", day: "2026-12-30" }];
  eq("past", l.map((e) => PLAN.past(e, "2026-12-17")), [true, false, false, false, true, false]);
  eq("upcoming", PLAN.upcoming(l, "2026-12-17"), [["a", 2], ["b", 1], ["c", 1]]);
}

console.log("week plan: " + passed + " passed, " + failed + " failed");
process.exit(failed ? 1 : 0);
