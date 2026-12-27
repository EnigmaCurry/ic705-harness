// Lets the installed app open when the server cannot be reached: the page then
// says NO SERVER, and goes live by itself once it can. Only the page is kept;
// what the radio says (/api) always comes from the server.
const CACHE = "rig-page";
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", e => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", e => {
  if (e.request.mode !== "navigate" || new URL(e.request.url).pathname !== "/") return;      // (not the archive's page)
  e.respondWith((async () => {
    const cache = await caches.open(CACHE);
    try {
      const page = await fetch(e.request);
      if (page.ok) await cache.put("/", page.clone());
      return page;
    } catch (err) {
      return (await cache.match("/")) || Response.error();
    }
  })());
});
