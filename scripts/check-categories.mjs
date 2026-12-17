// Checks the tidier categories the site shows (the CAT block in index.html): type names that
// mean the same thing shown as one, main ingredients worked out from the name and ingredients,
// and time ranges.
//
// - Runs fixed examples ("chicken stock" is not chicken, "fish sauce" is not fish, rice "to
//   serve" is not a rice dish...) and fails when a result changes.
// - Prints how many recipes in recipes.json get each type, main ingredient and time range.
//
// Usage: node scripts/check-categories.mjs [index.html] [recipes.json] [--list "Main ingredient"]
//   --list NAME  also prints every recipe that gets that main ingredient.
// Exits with 1 when an example fails. No dependencies.

import { readFileSync } from "node:fs";
import vm from "node:vm";

const args = process.argv.slice(2);
const li = args.indexOf("--list");
const listName = li >= 0 ? args[li + 1] : "";
const files = args.filter((a, i) => !a.startsWith("--") && (li < 0 || i !== li + 1));
const htmlPath = files[0] || "index.html";
const jsonPath = files[1] || "recipes.json";

const html = readFileSync(htmlPath, "utf8");
const START = "/* ---- categories (start) ---- */";
const END = "/* ---- categories (end) ---- */";
const a = html.indexOf(START), b = html.indexOf(END);
if (a < 0 || b < a) {
  console.log("ERROR " + htmlPath + ": the categories block was not found (its start / end comments are missing)");
  process.exit(1);
}
const block = html.slice(a, b);
// Older iPhones cannot parse regex lookbehind, and one parse error stops the whole site.
if (/\(\?<[=!]/.test(block)) {
  console.log("ERROR the categories block uses regex lookbehind, which older iPhones cannot parse");
  process.exit(1);
}
const fold = (s) => String(s || "").normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
const CAT = vm.runInContext(block + "\nCAT;", vm.createContext({ fold }));

let failed = 0, passed = 0;
const same = (x, y) => JSON.stringify(x) === JSON.stringify(y);
function expect(what, got, want) {
  if (same(got, want)) { passed++; return; }
  failed++;
  console.log("FAIL  " + what + "\n      got  " + JSON.stringify(got) + "\n      want " + JSON.stringify(want));
}

// ----- types -----
[
  ["Main Course", "Main"], ["Dinner", "Main"], ["dinner", "Main"], ["Beef", "Main"], ["Entrée", "Main"],
  ["Afternoon Kaffee", "Dessert"], ["Desserts", "Dessert"], ["Side dish", "Side"],
  ["Main", "Main"], ["Noodles", "Noodles"], ["Condiment", "Condiment"], ["", ""],
].forEach(([t, want]) => expect("type " + JSON.stringify(t), CAT.tidyType(t), want));

// ----- main ingredients: [name, lines, expected] -----
[
  ["Chicken Pad Thai", ["200 g rice noodles", "2 chicken thighs", "1 cup bean sprouts", "2 tbsp fish sauce"], ["Chicken", "Noodles"]],
  ["Vegetable Soup", ["1 l chicken stock", "2 carrots", "1 tsp chicken bouillon powder"], []],
  ["Thai Basil Tofu", ["300 g firm tofu", "2 tbsp fish sauce", "Steamed rice, for serving"], ["Tofu"]],
  ["Paprika Chicken and Rice", ["1 cup long grain rice", "2 tbsp rice vinegar"], ["Chicken", "Rice"]],
  ["Spring Rolls", ["8 rice paper sheets", "100 g rice vermicelli"], ["Noodles"]],
  ["Custard Donuts", ["1 vanilla bean", "3 eggs", "500 g flour"], []],
  ["Beef Chili", ["500 g ground beef", "1 can kidney beans", "1 tbsp beef bouillon"], ["Beef", "Beans & lentils"]],
  ["Green Bean Salad", ["300 g green beans", "1 tbsp black bean sauce"], []],
  ["Onion Bhaji", ["5 tbsp chickpea flour", "2 onions"], []],
  ["Seared Salmon Steaks", ["2 salmon steaks", "1 lemon"], ["Fish & seafood"]],
  ["Beefsteak Tomato Salad", ["2 beefsteak tomatoes", "mozzarella"], []],
  ["Garlic Egg Noodles", ["200 g egg noodles", "2 cloves garlic"], ["Noodles"]],
  ["Egg Fried Rice", ["2 cups cooked rice", "3 eggs"], ["Rice", "Eggs"]],
  ["Spaghetti Carbonara", ["200 g spaghetti", "100 g guanciale", "3 egg yolks"], ["Pasta", "Pork"]],
  ["Japchae", ["150 g sweet potato glass noodles", "100 g beef sirloin"], ["Noodles", "Beef"]],
  ["Crispy Roast Potatoes", ["1 kg potatoes", "2 tbsp potato starch"], ["Potatoes"]],
  ["Ravioli in Broth", ["250 g ravioli", "1 l chicken broth", "Bacon, optional"], ["Pasta"]],
  ["Shrimp Scampi Linguine", ["~300 g shrimp", "~200 g linguine"], ["Pasta", "Fish & seafood"]],
  ["Mushroom Risotto", ["300 g arborio rice", "250 g mushrooms", "1 l vegetable stock"], ["Rice", "Mushrooms"]],
  ["Mapo Tofu", ["400 g silken tofu", "150 g pork mince", "1 tbsp fermented black beans", "2 tbsp broad bean paste"], ["Pork", "Tofu"]],
  ["Lamb Kofta", ["500 g lamb mince", "1 tsp cumin"], ["Lamb"]],
  ["Crème Brûlée", ["4 egg yolks", "300 ml cream"], []],
  ["Ham and Cheese Toastie", ["2 slices ham", "Graham crackers"], ["Pork"]],
  ["Oven Cooked Pot Roast", ["3-4 lb chuck roast", "salt"], ["Beef"]],
  ["Egg Roll in a Bowl", ["1 lb ground turkey", "1 bag coleslaw mix"], ["Turkey & duck"]],
  ["Crispy Duck Fat Potatoes", ["1 kg potatoes", "3 tbsp duck fat"], ["Potatoes"]],
  ["Uova in Purgatorio", ["4 eggs", "400 g tomatoes"], ["Eggs"]],
  ["Pepperoni Pizza", ["100 g pepperoni", "pizza dough"], ["Pork"]],
  ["Roasted Onions with Butterbeans", ["1 jar butterbeans", "4 red onions"], ["Beans & lentils"]],
].forEach(([name, lines, want]) => expect("main ingredients of " + JSON.stringify(name), CAT.mainsOf(name, lines), want));
expect("every main ingredient has a name", CAT.MAIN_NAMES.length, 14);

// ----- time -----
[[null, ""], [10, "u30"], [30, "u30"], [31, "30-60"], [60, "30-60"], [61, "o60"], [240, "o60"]]
  .forEach(([m, want]) => expect("time " + m, CAT.timeBucket(m), want));

// ----- the library -----
const data = JSON.parse(readFileSync(jsonPath, "utf8"));
const rs = (Array.isArray(data) ? data : []).filter((r) => r && !r.deleted && typeof r.name === "string");
const count = (vals) => {
  const m = new Map();
  vals.forEach((v) => m.set(v, (m.get(v) || 0) + 1));
  return [...m.entries()].sort((x, y) => y[1] - x[1]).map(([k, n]) => k + " " + n).join(", ");
};
const lines = (r) => (Array.isArray(r.ingredients) ? r.ingredients.filter((x) => typeof x === "string") : []);
const mains = rs.map((r) => CAT.mainsOf(r.name, lines(r)));
console.log("Types:            " + count(rs.map((r) => CAT.tidyType(String(r.type || "")) || "(none)")));
console.log("Main ingredients: " + count(mains.flat()) + "; none " + mains.filter((m) => !m.length).length + " of " + rs.length);
if (listName) {
  rs.forEach((r, i) => { if (mains[i].includes(listName)) console.log("  - " + r.name + " | " + mains[i].join(", ")); });
}

console.log((failed ? "FAIL" : "OK  ") + "  categories: " + passed + " passed, " + failed + " failed");
process.exit(failed ? 1 : 0);
