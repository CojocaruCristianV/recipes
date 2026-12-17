# Recipes: Instagram, TikTok and recipe websites to a searchable recipe site

Share an Instagram reel or post, a TikTok video or a recipe web page from your iPhone and the recipe shows up on
**https://cojocarucristianv.github.io/recipes/** about 1-2 minutes later.

```
iOS Share Sheet -> GitHub Issue (queue) -> Actions: Apify / yt-dlp -> Gemini
  -> recipes.json commit -> Pages deploy -> issue comment + label + close
```

Edits, "Read again", deletes, restores and deletes for good on the site use the same queue: the site opens
an `edit`, `reread`, `delete`, `restore` or `purge` issue, and the bot updates the recipe in place.

## Where a recipe comes from

Before anything is fetched, the link is **normalised**: tracking parameters (`utm_*`, `igsh`, `fbclid`, ...) are
removed, short links (bit.ly, tr.ee, vm.tiktok.com, ...) are followed, and the result is compared with the library.
A link that is already there (same post, same TikTok video, or same web page, also when that page was the source
of an Instagram recipe) is answered with **duplicate** and a link to the existing recipe, without any Apify or
Gemini call. A deleted recipe is the exception: sending its link again **reads it again from scratch** (see "Deleting a recipe").

**Recipe websites** (any https link that is not Instagram or TikTok) are read directly: schema.org recipe data
when the page has it (name, ingredients, steps, prep/cook time, servings, image; no Gemini call), as JSON-LD or
as the older microdata markup that some blogs still use (e.g. WordPress EasyRecipe cards), otherwise Gemini
reads the page text. Paid pages are refused.

