// Checks the combined shopping list (the SHOP block in index.html), and the recipe page's
// amounts: multiplied (1/2x, 2x, 3x) and converted to metric or US units.
//
// - Runs the ingredient matching on fixed examples (same ingredient written in different ways,
//   amounts added up, unit conversions, vague amounts) and fails when a result changes.
// - Reads every ingredient in recipes.json and lists the lines it could not read, so new
//   recipe formats can be handled. Those lines are still shown on the list, unchanged.
// - Multiplies and converts fixed example lines and temperatures, and checks that every line in
//   recipes.json is shown unchanged as written and gives clean text in every other setting.
//
// Usage: node scripts/check-shopping.mjs [index.html] [recipes.json] [--all]
//   --all  also prints how every ingredient in recipes.json was read.
// Exits with 1 when an example fails. No dependencies.

import { readFileSync } from "node:fs";
import vm from "node:vm";

const args = process.argv.slice(2);
const showAll = args.includes("--all");
const files = args.filter((a) => !a.startsWith("--"));
const htmlPath = files[0] || "index.html";
const jsonPath = files[1] || "recipes.json";

// ----- load the SHOP block -----
const html = readFileSync(htmlPath, "utf8");
const START = "/* ---- shopping list: combined view (start) ---- */";
const END = "/* ---- shopping list: combined view (end) ---- */";
const a = html.indexOf(START), b = html.indexOf(END);
if (a < 0 || b < a) {
  console.log("ERROR " + htmlPath + ": the combined shopping list block was not found (its start / end comments are missing)");
  process.exit(1);
}
const fold = (s) => String(s || "").normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
const ctx = vm.createContext({ fold });
const SHOP = vm.runInContext(html.slice(a, b) + "\nSHOP;", ctx);

// ----- examples -----
let failed = 0, passed = 0;
const group = (name, items) => ({ id: name, name, items: items.map((t) => (typeof t === "string" ? { t, c: false } : t)) });
// Each case: recipes as [name, [lines]], then the expected combined lines ("Name - amount", with an em dash).
function expectList(title, recipes, want) {
  const got = SHOP.combine(recipes.map(([n, l]) => group(n, l))).map((e) => e.text);
  const ok = JSON.stringify(got) === JSON.stringify(want);
  if (ok) { passed++; return; }
  failed++;
  console.log("FAIL " + title + "\n  want: " + JSON.stringify(want) + "\n  got:  " + JSON.stringify(got));
}

expectList("eggs from two recipes are added up",
  [["A", ["2 eggs"]], ["B", ["3 eggs"]]],
  ["Eggs \u2014 5"]);
expectList("parsley in tablespoons, cups and a bunch: a little over a cup is a cup",
  [["A", ["1 tablespoon of parsley"]], ["B", ["1 cup chopped parsley"]], ["C", ["a bunch of parsley"]]],
  ["Parsley \u2014 1 bunch + 1 cup"]);
expectList("teaspoons and tablespoons add up to the next spoon, no ~",
  [["A", ["1 tbsp olive oil", "~1 tsp vanilla extract"]], ["B", ["2 tsp olive oil", "1 Tsp Vanilla Extract"]]],
  ["Olive oil \u2014 2 tbsp", "Vanilla extract \u2014 2 tsp"]);
expectList("grams, kilograms, and spoons of butter turned into grams",
  [["A", ["~170 g butter"]], ["B", ["150g Unsalted Butter, softened", "2 tbsp butter"]], ["C", ["1 kg flour", "250 g plain flour"]]],
  ["All purpose flour \u2014 1.25 kg", "Butter \u2014 200 g", "Unsalted butter \u2014 150 g"]);
expectList("salt and pepper are listed last; notes only when there is no amount",
  [["A", ["Salt, to taste", "salt and pepper"]], ["B", ["1 pinch salt", "Large pinch of Salt", "Black pepper (to taste)"]]],
  ["Black pepper \u2014 to taste", "Salt \u2014 2 pinches"]);
expectList("garlic cloves written three ways",
  [["A", ["3 cloves garlic, minced (~10 g)"]], ["B", ["2 garlic cloves, minced"]], ["C", ["~3 cloves garlic, sliced", "1 whole head garlic, halved"]]],
  ["Garlic \u2014 8 cloves + 1 head"]);
