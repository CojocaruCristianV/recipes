// Keeps a copy of the site on the device, so it still opens without a connection
// (in the kitchen, on a plane, in a shop with no signal).
//
// Network first: every request goes to the network as before, and a good answer
// replaces the saved copy. Only when the network fails, or gives no answer within
// TIMEOUT_MS while a saved copy exists, is the saved copy used. Those answers carry
// the header X-Offline-Copy: 1, which index.html shows as an "Offline" note.
//
// Only GET requests to this site are handled. GitHub API calls (saving, deleting,
// adding recipes) and recipe pictures on other sites go straight to the network.
// Changing CACHE drops the old saved copy.

const CACHE = "recipes-v1";
const TIMEOUT_MS = 4000;

self.addEventListener("install", () => self.skipWaiting());

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    for (const key of await caches.keys()) if (key !== CACHE) await caches.delete(key);
    await self.clients.claim();
  })());
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  // Recipe photos (about 45 MB in all) are left to the browser's own cache, so the saved copy of
  // the site stays small; offline, a recipe without its photo shows its colour cover.
  if (url.pathname.includes("/covers/")) return;
  event.respondWith(networkFirst(event, req, url));
});

// The query (?t=... cache busters) is left out of the key, so there is one copy per file.
const keyFor = (url) => url.origin + url.pathname;

async function networkFirst(event, req, url) {
  const cache = await caches.open(CACHE);
  const key = keyFor(url);
  const navigate = req.mode === "navigate";
  const saved = (await cache.match(key)) || (navigate ? await savedPage(cache) : undefined);

  const fromNetwork = fetch(req).then((res) => {
    // Only complete answers from this site are kept (not errors or partial content).
    if (res.ok && res.status === 200 && res.type === "basic") {
      event.waitUntil(cache.put(key, res.clone()).catch(() => {}));
    }
    return res;
  });

  if (!saved) return fromNetwork; // Nothing saved yet: behave exactly as without this file.

  let timer;
  const slow = new Promise((resolve) => { timer = setTimeout(resolve, TIMEOUT_MS, "slow"); });
  try {
    const res = await Promise.race([fromNetwork, slow]);
    if (res !== "slow") return res;
    // A late answer still refreshes the saved copy for next time.
    event.waitUntil(fromNetwork.catch(() => {}));
  } catch {
    // No connection: fall through to the saved copy.
  } finally {
    clearTimeout(timer);
  }
  return offlineCopy(saved);
}

// Opening the site address itself (…/recipes/) or a page with a different path falls back
// to the saved app page.
async function savedPage(cache) {
  const scope = new URL(self.registration.scope);
  return (await cache.match(keyFor(scope))) || cache.match(keyFor(new URL("index.html", scope)));
}

function offlineCopy(res) {
  const headers = new Headers(res.headers);
  headers.set("X-Offline-Copy", "1");
  return new Response(res.body, { status: res.status, statusText: res.statusText, headers });
}