**Other languages.** Every recipe is saved in English. A recipe that is still in another language after it was
read (recipe data is copied word for word, and Gemini sometimes keeps a caption's language) gets one small
text-only Gemini call that translates it and picks its cuisine and type; the method then ends in ", translated".
A quick word check decides this, with no API call, so English recipes cost nothing extra. The translation is
used only when it keeps every ingredient and step; otherwise the recipe is saved as read, and the issue comment
and the log say so.

For **Instagram and TikTok** the bot prefers a written recipe over the video. It tries these sources in order
and stops at the first one that gives a complete recipe:

1. **Links first.** When the caption itself doesn't look like a recipe, links in the caption and in comments
   are collected, short links are expanded, duplicates removed, and they are tried in this order: caption links,
   links in the creator's comments, links in other people's comments. A page is used only when it matches the dish
   (or, for a caption/creator link, when it is a recipe page at all). The video is **not** downloaded in this case.
2. **Caption and the creator's own comments.** Many creators put the recipe in a comment ("recipe in the comments"). The post's first comments come with the post for free. When the caption points to the comments, one more Apify run reads up to 30 of them (`comments_limit`) right away. Only comments written by the post's owner are used as recipe text.
3. **The creator's website.** Links are tried in this order:
   - links in the caption or the creator's comments;
   - the link(s) in the creator's **Instagram or TikTok bio**, including link pages such as Linktree or Beacons (also the short `tr.ee` form);
   - the creator's own site. That site is searched for the dish through the WordPress search API, then its sitemap.

   A page counts only when its name matches the dish. Pages with schema.org recipe data are read directly, with no Gemini call. Other pages are read by Gemini, quoting the page text.
4. **All comments.** If nothing above had the recipe, one more Apify run (about $0.003) reads up to 30 comments, also when the caption doesn't mention them: a recipe in a later or pinned comment is not among the few that come with the post. Steps 1 and 2 run again with them.
5. **The video or images**, read by Gemini, only when nothing above worked. Amounts that are only seen or heard are marked `~`.

The issue comment says how it was read, e.g. *Extraction: links found in the comments; all comments read; no video download needed.*

**Checking what Apify returns for a post:** Actions → **probe** → Run workflow with the link. The log lists every comment's role (creator / other), whether it has a pin field and whether it looks like a recipe. It ends with a free check without Apify or a login: Instagram's own comment list for the post (the one the app shows, pinned comments first), asked directly and through yt-dlp, to see whether Instagram answers GitHub's servers at all. Nothing is saved; it costs about $0.01.

**TikTok limits:** TikTok has no free comment API (yt-dlp cannot read comments), so for TikTok only the
description, the creator's bio link and the video are used.

**Possible duplicates.** A new recipe by the same creator (same Instagram / TikTok username, or the same website) whose
name and ingredients closely match an existing one is still added, but gets the `possible-duplicate` label and a comment naming the other recipe, so you can
delete one of them. Nothing is merged automatically.

**Paid content is never used.** Paywalled articles, members-only posts and recipes sold as products (ebooks, Shopify/Gumroad/Patreon/Substack paywalls) are detected and skipped. The bot then falls back to the next source.

Each recipe stores the **creator** (`author`, the Instagram or TikTok username) and, when it came from a web page, that page (`source`). The site shows them under the title as *by @username* and *Recipe from site.com*. When available, `servings`, `prep_time`, `cook_time` and `image` are stored too.

### Processing states and extraction history

Each request is a GitHub issue whose label is its state: `queued` (waiting), `processing`, `done`, `failed`,
`needs-review`, and `retry` (waiting for retry). The workflow runs one batch at a time and an
issue is claimed before it is processed, so a link sent twice is processed once.

Every attempt, successful or not, is appended to **`history.json`** in the same commit as `recipes.json`: time,
issue, platform, status, the method that worked (caption, website, structured data, video...), whether a link from
the caption or comments was used, whether the video was downloaded, duration and the error. Query strings of social
links are not stored, and nothing else about the post is kept. The newest 500 entries are kept
(`[history] max_entries`). On the site: **Settings → Extraction history**.

## Folder structure

```
.github/workflows/process.yml   main pipeline (issues / hourly sweep / manual); deploys the bot's changes
.github/workflows/deploy.yml    publishes the site when its files (index.html, recipes.json, sw.js...) change on main by hand (merged PR, web edit)
.github/workflows/check.yml     tests and site checks on pushes and pull requests that change the site, data, bot, config, tests or workflows
.github/workflows/probe.yml     manual: what the Apify actor returns for one post (debugging missed recipes)
.github/workflows/reclassify.yml  manual: checks again the cuisine of recipes saved with a broad one; saves with apply
.github/workflows/covers.yml    manual: photo covers centred on the food for Instagram recipes; preview, or saves with apply
.github/workflows/migrate.yml   bulk import of migration/manifest.json in batches (every 30 min until done, then it switches itself off)
.github/workflows/deploy-site.yml  the deploy job itself, shared by process, migrate and deploy
.github/workflows/labels.yml    creates the labels from .github/labels.json (runs when that file changes)
.github/dependabot.yml          pull requests for new versions of yt-dlp, the other packages and the actions
recipebot/                      Python package (python -m recipebot)
  cli.py        CLI (run by the workflows): --url, --issue (also edit / read-again issues), --all-queued, --dry-run, --force
  processor.py  per-item flow (new recipe, edit, read again, delete, restore), retries, issue outcomes, publishing
  edits.py      website edits: request parsing, conflict check, validation, change summary
  fetchers.py   Apify -> yt-dlp chain, block detection, creator comments, bio links, Apify usage
  web.py        creator website lookup: safe fetching, Apify web fallback, recipe data (JSON-LD and
                microdata), English check, paywall check
  probe.py      --probe: saves raw Apify output to .probe/ for debugging
  migrate.py    --migrate-init / --migrate N / --migrate-report: bulk import of a list of links
  reclassify.py --reclassify N [--apply]: cuisine check of recipes with a broad cuisine (report, or save)
  covers.py     --covers N [--apply] [--only CODES] [--recent DAYS]: cover photos, Gemini finds the food, 720x540 crops
  gemini.py     google-genai calls, JSON schema, inline vs File API, 429 handling
  models.py     pydantic: model output + strict recipes.json record
  clean.py      emoji/bullet/hashtag/numbering cleanup, cuisine/type normalization
  store.py      merge, in-place updates, atomic write, git commit/push with conflict retry
  urls.py       Instagram URL extraction + canonicalization (/reel/, /reels/, /p/ -> /p/<code>/)
  urlnorm.py    all platforms: tracking-param removal, short-link following, canonical keys, recipe ids
  history.py    history.json (extraction log): load, merge, cap
  gh.py         GitHub REST helpers
  prompts/      system.txt, caption.txt, media.txt, web.txt, text.txt, translate.txt, reclassify.txt,
                cover.txt
                (edit freely; $vars are substituted)
  config.py     loads config.toml over built-in defaults
config.toml     model, fetcher order, Apify actors, web lookup, limits
index.html      the website (static, no dependencies)
sw.js           keeps a copy of the site on the device, so it opens without a connection (network first)
manifest.webmanifest, icons/   name and icons for Add to Home Screen
recipes.json    the data (starts as [])
covers/         recipe photos saved by covers.py (covers/<post code>.jpg)
history.json    extraction log, written by the bot (created on the first run)
migration/      manifest.json: the bulk import's list of links and what happened to each
tests/          Python tests: python -m unittest discover -s tests -t . -v
scripts/check-site.mjs       checks the index.html script and recipes.json before publishing
scripts/check-shopping.mjs   examples for the combined shopping list and the recipe page's 2x / metric / US amounts (node scripts/check-shopping.mjs)
scripts/check-list.mjs       shopping list add / dedup / trip tests (node scripts/check-list.mjs)
scripts/check-categories.mjs examples for the site's tidier types, main ingredients and time ranges (node scripts/check-categories.mjs)
scripts/check-plan.mjs       week plan tests: days, planning on several days, moving, what goes to the list (node scripts/check-plan.mjs)
```

## Importing a list of recipes

The import of the 1,083 saved links is finished. The commands below were run in a Claude Code cloud session (never on your computer); the **migrate** workflow did the reading.

For a long list of saved links (one per line), the bot imports them in batches instead of one issue per link. The list becomes `migration/manifest.json`: one entry per line, with its status (`pending`, `imported`, `duplicate`, `likely-duplicate`, `not-recipe`, `failed`, `waiting-credits`), how it was read and why it failed.

1. Build the manifest once: `python -m recipebot --migrate-init links.txt`, then commit `migration/manifest.json`. Links already in the library, and links repeated in the list, are marked `duplicate` right away; nothing is fetched.
2. **Actions → migrate** runs every 30 minutes (at :23 and :53) and reads 100 pending links per run; a run that is still going when the next one is due finishes first; **Run workflow** starts one at once with any count. Tick **spread** for a test batch: the links are then taken evenly from the whole list (recent and old posts) instead of from the top. Each run reads that many pending links with the normal pipeline, commits `recipes.json` and the manifest after every 5 links, and publishes the site. The next run continues; it never reads an imported link twice. A run with nothing to do stops at once without a commit, and once every link is accounted for the workflow switches itself off (re-enable it under Actions → migrate after adding links). `--migrate-report` (also at the end of every run's log and summary) lists the counts and every link that failed or needs a decision.

**Costs.** The import keeps Apify within the free monthly credit:
- Posts are fetched 25 at a time in one Apify run (Apify bills per post, about $0.003).
- The extra Apify runs for the deeper comments and the creator's bio links are off for the import (`[migrate]` in `config.toml`). The 12 comments that come with each post are still read. Use **Read again** on a recipe later to read it with them.
- Before each batch the run checks this month's Apify usage. If the batch could bring it within `apify_reserve_usd` ($0.25 in `config.toml`, kept for everyday sharing) of the free limit, nothing more starts: the remaining links become `waiting-credits`, the run says so in its summary, and the next run after the credit resets continues. Unknown usage counts as no credit.
- Gemini is called exactly as for a shared link (text first, video only when nothing written has the recipe). If Gemini runs out of quota the run stops and the link stays pending without using up a try.
- Gemini spend is estimated from the tokens each answer reports, at the prices under `[gemini]` (`price_in_per_m`, `price_out_per_m`), and kept as a running total in the manifest (`usage`). No batch starts that could take the import past `gemini_budget_usd` ($4 by default, below the prepaid credit); the import then pauses (shown in the run summary) until you raise it. Google's billing page has the exact figures.

**Duplicates.** Same link: skipped. Same creator with a similar name and ingredients to a recipe already in the library: `likely-duplicate`, not imported; the extracted recipe is kept in the entry (`candidate`) so you can decide. Nothing is merged automatically. The same dish by a different creator is imported as a separate recipe. Each import run first checks the `likely-duplicate` entries again and imports the ones that are no longer duplicates under this rule, from the saved `candidate` (no Apify or Gemini use).

To add held duplicates you decide to keep: `python -m recipebot --migrate-accept 297,1068` (the numbers from the list). It adds them from the saved `candidate` to `recipes.json`, marks them `imported` in the manifest, and writes both files for you to commit. Nothing is fetched and Gemini is not called. To settle entries you do not want imported: `python -m recipebot --migrate-drop 31,66 --reason "..."`. A likely duplicate becomes `duplicate` (its saved recipe is discarded); a failed or not-a-recipe entry becomes `removed`. `recipes.json` is not touched.

**Failures** are tried once more on the next run (`max_attempts = 2`) and then stay `failed` with the reason; nothing is skipped silently. Imported recipes do not appear in Extraction history or the Home notice, so those stay about your own shares; the manifest is the record for the import.

## Checking broad cuisines again

Many recipes were saved with a broad cuisine (Asian, Asian Fusion, Fusion, Various) where a specific one
(Thai, Japanese, Korean...) sorts them better. The prompts now ask for the most specific cuisine, so new recipes
get one. For recipes already in the library: **Actions → reclassify → Run workflow** with a count (up to 500).
Each recipe gets one small text-only Gemini call (name, ingredients, steps), and the run summary lists the
proposed cuisine next to the current one, with the Gemini cost (well under 0.01 USD per recipe).

- Without **apply** it is a report only: nothing is committed.
- With **apply** the new cuisines are saved to `recipes.json`, 50 recipes per commit, and the site is published.
  Only the cuisine field changes. A change is saved only when it leads to a specific cuisine, never from one broad
  value to another (Asian Fusion → Fusion is listed but not saved). A recipe whose cuisine was edited on the site
  during the run is left alone. Use **Edit** on a recipe to change a cuisine you disagree with.

The recipes are taken in turn from each broad value, in the same order every run.

## Setup (one time, about 20 minutes)

1. **Repo.** A **public** repo `CojocaruCristianV/recipes` holding these files (already done).
2. **Pages.** Repo → Settings → Pages → Build and deployment → Source: **GitHub Actions**.
3. **Actions hardening.** Repo → Settings → Actions → General:
   - Workflow permissions: **Read repository contents** (each workflow grants its own permissions).
   - Fork pull request workflows: **Require approval for all outside collaborators**.
   - Actions permissions: **Allow actions created by GitHub** only. All actions used are `actions/*`, pinned to an exact commit (Dependabot updates them).
4. **Labels.** They are created by the **labels** workflow whenever `.github/labels.json` changes. To repair a deleted label: Actions → **labels** → Run workflow. Existing labels are only updated, never deleted.
5. **Gemini key.** Go to https://aistudio.google.com/apikey → Create API key. The free tier is enough. Confirm the model ID with Actions → process → Run workflow → **list_models** (see "Changing the Gemini model" below).
6. **Apify.** Sign up at https://apify.com. Then go to Console → Settings → API & Integrations and copy the **Personal API token**.
   - **Cost:** an Instagram run costs about $0.003, so the free $5/month covers roughly 1,500 runs. A recipe takes 1 run if the caption has it, and up to 3 if the bot also reads more comments and the creator's bio. A website fetch through `apify/cheerio-scraper` is about $0.001. Every run summary logs the month's usage (`apify_usd`).
   - **Actors:** `apify/instagram-scraper` needs no setup. `apify/cheerio-scraper` is only used when a website blocks plain requests. The first time it runs, the Apify Console may ask you to approve the actor's permissions: open the run in Console and approve them once.
7. **Secrets.** Repo → Settings → Secrets and variables → Actions → New repository secret:
   - `GEMINI_API_KEY`
   - `APIFY_TOKEN`
   - `IG_COOKIES_B64` *(optional, leave unset for now)*

   Then go to Actions → **process** → **Run workflow** once (leave `url` empty). This publishes the empty site for the first time.
8. **Phone PAT.** GitHub → Settings → Developer settings → Fine-grained tokens → Generate:
   - Repository access: **Only select repositories** → `recipes`
   - Permissions: **Issues: Read and write** (Metadata read-only is added automatically)
   - Expiration: the longest available. Set a calendar reminder to rotate it.

   The site uses the same token for edits and other requests. It asks for it the first time you send one (see "Editing a recipe").
9. **iOS Shortcut** (Shortcuts app → + → name it **Save Recipe**):
   1. Tap **ⓘ** → turn on **Show in Share Sheet**. Receive: **URLs** and **Text** only. If there's no input: **Stop and Respond**.
   2. **Text** action, containing the **Shortcut Input** variable.
   3. **Match Text**: pattern `https?://[^\s]+` in **Text** (any link: Instagram, TikTok or a recipe website; the bot normalises it). The older pattern `https?://(www\.)?instagram\.com/[^\s]+` still works for Instagram only.
   4. **Get Item from List**: **First Item** from **Matches**.
   5. **If** *Item from List* **does not have any value**:
      - **Show Notification** "No link found"
      - **Stop This Shortcut**
      - **End If**
   6. **Get Contents of URL**:
      - URL `https://api.github.com/repos/CojocaruCristianV/recipes/issues`
      - Method **POST**
      - Headers:
        - `Authorization` = `Bearer github_pat_...` (your PAT)
        - `Accept` = `application/vnd.github+json`
        - `X-GitHub-Api-Version` = `2022-11-28`
      - Request Body **JSON** with these fields:
        - `title` (Text) = *Item from List*
        - `body` (Text) = *Item from List*
        - `labels` (Array) with two Text items: `recipe`, `queued`
   7. *(no separate Dictionary action needed)*
   8. **Get Dictionary Value** `number` from *Contents of URL*.
   9. **If** *Dictionary Value* **has any value**:
      - **Show Notification** `Saved #` + *Dictionary Value*
      - **Otherwise**: **Get Dictionary Value** `message` from *Contents of URL* → **Show Notification** `Error: ` + *Dictionary Value*
      - **End If**

## Photo covers

Instagram recipes show the post's photo as their cover, cropped around the food. They are made by
`recipebot/covers.py`:

1. The photo comes from Instagram's public preview address for the post (`/p/<code>/media/?size=l`): free,
   no Apify, no login. Instagram's photo links expire after a few days, so the photo is saved in the repository.
2. One small Gemini image call (`[covers] model` in `config.toml`, `gemini-3.5-flash-lite`, about 0.0005 USD a
   recipe; the usual model and backups after it) says whether the food is visible and where.
3. A 720 × 540 crop around the food is saved as `covers/<code>.jpg` (about 40 KB) and the recipe's `image` field
   points to it. A photo is never enlarged.

When the food is not visible (a person talking, a title card), the photo is saved but the recipe keeps the colour
cover (`"cover": "colour"` in `recipes.json`), so you can still switch to the photo on the site.

- **New recipes:** at the end of each **process** run, recipes added in the last 3 days that have no photo get one
  (up to 10 a run). If nothing is new, no Gemini call is made.
- **Existing recipes:** **Actions → covers → Run workflow** with a count (up to 1200). Without **apply** the run
  summary lists what each recipe would get and nothing is saved. With **apply** the photos are committed every 25
  recipes and the site is published. A run stops after about 50 minutes (about 600 recipes); run it again for the
  rest, since recipes that have a photo are skipped. **only** takes post codes, to redo or test a few.
- **Failures are listed, not skipped silently:** the run summary names every recipe whose photo could not be
  downloaded or read, with the reason, and those keep the colour cover. If Instagram asks for a login three times
  in a row, the run stops (and saves what it has), since the rest would fail too.
- Recipe websites that provide a photo keep using it; TikTok recipes keep the colour cover.

## Changing the Gemini model

The default is `model` in `config.toml` (currently `gemini-3.8-flash`). Overrides, highest priority first:

| Where | Scope | Needs a commit? |
|---|---|---|
| Actions → process → Run workflow → `model` input | that one run | no |
| Repo → Settings → Secrets and variables → Actions → **Variables** → `GEMINI_MODEL` | every run from now on | **no** |
| `config.toml` → `[gemini] model` | the committed default | yes |

- **To find valid IDs**: Actions → process → Run workflow → tick **list_models** (free; nothing else runs). The run summary lists every model your key can call, marks the configured one and the fallbacks, and names any configured ID your key can't use (those are simply skipped).
- **Costs:** run summaries show what the Gemini calls cost at paid-tier prices, per model (`[gemini.prices]` in `config.toml`, from Google's pricing page; `[gemini.prices_after]` applies from 1 January 2027, when Google doubles the 3.8 / 3.6 Flash prices). On the free tier (no billing on the Google project) nothing is charged.
- **Backup models:** `fallback_models` in `config.toml` lists them, tried in order after the main model. Default: `gemini-4-hydrogen`, `gemini-3.6-flash`, `gemini-3.5-flash-lite`, `gemini-3.1-flash-lite`: each a different model, so on the free tier each adds its own daily quota. (`gemini-3.7-flash` and `gemini-3.5-flash` are left out: Google now routes them to `gemini-3.8-flash` and `gemini-3.6-flash`.) The bot moves to the next model when the current one:
  - **runs out of quota (429):** the bot reads which limit was hit.
    - **Per-minute limit:** the bot waits (`rpm_waits_s`, default 20 s then 40 s) and tries the same model again. Requests are also spaced at least `min_interval_s` apart (default 4.5 s), so this is rare.
    - **Daily limit:** that model is skipped for the rest of the run. When every model's daily quota is used up, the issue gets a comment saying so and stays `queued`.
  - **is not found / not supported:** that model is skipped for the rest of the run,
  - **is busy (503, 5xx, timeout):** the next model is tried right away. The 30 s / 60 s / 120 s waits only start once every model in the list was busy; after each wait the bot starts again from the top.

  The model that answers stays in use for the rest of the run. Each switch is logged as `gemini-fallback`, and the issue comment says which model read the recipe (`model: ...`).
- **If no model in the list is available:**
  - the run stops,
  - the issues stay `queued`,
  - the job fails with *"Gemini model unavailable"*, so GitHub emails you.

  Set `GEMINI_MODEL` to a valid ID, then use Run workflow, or wait for the next share or the hourly run.

## End-to-end test

1. **Run workflow with a link.** Actions → process → Run workflow → `url`. The run log has one JSON line per item: `source` is `caption` when the caption had the recipe (ingredients and steps word for word), `video` or `caption + video` when the video was read (amounts start with `~`).
2. **Real share.** In Instagram tap **Share → Save Recipe**. You should get a "Saved #N" notification.
3. **Check the queue.** Repo → Actions → **process** should be running. Within about 2 minutes the issue gets a summary comment, the `done` label, and is closed.
4. **Check the site.** Open `https://cojocarucristianv.github.io/recipes/`. The page loads `recipes.json` with `no-store` and a timestamp, and reloads it whenever you come back to the tab, so a normal refresh is enough. If a new `index.html` doesn't show up (Pages' CDN caches it for about 10 minutes), use `…/recipes/?v=2` or Settings → Safari → Advanced → Website Data → remove `github.io`. Optionally use Share → **Add to Home Screen** to get an app-style icon.

Re-run an item by adding the **`retry`** label to its issue (failed or needs-review). In the GitHub app: open the issue → **Labels** → tick `retry`; the bot starts within a minute. Every failure comment says which step failed (fetching the post, reading the caption, downloading or reading the video) and repeats these instructions. To process a link without the phone: Actions → process → Run workflow → `url`.

## Using the site

Open the site from a **Home Screen icon** (Safari → Share → **Add to Home Screen**), not from a Safari tab. It opens full screen, and on iOS it keeps its own saved data (see "Your saved data" below).

**Without a connection** the site still opens, with the recipes from your last visit (Home and Browse say *Offline*). Online it always loads the latest recipes first; the saved copy is only used when there is no connection or no answer within 4 seconds. Adding, editing and deleting need a connection, and recipe photos from other sites are not saved.

### Tabs

| Tab | What it shows |
|---|---|
| **Home** | A **search box** (opens Browse ready to type), **Needs attention** (only when something does: recipes that failed or are stuck, and a reminder when the GitHub token is about to expire), **Planned for today** (when the week plan has something today), **In the spotlight** (6 random recipes, the same all day; **Shuffle** picks others), Continue cooking (recipes you opened lately; appears after you open one), Recently added, **Browse by cuisine** (the 8 biggest; **All** shows the rest), **Main ingredient** chips and **Types** chips (plus *Up to 30 min*). Tapping a tile or chip opens Browse filtered to it. The **+** button adds a recipe from a link; the gear icon opens Settings. |
| **Browse** | Every recipe with search, filters and sort. The **+** button adds a recipe from a link. |
| **Saved** | Recipes you saved with the heart, most recently saved first, and your **collections** (chips above the recipes). The layout chip works here too. |
| **Plan** | The **week plan**: what to cook today and the next 6 days, plus *Any day*. One button adds it all to the shopping list. |
| **List** | Your shopping list. The badge shows how many items are still to buy. |

On a phone the tabs sit at the bottom; on a wide screen they move to a bar at the top.

### Search, filters and sort

- **Search** looks at the name, cuisine, type, ingredients and the creator's username. Accents are ignored (`creme` finds *Crème Brûlée*), and every word you type must match. Matches are highlighted, and if a word only matched an ingredient, that ingredient is shown under the card.
- **Suggestions** appear under the search box as you type: a cuisine, main ingredient, type, ingredient (*with chicken thighs*) or creator (*@name*) to add as a filter, and recipes whose name matches. `garlic lemon` also offers *with garlic + lemon*, which adds both as ingredient filters. The numbers are how many recipes you would get with the filters already on. With the box empty, it shows your **recent searches** (this device only; remove one with ×, or **Clear**).
- **Typos**: a word that is in no recipe is swapped for the closest one that is (`spageti` shows *spaghetti*, with a note saying so). A word in only one or two recipes gets a *Did you mean* link when a close word is far more common.
- **Filter chips** under the search box: **Cuisine**, **Main ingredient**, **Type** and **Time** (up to 30 min, 30 min to 1 h, over 1 h) each open a picker; the chip then shows what you picked (*Italian +1*). **Saved** switches on and off. Ingredient and creator filters from suggestions show as dark chips; tap one to remove it. **Clear** removes them all.
- **Main ingredient** is worked out on the site from the name and the ingredients (chicken, pasta, pork, noodles, fish & seafood, beef, rice, beans & lentils, potatoes, mushrooms, tofu, eggs, lamb, turkey & duck). Stock, sauces, serving suggestions and optional lines don't count, so *chicken stock* is not chicken. Eggs only count when the name says so.
- **Types** that mean the same thing are shown as one: *Main Course*, *Dinner* and *Beef* as **Main**, *Afternoon Kaffee* as **Dessert**. `recipes.json` keeps what the bot wrote, and **Edit** shows that.
- The **sliders** button opens every filter in one sheet, plus *Saved only* and *Show recipes that need review*. The number on each chip is how many recipes you would get.
- **Sort** (Newest, Oldest, A-Z, Fewest ingredients) and **layout** (List, Small, Medium or Large tiles) sit above the results. Medium shows about six recipes on a phone screen.
- Search, filters, sort and layout are remembered for your next visit.

### Recipe page

- A recipe with a photo opens with the photo, cropped around the food (see [Photo covers](#photo-covers)). A recipe without one opens with a short coloured band instead, so the ingredients start higher up.
- **Use colour cover** / **Use photo** in **More** (⋯) switches a recipe between its photo and the colour cover, for photos that don't show the dish well. It changes at once on this device and, once the bot has saved it (a `cover` issue, like an edit), on every device. While a photo can't be loaded, the colour cover is shown instead; the photo is tried again a few seconds later and whenever the app comes back to the front or the connection returns, so no reload is needed.
- Colour covers are coloured by **cuisine** (Italian red, French indigo, Greek blue, Mexican green, Indian saffron...) with a cuisine icon. A cuisine without its own colour gets a fixed colour worked out from its name, plus the recipe type's icon.
- Under the title: *by @creator* (opens their Instagram profile) and, when the recipe was taken from a website, *Recipe from site.com* (opens that page).
- The facts row shows the estimated time (`~1 h 15 min`), number of ingredients and number of steps. Times come from captions or are guessed from the video, so they are shown with `~`.
- On a phone, Ingredients and Steps are two tabs; on a wide screen they sit side by side.
- Tap ingredients to **select** them for the shopping list (see below). Tap a step to highlight where you are; that is kept until you clear it, even after closing the app.
- **½× 1× 2× 3×** above the ingredients multiply the amounts (and the servings, when known). The units menu shows them **as written**, in **metric** (cups and ounces to ml and g) or in **US** units (ml and g to cups, spoons, oz and lb); teaspoons and tablespoons are kept in both. Oven temperatures in the steps are converted too (180 °C = 350 °F). Only amounts are changed; the rest of each line stays as written, and amounts inside the steps are not multiplied. **Add to shopping list** adds the amounts as shown. The multiplier is kept per recipe while the app is open; the units choice is remembered.
- Amounts starting with `~` are estimates (usually read from a video) and are shown in grey. `TBD:` marks a missing detail and is highlighted; recipes with gaps also get a *Review* tag.
- Servings and prep / cook time are shown when the source had them; a photo is shown when a recipe website provided one.
- **Save**, **Plan** (pick the days to cook it; the button then shows the day), **Share** (the round share icon: the iOS share sheet; on a computer the link is copied) and the round **Instagram** / **TikTok** / **Website** icon (opens the original). When the recipe is in collections, *In Weeknight, Guests* under the buttons opens them.
- **Keep screen on**, **Collections**, **Edit**, **Use colour cover** / **Use photo**, **Read again** and **Delete recipe** (red) are behind the **More** (⋯) button in the top-right corner, next to Back, so they are not tapped by mistake. See below.
- Each recipe has its own link (`…/recipes/#/r/<code>`), so a shared link opens straight on that recipe.
- You come back to the same scroll position and tab when you return to a page.

### Keep screen on

The **Keep screen on** switch in the recipe page's **More** (⋯) menu stops the phone from dimming and locking while a recipe is open. While it is on, a small sun shows next to the More button; tapping it opens the same menu.

- It only works on a recipe page and lets go as soon as you leave it.
- The switch is remembered: once on, it is on for every recipe you open.
- iOS lets go of it when you switch apps or lock the phone; the site turns it back on when you return to the recipe.
- If the browser cannot keep the screen on (older iOS versions), the switch is not shown.

### Shopping list

- On a recipe page, tap the ingredients you need: each one gets a mark, and the button changes to **Add N items to shopping list**. One tap adds them; there is no second selection step. With nothing selected the button is **Add all to shopping list**. **Clear selection** unselects everything.
- A toast confirms *Added N items* (with **View list**), and the added rows show **On list**. Items already on the list are never added twice: adding one again only unticks it if you had ticked it off.
- The List tab has two views and remembers which one you used last:
  - **By recipe**: items grouped by recipe. Adding the same recipe again does not create duplicates; an item you had ticked off is unticked instead. The × next to a recipe removes its whole group.
  - **Combined**: one flat list, A-Z, showing how much to buy. The same ingredient from different recipes is one entry with the amounts added up (`Eggs — 5`). The recipes it comes from are shown under it. Water, salt and black pepper come last under **Usually at home**, and are not counted as items to buy.
- How Combined matches ingredients:
  - Case, accents, plurals, preparation words (chopped, minced, fresh, cut into...), brackets and anything after a comma are ignored, so `1 tablespoon of parsley`, `1 cup chopped parsley` and `a bunch of parsley` are all **Parsley**. Names that mean the same thing are merged too: spring onions, green onions and scallions; parmesan cheese and parmesan; pepper and black pepper; basil leaves and basil (bay leaves stay bay leaves); any kind of water (hot, pasta cooking water...).
  - Some things are listed the way they are bought: egg yolks and whites as **Eggs**, lemon and lime juice as lemons and limes (about 3 and 2 tbsp of juice each), garlic in cloves (a plain number, or 1 tsp minced, is a clove), chopped spring onion as spring onions (2 tbsp each), coconut milk in 400 ml cans, light soy sauce as soy sauce, cornflour as cornstarch, cooking / vegetable oil as neutral oil.
  - Volumes (tsp, tbsp, cup, ml, l) and weights (g, kg, oz, lb) are converted and added. For about 50 common ingredient names the weight per cup is known (flour, sugar, butter, oils, water, milk, rice, parmesan...), so cups and grams of the same thing become one amount: a weight for solids, a volume for liquids.
  - Totals are rounded to what you measure or buy: spoons up to the next 1/4 tsp or 1/2 tbsp, cups to the usual measuring cups, metric to 1, 5 or 10 g / ml, and counts up to whole items (half a lemon is 1 lemon). Just under a step counts, so 1 cup + 1 tbsp is `1 cup`; 1 tbsp + 1 1/2 tsp is `1 1/2 tbsp`.
  - Notes (to taste, for serving) and tiny amounts (a pinch, a dash) only show when there is no other amount. `(optional)` shows only when every recipe says so. `~` is not shown.
  - Unit words such as `T` (tbsp), `t` (tsp), `C` (cup), `pcs`, `no`, `btl`, block, portion, serving, tub, bag and bundle are understood.
  - Ranges count the larger number (`4-5 carrots` is 5). `chicken or vegetable stock` is chicken stock.
  - `salt and pepper` becomes two entries. Lines it cannot read, such as `TBD:` lines, are listed as they are.
  - **By recipe** always shows every line exactly as written.
- Tap an item to tick it off. In Combined, ticking an entry ticks every line behind it.
- **Shopping trips.** Ticks belong to a trip. While you shop, a banner shows *Shopping trip in progress · X of Y ticked*; ticks survive closing the app. A trip ends when you tap **Untick all** (keeps the items, unticks them), **Remove bought** (deletes ticked items) or **Start a new trip now**. If ticks are more than 6 hours old, the banner says they are from your last trip, and the first tick of the next trip unticks the old ones automatically. Each of these actions has an **Undo** in its toast.
- Recipes you delete are marked *Recipe deleted* on the list rather than removed silently; tap × to remove them.
- **Copy / Share** sends the items still to buy, in the view on screen, as plain text: the share sheet on a phone (Notes, Messages, Reminders), the clipboard on a computer.

### Week plan

- On a recipe page tap **Plan** and pick one or more days: today, the next 6 days, or **Any day**. Tap a day again to take it off.
- The **Plan** tab lists each day with its recipes. **Add** next to a day opens a picker: your saved and recently opened recipes, or search by name; tick as many as you like. On a recipe row, the calendar icon moves it to another day and × removes it (with **Undo**).
- **Add N recipes to the shopping list** adds the ingredients of every recipe from today on, at the amounts and units you last chose on its page. A recipe planned on two days is added at twice the amounts. Lines already on the list are not added twice.
- Days that have passed move to **Earlier**; **Clear** removes them (with **Undo**). Nothing is deleted on its own.
- The plan is kept on this device, like the shopping list, and is part of Export/Import.

### Collections

- Group recipes into collections such as *Weeknight* or *Guests*. After you save a recipe, the toast offers **Add to collection**; it is also under **More** (⋯) → **Collections** on a recipe page. Tick the collections it belongs to, or type a name to make a new one. A recipe added to a collection is saved too.
- On the **Saved** tab, the chips switch between **All saved** and each collection. In a collection, **Add recipes** opens the same picker as the week plan, and the ⋯ button renames or deletes it (deleting keeps the recipes in Saved, with **Undo**). **New collection** makes one and lets you pick its recipes straight away.
- Removing the heart does not take a recipe out of its collections.

### Adding a recipe from the site

Useful on a computer, or on a phone without the Shortcut.

1. Tap **+** on Home or Browse.
2. Paste a recipe link (or tap **Paste**): an Instagram post or reel, a TikTok video, or a recipe website. A whole shared message works too; the first link in it is used.
3. Tap **Send**. The first time, the site asks for the GitHub token (see "The GitHub token" below).

The site checks the link before sending: Instagram profile and story links are refused, tracking parameters are removed, and Instagram post, reel and tv links are sent in the canonical `https://www.instagram.com/p/<code>/` form. If the recipe is already in the library, nothing is sent and the sheet links to it; if it is in **Deleted recipes**, the sheet explains the choice: **Read again** (from scratch) or restore the old version. Share and short links are sent unchanged, since only the bot can follow them; its own duplicate check covers them.

Send creates a `recipe` + `queued` issue, the same as the Shortcut, so the bot starts within a minute. The toast shows the issue number. The **+** sheet lists links sent from this device that haven't arrived yet; while one is fresh, the site checks for new recipes every 20 seconds and shows **Added: name** when it lands. The list is kept on this device only (not in backups) and entries are dropped after a day.

### Editing a recipe

On a recipe page tap **More** (⋯), then **Edit recipe**.

- Every ingredient and step becomes a text box. Use the arrows to move a line up or down, the bin to delete it, and **Add ingredient** / **Add step** for a new line.
  - Return in a box splits the line at the cursor.
  - Pasting several lines at once makes one line each.
  - Empty boxes are dropped.
- **Name**, **cuisine**, **type** and **time** can be changed too. Cuisine and type suggest the values already in the library.
- **Mark as reviewed** appears when the recipe has the *Review* tag; turning it on removes the tag. This works even if some lines still contain `TBD:`, and the summary warns you about them.
- **Save** shows **Check your changes**: what was changed, added, removed or moved. Nothing is sent yet. **Keep editing** goes back, and **Send** creates an `edit` issue.
- **Cancel** leaves edit mode and asks first if you changed something. You can go to other pages while editing; the draft is still there when you come back. Reloading or closing the site discards it (the browser asks first).

After you send, the recipe shows **Edit sent (#N)** with a link to the issue. About a minute later the bot has checked the change, updated the recipe in place (same link, same date), committed it and rebuilt the site. The note then disappears by itself and a message says the edit **is live**. The issue is closed with a list of the changes.

- **If the recipe changed since you started editing** (another edit, or a Read again that finished meanwhile), the bot doesn't overwrite it. The issue is closed with *"Edit not applied"*: reload the recipe and make the edit again. The edit page also warns you if it notices the change before you send.
- **Undo:** every change is a commit. Open `recipes.json` on GitHub and tap **History**; the issue comment links to the commit. Copy the old lines back with another edit, or revert the commit on GitHub.

#### The GitHub token

The first time you send an edit or another request, a sheet asks for a GitHub token. Either:

- **Use your Shortcut's token:** open Shortcuts, then **Save Recipe**, then the **Get Contents of URL** action, then **Headers**. Copy the `Authorization` value without `Bearer ` (pasting it with `Bearer ` also works).
- **Or make a new one:** on GitHub go to Settings, then Developer settings, then **Fine-grained tokens**. Give it access to only `recipes` and set **Issues** to **Read and write**.

The site checks the token once with GitHub and saves it **on this device only**. The Home Screen app and Safari keep separate data, so each asks once.

- It is **never** part of an Export, and Import leaves it alone.
- **Settings → Editing → Forget token** removes it from the device. If GitHub later refuses it (expired or revoked), the site forgets it and asks again.
- **Expiry reminder:** enter the token's expiry date (GitHub shows it when you create the token) in the token sheet or in **Settings → Editing**. Home then warns you 14 days before, so you can replace it in the Shortcut and on the site in time. The site can't read the date by itself: GitHub doesn't let web pages see it.

**About the shared address:** every GitHub Pages site on your account lives at `cojocarucristianv.github.io`, so any other Pages site you publish there could read the token. The token can only create issues in `recipes`, so the worst case is spam issues. If you publish other Pages sites, consider a separate token just for the site.

### Deleting a recipe

**More** (⋯) → **Delete recipe** asks for confirmation, then hides the recipe straight away and sends a `delete` issue. The bot marks it with a `deleted` date in `recipes.json`. **Nothing is erased**: the recipe disappears from Home, Browse, search, Saved and the shopping list on every device, and is no longer counted for filters.

- The toast has **Undo**. Later: **Settings → Deleted recipes** lists them with **Restore**; opening a deleted recipe's link also offers **Restore**.
- **Redo a recipe that was read wrong:** delete it, then send its link again (Shortcut, **+**, or **Read again from scratch** on the deleted recipe's page). The bot reads it from scratch and the new version replaces the deleted one, with no duplicate. If reading fails, the old version stays in Deleted recipes. **Restore** brings back the old version without reading anything.
- **Delete for good:** **Settings → Deleted recipes** has **Delete for good** next to **Restore**. After a confirmation it sends a `purge` issue and the bot removes the recipe from `recipes.json` completely. **This cannot be undone from the site** (the recipe is still in the git history). Only a recipe that is already deleted can be removed this way: the bot refuses a `purge` for an active recipe, and also when the recipe was restored before the request was applied. Sharing its link again afterwards adds it as a new recipe.
- Only the repo owner can delete: the bot ignores delete issues from anyone else, the same rule as for new recipes and edits.

### Extraction history

**Settings → Extraction history** (or the button in the **+** sheet) shows the latest attempts from `history.json`: recipe or link, date, issue, platform, how it was read, and the status (*Added*, *Failed*, *Waiting to retry*, *Duplicate*...). Links you sent from this device that haven't been processed yet appear on top as *Waiting*. **Failed only** filters the list; **Retry** on a failed entry reopens its issue with the `retry` label (needs the GitHub token).

### Read again

**More** (⋯) → **Read again** on a recipe page asks where to read the recipe from:

- **From text you paste** (the default): copy the recipe from wherever it is, such as a comment the creator pinned, a caption or a message, and paste it. Only that text is read (one Gemini call); nothing is downloaded and Apify is not used. This is the way to fix a recipe whose recipe is in a pinned comment: the bot can't see pinned comments (Instagram only shows them to logged-in visitors). If the text has only the ingredients or only the method, the other part is kept as it was. The recipe page, servings, times and photo stay.
- **From a recipe page**: a link to a website with the recipe. Only that page is read, and it becomes the recipe's page. Instagram and TikTok links are refused here.
- **Let the bot decide**: reads the post again from scratch, in the same order as a new recipe: links in the caption and comments, the caption and the creator's comments, the creator's website, all comments, and the video only if none of those has it. A recipe from a website reads its page again.

What happens next:

- **The ingredients and steps are replaced** (from a page, also the recipe page it came from and servings / times / photo when the page has them). Name, cuisine, type, time, date and creator stay. **Changes you made to the ingredients or steps by hand are overwritten**; the sheet says so before anything is sent.
- The pasted text is sent in the GitHub issue (quoted, and in the request block), so it can be read on GitHub like the rest of the issue.
- The note **Read again requested (#N)** shows until the new version is live. The issue comment says how it was read (*from the text you pasted*, *from the page you gave*, or the source the bot found) and lists the new ingredients and steps; the old version is in the `recipes.json` history on GitHub.
- If nothing usable is found, the issue is closed with *"Nothing to read again"* and the recipe is not changed.
- If Gemini is needed and is busy or out of quota, the request stays `queued` and runs later, like a new recipe.

### Needs attention (Home)

When something went wrong, Home shows it at the top, so a failure is never only in an issue you don't open:

- recipes whose last attempt **failed** in the last 30 days, with the reason and **Retry**;
- requests **waiting to retry** (Gemini busy or out of quota; they run again by themselves);
- links sent from this device with **no answer after 30 minutes**;
- the **token expiry** reminder (see "The GitHub token").

A row goes away when the recipe is added after all, or when you tap **Dismiss**. With your GitHub token on the device, **Dismiss** adds the `dismissed` label to the issue and closes it, and every device (also Safari and the Home Screen app on the same iPhone, which keep separate storage) hides issues with that label. Without a token it hides the row on this device only. Everything stays in **Settings → Extraction history**.

### Your saved data

Saved recipes, collections, the week plan, ticks, the shopping list, recently opened recipes and your Browse settings are stored **only on the device and browser you use**, in `localStorage`. Nothing is sent to GitHub, and nothing syncs between devices.

Because the site has no server of its own, **the shopping list, its trip and the week plan are per device**: there is no cross-device sync. Use **Copy / Share** to send the list to another device, or Export/Import below.

The only exception is what you send yourself with **Edit**, **Read again**, **Delete** / **Restore** or **+**: those create issues in the repo. The GitHub token they use is stored under its own key (`recipes-token`), separate from the rest, and it is never exported.

- Data is stored under each recipe's Instagram code, so it survives new recipes being added and `recipes.json` being reordered. If a recipe is removed from `recipes.json`, its saved entry is simply skipped.
- The site asks the browser to keep this data permanently (`navigator.storage.persist()`). Whether that is granted is up to the browser; it never shows you a prompt, and Safari decides on its own.
- **Safari clean-up:** in a normal Safari tab, iOS deletes a site's data after **7 days without a visit**. A **Home Screen icon** is treated as an app and does not have that limit, which is why it is the recommended way to use the site. The Home Screen app and Safari keep **separate** data, so what you save in one does not appear in the other.
- Clearing Safari's website data (Settings → Safari → Clear History and Website Data) or deleting the Home Screen icon also deletes the saved data.

### Backup and moving to another device

Open **Settings** (gear icon on Home):

- **Export** creates `recipes-backup-YYYY-MM-DD.json`. On iPhone the share sheet opens; pick **Save to Files** (or AirDrop it to another device). On a computer the file is downloaded.
- **Import** reads a backup file and, after you confirm, **replaces** this device's saved data with it, then reloads the page.
- Neither touches the GitHub token: it is not in the backup, and Import keeps the one already on the device.

To move from Safari to the Home Screen app, or to a new phone: Export on the old one, then Import on the new one. It's worth exporting now and then, especially before clearing Safari data.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| **Apify actor failing / out of credit** | Comment shows `Apify: ...` and then yt-dlp runs. Check Apify Console → Billing/Usage (free $5 resets monthly). If the actor was renamed or broke, change `apify_actor` in `config.toml`. Errors about credit or token count as "unavailable", not "blocked". |
| **IG blocking yt-dlp** | yt-dlp is pinned in `requirements.txt` and Dependabot opens a pull request for every new release (usually the fix): merge it from the GitHub app once its check is green. Optional: the `IG_COOKIES_B64` secret (base64 of a Netscape cookies.txt from a **throwaway** IG account). |
| **Blocked / login-required post** | Every fetcher reports a block. The issue stays `queued` and the hourly run tries again; after `max_waits` (24) tries in a row it is marked `failed` with the reason. Private posts can't be read without cookies: close the issue. |
| **Gemini busy (503 "high demand", 5xx, timeout)** | The bot first tries the next model in `fallback_models` right away. Only when every model was busy does it wait 30 s, 60 s, then 120 s and try again from the top, all in the same run, reusing the downloaded video. Retries after a wait send the video at low resolution (about 4x fewer tokens). If the caption already had part of the recipe, that part is published with the rest marked `TBD` and the `needs-review` label. Otherwise the issue goes back to `queued` with a comment, the run stops, and the hourly run or the next share tries again; add `retry` to try sooner. Waits and settings are under `[gemini]` in `config.toml` (`busy_waits_s`, `light_retry`, `thinking_level`). |
| **Gemini 429 / quota** | The bot switches to the next model in `fallback_models` (on the free tier each model has its own quota) and skips the used-up one for the rest of the run. Only when every model is out of quota does the item stay `queued` and the run stop. It's then processed automatically by the hourly run, the next share, or Run workflow; after `max_waits` (24) tries in a row it is marked `failed`. |
| **Gemini model not found / retired** | The job fails with "Gemini model unavailable" and the issues stay `queued`. Run Actions → process → Run workflow with **list_models** ticked, set the repo variable `GEMINI_MODEL` to a listed ID (no commit needed), then Run workflow. You can also add a backup to `fallback_models`. |
| **Shortcut 401** | The PAT has expired, was revoked, or was pasted wrong. Header must be exactly `Bearer github_pat_…`. |
| **Shortcut 403 / 404** | The PAT isn't scoped to `recipes`, or Issues isn't set to Read and write. Check the repo name in the URL. A 404 also happens if Issues is disabled in repo Settings. |
| **Shortcut 422 with labels** | Labels don't exist yet. On GitHub: Actions → **labels** → Run workflow. |
| **Shortcut: "No Instagram link found" for TikTok or websites** | The Shortcut was made from the first version of these steps, which only matched Instagram links. Open it and change step 3's pattern to `https?://[^\s]+` (and the notification to "No link found"). The bot picks the link out of whatever is shared. |
| **Push rejected** | The code retries 5 times (reset, then pull --rebase, then re-merge). If it still fails: check that branch protection allows `github-actions[bot]` to push to `main`, and that Workflow permissions aren't overriding `contents: write`. Items go back to `queued`. |
| **Pages not updating** | The bot's changes are published by `process`, and changes you merge or edit on `main` by the `deploy` workflow (Actions → deploy → Run workflow publishes again by hand). Pages source must be **GitHub Actions**. Check the `deploy` job in Actions (the `github-pages` environment must allow `main`). The CDN can take up to 10 minutes for `index.html`. |
| **Workflow not triggering** | Issues opened by someone other than the repo owner are skipped by design. Actions must be enabled, and the workflow file must be on the default branch. GitHub turns off cron after 60 days without repo activity; shares still trigger runs, and you can re-enable it on the Actions tab. |
| **Stuck in `processing`** | A run crashed or timed out. The next run (the next share, a `retry` label, Run workflow or the hourly run) picks up `processing` issues automatically; add `retry` to start one now. |
| **Wrong cuisine / type** | Use **Edit** on the recipe page, or edit `recipes.json` directly (keep the format). Future runs reuse whatever values are there, except type names that mean the same as another (Main Course, Dinner and Lunch become Main; the list is `TYPE_ALIAS` in `recipebot/clean.py`, the same as on the website). Prompts are in `recipebot/prompts/`. |
| **Site: "GitHub did not accept the token"** (401) | The token expired, was revoked or was pasted wrong. The site forgets it and asks again; your edit is kept. Paste the current token (the same one as in your Shortcut, if you rotated it there). |
| **Site: "The token cannot create issues"** (403 / 404) | The token isn't scoped to `recipes`, or Issues isn't set to Read and write. A 404 also happens if Issues is disabled in repo Settings. |
| **Site: "GitHub refused the request"** (422) | Usually the `recipe` / `edit` / `reread` / `queued` labels don't exist yet. On GitHub: Actions → **labels** → Run workflow. |
| **Site: link refused in the + sheet** | The pasted text has no https link, or it is an Instagram profile or story link. Copy the link from the post's share menu. |
| **`duplicate` on a link you think is new** | The link (after removing tracking parameters and following short links) matches a recipe in the library, possibly one that came from another platform's link to the same web page. The comment links the existing recipe. Delete the existing recipe on the site first if you want to read it again, or use Read again anyway. |
| **`possible-duplicate` label** | The new recipe's name and ingredients closely match another one. Both are kept; delete the one you don't want. Thresholds: `[dedup]` in `config.toml`. |
| **"Delete" sent, but the recipe came back** | Open the issue from Settings → Extraction history. A delete that the bot could not apply (for example the recipe had already been removed from `recipes.json`) is reported there and the recipe reappears after 30 minutes. |
| **Added a link from the site, but it never shows up** | Open the issue from the **+** sheet to see what the bot said (failed, duplicate...). Entries leave the waiting list after a day. |
| **Site: "Not sent"** | The message says why (offline, GitHub error). Your changes are kept, so tap Send again. |
| **"Edit not applied: changed since you started editing"** | Someone (or a Read again) changed the recipe after you opened Edit. Nothing was overwritten. Reload the recipe and make the edit again. |
| **"Could not apply this edit"** | The edit was refused as invalid: an empty name, no ingredients or steps left, a line over 500 characters, or a recipe that was removed. Fix it and send again. |
| **"Nothing to read again"** | No caption, comment, link, page or video (or the text / page you gave) had a usable recipe. The recipe is unchanged; paste the recipe text with Read again → From text you paste, or use Edit. |
| **Read again stays `queued`** | Gemini was busy or out of quota. It runs with the next share or the hourly run; add `retry` to try sooner. |
| **Edit sent, but the note doesn't go away** | Open the issue (the link in the note) to see what happened. The note stops waiting after 30 minutes. |
| **`apify-format-warning` in the log** | The Instagram actor's output is missing fields the bot expects (for example `ownerUsername` or `latestComments`). The actor probably changed. Run `--probe` on the link to see the raw output, then adjust `fetchers.py` or switch `apify_actor`. |
| **Recipe is on the creator's site, but the bot didn't find it** | The log shows `web` steps. Common causes: the page is paid or members-only (skipped on purpose), the site is a shop or a link page with no recipe, or its title doesn't match the dish. Use **Edit**, or raise `max_fetches` / lower `min_name_score` under `[web]`. To turn the lookup off, set `enabled = false`. |
| **"Daily free quota is used up"** | Every Gemini model hit its daily free limit. Issues stay `queued` and run in the hourly run once the quota resets. |
| **Website lookup is slow or uses Apify credit** | Limits are under `[web]` in `config.toml`: `max_seconds`, `max_fetches`, `max_bio_links` and `max_apify_runs`. Set `apify_fallback = false` to never use Apify for websites, or `follow_bio_links = false` to skip the bio. |

## Future ideas

### Optimized cooking timeline

Plan the cooking as a schedule rather than a plain step list: which steps can run at the same time, and when to start each one so everything is ready together. Design notes:

- **Data:** an optional `plan` per recipe, with one entry per step:
  - `active_min` (hands-on time) and `passive_min` (oven, resting, marinating);
  - `after`: the steps it depends on;
  - `uses`: the equipment it needs (oven, burner);
  - `est`: true when the times are guesses.
- **Extraction:** a separate text-only Gemini call on the finished ingredients and steps. It is cheap and needs no video. Its output is validated: no cycles, every `after` points to a real step, times are within limits.
- **Scheduling** runs on the site, not in the model: a deterministic critical-path scheduler in JavaScript. Defaults are 1 cook, 1 oven and 4 burners. Passive steps don't occupy the cook.
- **UI:** a **Timeline** tab next to Ingredients and Steps, with a Gantt-style chart and a "Cook now" mode that counts down to the next step.

### More sources

YouTube Shorts links, using the same pipeline with yt-dlp (`FETCHERS` in `fetchers.py`, `urlnorm.platform`).