expectList("spring onions, green onions and scallions",
  [["A", ["4 spring onions, finely chopped"]], ["B", ["2 green onions"]], ["C", ["green onions, generous amount", "1 bunch scallions"]]],
  ["Spring onions \u2014 6 + 1 bunch"]);
expectList("ranges count the larger number, fractions, and lemon juice in lemons",
  [["A", ["4-5 medium carrots, sliced (270 g)", "1/2 cup water", "juice of 1 lemon"]],
   ["B", ["1 1/4 cups water", "\u00bd cup water", "3 tbsp lemon juice", "Juice of 2 lemons"]]],
  ["Carrots \u2014 5", "Lemons \u2014 4", "Water \u2014 2 1/4 cups"]);
expectList("limes, lime juice and chopped spring onion",
  [["A", ["1 lime", "2 tbsp lime juice", "2 spring onions"]], ["B", ["Juice of 1/2 lime", "1/4 cup chopped spring onions"]]],
  ["Limes \u2014 3", "Spring onions \u2014 4"]);
expectList("egg yolks and whites are bought as eggs; singular when one",
  [["A", ["3 Egg Yolks", "1 fried egg"]], ["B", ["7 egg yolks", "1 egg white"]], ["C", ["1 egg"]]],
  ["Eggs \u2014 13"]);
expectList("one egg",
  [["A", ["1 egg yolk"]]],
  ["Egg \u2014 1"]);
expectList("lines that cannot be read are kept, and merged when they are the same",
  [["A", ["TBD: spices", "Salt for boiling"]], ["B", ["TBD: spices"]]],
  ["TBD: spices", "Salt \u2014 for boiling"]);
expectList("spoons add up to tablespoons, and just under a cup is a cup",
  [["A", ["1 tbsp soy sauce", "~3/4 cup butter", "1 tbsp sugar"]], ["B", ["1 1/2 tsp soy sauce", "3 tbsp butter", "1 tsp sugar", "1 tsp butter"]]],
  ["Butter \u2014 1 cup", "Soy sauce \u2014 1 1/2 tbsp", "Sugar \u2014 1 1/2 tbsp"]);
expectList("light soy sauce is soy sauce; dark soy sauce is not",
  [["A", ["1 tbsp light soy sauce", "1 tsp dark soy sauce"]], ["B", ["1 tbsp soy sauce"]]],
  ["Dark soy sauce \u2014 1 tsp", "Soy sauce \u2014 2 tbsp"]);
expectList("cups and grams of flour are one weight; of water one volume",
  [["A", ["2 tbsp flour", "2 tbsp water"]], ["B", ["250 g all-purpose flour", "240 g water", "1/2 cup reserved pasta water"]]],
  ["All purpose flour \u2014 270 g", "Water \u2014 390 ml"]);
expectList("a cup and ounces of butter",
  [["A", ["1/2 cup butter"]], ["B", ["4 oz butter"]]],
  ["Butter \u2014 8 oz"]);
expectList("garlic: minced spoons and plain numbers are cloves",
  [["A", ["1 tbsp minced garlic", "4 cloves garlic"]], ["B", ["2 garlic, crushed", "1/2 tsp garlic powder"]]],
  ["Garlic \u2014 9 cloves", "Garlic powder \u2014 1/2 tsp"]);
expectList("coconut milk in 400 ml cans, rounded up",
  [["A", ["1 1/2 cups coconut milk"]], ["B", ["1 can (400 ml) coconut milk"]]],
  ["Coconut milk \u2014 2 cans"]);
expectList("T is a tablespoon, t a teaspoon, C a cup",
  [["A", ["2 T miso", "1.5 C water"]], ["B", ["1 t miso", "1/2 c water"]]],
  ["Miso \u2014 2 1/2 tbsp", "Water \u2014 2 cups"]);
expectList("odd unit words: no, pcs, btl, block, portion",
  [["A", ["1 no Onion", "3 Italian sausages", "1/3 btl Red Wine", "~1 block (200 g) super firm tofu"]],
   ["B", ["1/2 no Onion", "2 pcs Italian sausage", "2 portions udon noodles", "1 block super firm tofu"]]],
  ["Italian sausages \u2014 5", "Onions \u2014 2", "Red wine \u2014 1 bottle", "Super firm tofu \u2014 2 blocks", "Udon noodles \u2014 2 portions"]);
expectList("herb leaves are the herb; bay leaves stay bay leaves",
  [["A", ["10 fresh basil leaves", "2 bay leaves"]], ["B", ["1 bunch basil", "Handful fresh mint leaves", "1 bay leaf"]]],
  ["Basil \u2014 10 leaves + 1 bunch", "Bay leaves \u2014 3", "Mint \u2014 1 handful"]);
expectList("spring onion stalks are spring onions; a pinch next to a spoon is left out",
  [["A", ["2 spring onions", "1 tsp sugar"]], ["B", ["~1 stalk spring onion", "1 dash sugar", "1 dash fish sauce"]]],
  ["Fish sauce \u2014 1 dash", "Spring onions \u2014 3", "Sugar \u2014 1 tsp"]);
expectList("optional only when every line says so; half a lemon is one lemon",
  [["A", ["2 peaches (optional)", "1 tbsp sesame seeds (optional)", "1/2 lemon"]], ["B", ["1 tbsp sesame seeds"]]],
  ["Lemon \u2014 1", "Peaches \u2014 2 (optional)", "Sesame seeds \u2014 2 tbsp"]);
expectList("zest in fruit, cornflour is cornstarch, \"cut into\" is preparation, a raw yolk is an egg",
  [["A", ["1/2 lemon zest", "1 tbsp cornflour", "1 carrot cut into strips", "1 raw egg yolk"]],
   ["B", ["Zest of 1 lemon", "~1/2 cup cornstarch", "2 carrots", "2 eggs"]]],
  ["Carrots \u2014 3", "Cornstarch \u2014 2/3 cup", "Eggs \u2014 3", "Lemon zest \u2014 2 lemons"]);
expectList("the first choice of \"chicken or vegetable stock\" is chicken stock",
  [["A", ["2 cups chicken or vegetable stock", "1 large or 2 medium yellow onions"]], ["B", ["1 cup chicken stock"]]],
  ["Chicken stock \u2014 3 cups", "Yellow onion \u2014 1"]);
expectList("ticked lines are not counted until every line is ticked",
  [["A", [{ t: "2 eggs", c: true }, "1 cup milk"]], ["B", ["3 eggs", { t: "1 cup milk", c: true }]]],
  ["Eggs \u2014 3", "Milk \u2014 1 cup"]);

// Ticking state and sources.
{
  const list = SHOP.combine([group("A", [{ t: "2 eggs", c: true }]), group("B", [{ t: "3 eggs", c: true }, "1 onion"])]);
  const eggs = list.find((e) => e.key === "egg");
  const onion = list.find((e) => e.key === "onion");
  const ok = eggs && eggs.done && eggs.text === "Eggs \u2014 5" && JSON.stringify(eggs.sources) === '["A","B"]' &&
    JSON.stringify(eggs.refs) === "[[0,0],[1,0]]" && onion && !onion.done;
  if (ok) passed++; else { failed++; console.log("FAIL done / sources / refs: " + JSON.stringify(list)); }
}

// Usually at home: listed last and marked.
{
  const list = SHOP.combine([group("A", ["1 cup water", "Salt", "2 eggs", "pepper"])]);
  const ok = JSON.stringify(list.map((e) => e.key + ":" + e.home)) === '["egg:false","black pepper:true","salt:true","water:true"]';
  if (ok) passed++; else { failed++; console.log("FAIL usually at home: " + JSON.stringify(list.map((e) => e.key + ":" + e.home))); }
}

// US volumes the way they are measured.
[[1, "1 tsp"], [1.5, "1 1/2 tsp"], [5, "2 tbsp"], [4.5, "1 1/2 tbsp"], [12, "1/4 cup"], [15, "1/3 cup"], [18, "3/8 cup"],
  [27, "2/3 cup"], [46, "1 cup"], [51, "1 cup"], [54, "1 1/4 cups"], [0.2, "1/4 tsp"]].forEach(([tsp, want]) => {
  const got = SHOP.usVol(tsp * 4.92892);
  if (got === want) passed++; else { failed++; console.log("FAIL usVol(" + tsp + " tsp) = " + got + ", want " + want); }
});

// Amount formatting.
[[1.25, "1 1/4"], [0.333, "1/3"], [2, "2"], [0.5, "1/2"], [2.99, "3"], [1.4, "1.4"]].forEach(([x, want]) => {
  const got = SHOP.fmtNum(x);
  if (got === want) passed++; else { failed++; console.log("FAIL fmtNum(" + x + ") = " + got + ", want " + want); }
});

// ----- recipe page: amounts multiplied and converted -----
function expectLine(line, f, sys, want) {
  const got = SHOP.scaleLine(line, f, sys);
  if (got === want) { passed++; return; }
  failed++;
  console.log("FAIL scaleLine(" + JSON.stringify(line) + ", " + f + ", " + JSON.stringify(sys) + ")\n  want: " + want + "\n  got:  " + got);
}
// Multiplied, units as written.
expectLine("2 tbsp soy sauce", 0.5, "", "1 tbsp soy sauce");
expectLine("1 1/2 cups flour", 0.5, "", "3/4 cup flour");
expectLine("\u00bd cup sugar", 3, "", "1 1/2 cups sugar");
expectLine("1/3 cup oil", 0.5, "", "1/6 cup oil");
expectLine("200g flour", 2, "", "400g flour");
expectLine("~1/4 tsp white pepper", 2, "", "~1/2 tsp white pepper");
expectLine("2-3 cloves garlic", 2, "", "4-6 cloves garlic");
expectLine("1 clove garlic", 3, "", "3 cloves garlic");
expectLine("1 tablespoon butter", 2, "", "2 tablespoons butter");
expectLine("1/2 cup + 2 tbsp milk", 2, "", "1 cup + 4 tbsp milk");
expectLine("1 egg, beaten", 2, "", "2 eggs, beaten");
expectLine("2 eggs", 0.5, "", "1 egg");
expectLine("1 egg yolk", 2, "", "2 egg yolk");
expectLine("~1 can (400 ml) coconut milk", 2, "", "~2 cans (400 ml) coconut milk");
expectLine("1 (28 oz) can diced tomatoes", 2, "", "2 (28 oz) can diced tomatoes");
expectLine("1 pound (500 grams) ground sirloin", 2, "", "2 pounds (1000 grams) ground sirloin");
expectLine("2 x 400g tins tomatoes", 0.5, "", "1 x 400g tins tomatoes");
// Not amounts: left alone.
["18% cream", "5-spice powder", "00 flour", "9 inch pie crust", "Salt, to taste", "TBD: amount of rice"].forEach((l) => expectLine(l, 2, "", l));
// Converted.
expectLine("1 cup (120 g) flour", 1, "metric", "120 g flour");
expectLine("1 cup (120 g) flour", 1, "us", "1 cup flour");
expectLine("16 ounces (500 milliliters) beef broth", 1, "metric", "500 milliliters beef broth");
expectLine("1/2 cup dashi broth", 1, "metric", "120 ml dashi broth");
expectLine("8 oz cream cheese", 2, "metric", "450 g cream cheese");
expectLine("3 lbs beef", 1, "metric", "1.36 kg beef");
expectLine("2 tbsp soy sauce", 1, "metric", "2 tbsp soy sauce");
expectLine("200g flour", 1, "us", "7 oz flour");
expectLine("250 ml stock", 1, "us", "1 cup stock");
expectLine("100-150 ml water", 2, "us", "3/4-1 1/4 cups water");
expectLine("1 kg potatoes", 1, "us", "2 1/4 lb potatoes");
expectLine("30ml hot water (80 degrees C)", 1, "us", "2 tbsp hot water (176\u00b0F)");
expectLine("~1 can (400 ml) coconut milk", 1, "us", "~1 can (1 2/3 cups) coconut milk");
expectLine("200 g flour", 1, "metric", "200 g flour");
// Temperatures in steps.
[["Bake at 180\u00b0C for 20 min", "us", "Bake at 350\u00b0F for 20 min"],
  ["Preheat oven to 350\u00b0F/180\u00b0C.", "us", "Preheat oven to 350\u00b0F/180\u00b0C."],
  ["Heat oven to 400F", "metric", "Heat oven to 200\u00b0C"],
  ["Bake at 200-220\u00b0C", "us", "Bake at 400-425\u00b0F"],
  ["Cook until it reaches 63\u00b0C", "us", "Cook until it reaches 145\u00b0F"],
  ["Add 2 c water", "us", "Add 2 c water"],
  ["Bake at 180\u00b0C", "", "Bake at 180\u00b0C"],
].forEach(([t, sys, want]) => {
  const got = SHOP.convertTemps(t, sys);
  if (got === want) passed++; else { failed++; console.log("FAIL convertTemps(" + JSON.stringify(t) + ", " + sys + ") = " + got + ", want " + want); }
});

console.log(passed + " passed, " + failed + " failed");

// ----- every ingredient in recipes.json -----
let recipes = [];
try { recipes = JSON.parse(readFileSync(jsonPath, "utf8")); } catch (e) { console.log("Skipping " + jsonPath + ": " + e.message); }
if (Array.isArray(recipes) && recipes.length) {
  const lines = recipes.flatMap((r) => (Array.isArray(r.ingredients) ? r.ingredients : []));
  const unread = lines.filter((l) => SHOP.parseLine(l).some((p) => p.raw));
  if (showAll) {
    lines.forEach((l) => {
      const parts = SHOP.parseLine(l).map((p) => p.raw ? "(kept as is)" :
        p.key + " | " + (p.qty == null ? "-" : p.qty) + " " + (p.u ? p.u.unit : "") + (p.notes.length ? " | " + p.notes.join(", ") : ""));
      console.log(JSON.stringify(l) + "\n    " + parts.join("\n    "));
    });
  }
  const merged = SHOP.combine(recipes.map((r, i) => group(r.name || "Recipe " + i, Array.isArray(r.ingredients) ? r.ingredients : [])));
  const shared = merged.filter((e) => e.sources.length > 1);
  console.log(lines.length + " ingredient lines in " + jsonPath + ": " + merged.length + " combined entries, " +
    shared.length + " used by more than one recipe, " + unread.length + " kept as is");
  shared.forEach((e) => console.log("  " + e.text + "   (" + e.sources.length + " recipes)"));
  unread.forEach((l) => console.log("  kept as is: " + l));

  // Recipe page: shown exactly as written at 1x, and clean text in every other setting.
  const settings = [[0.5, ""], [2, ""], [3, ""], [1, "metric"], [2, "metric"], [1, "us"], [0.5, "us"]];
  let bad = 0;
  lines.forEach((l) => {
    if (SHOP.scaleLine(l, 1, "") !== l) { bad++; console.log("FAIL changed at 1x as written: " + JSON.stringify(l)); }
    settings.forEach(([f, sys]) => {
      const o = SHOP.scaleLine(l, f, sys);
      if (typeof o !== "string" || !o.trim() || /NaN|undefined|Infinity/.test(o) || (/ {2}/.test(o) && !/ {2}/.test(l))) {
        bad++;
        console.log("FAIL scaleLine(" + JSON.stringify(l) + ", " + f + ", " + JSON.stringify(sys) + ") = " + JSON.stringify(o));
      }
    });
  });
  const steps = recipes.flatMap((r) => (Array.isArray(r.steps) ? r.steps : []));
  steps.forEach((t) => ["us", "metric"].forEach((sys) => {
    if (/NaN|undefined/.test(SHOP.convertTemps(t, sys))) { bad++; console.log("FAIL convertTemps(" + JSON.stringify(t) + ", " + sys + ")"); }
  }));
  const changed = (f, sys) => lines.filter((l) => SHOP.scaleLine(l, f, sys) !== l).length;
  console.log("Recipe page: " + changed(2, "") + " of " + lines.length + " lines change at 2x, " + changed(1, "metric") + " in metric, " +
    changed(1, "us") + " in US units; " + bad + " problems");
  if (bad) failed += bad;
}

process.exit(failed ? 1 : 0);
