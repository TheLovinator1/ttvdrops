{% load static %}const RELEASE = "{{ release|escapejs }}";
const CACHE_NAME = `ttvdrops-${RELEASE}`;
const OFFLINE_URL = "{% url 'core:offline' %}";
const PRECACHE_URLS = [
    OFFLINE_URL,
    "{% url 'core:web_app_manifest' %}",
    "{% static 'favicon.svg' %}",
    "{% static 'favicon-96x96.png' %}",
    "{% static 'apple-touch-icon.png' %}",
    "{% static 'web-app-manifest-192x192.png' %}",
    "{% static 'web-app-manifest-512x512.png' %}",
];

// Requests that must always go straight to the network. They return data that
// changes constantly or that should never be replayed from a cache.
const NETWORK_ONLY_PREFIXES = [
    "/api/",
    "/mcp",
    "/rss/",
    "/atom/",
    "/discord/",
    "/datasets/download/",
    "/admin/",
    "/__debug__/",
];

self.addEventListener("install", event => {
    event.waitUntil((async () => {
        const cache = await caches.open(CACHE_NAME);
        await Promise.all(PRECACHE_URLS.map(async url => {
            try {
                await cache.add(new Request(url, { cache: "reload" }));
            } catch (error) {
                console.warn("Could not precache", url, error);
            }
        }));
        await self.skipWaiting();
    })());
});

self.addEventListener("activate", event => {
    event.waitUntil((async () => {
        const keys = await caches.keys();
        await Promise.all(keys
            .filter(key => key.startsWith("ttvdrops-") && key !== CACHE_NAME)
            .map(key => caches.delete(key)));
        await self.clients.claim();
    })());
});

self.addEventListener("fetch", event => {
    const { request } = event;
    if (request.method !== "GET") {
        return;
    }

    const url = new URL(request.url);
    if (url.origin !== self.location.origin) {
        return;
    }

    if (NETWORK_ONLY_PREFIXES.some(prefix => url.pathname.startsWith(prefix))) {
        return;
    }

    if (request.mode === "navigate") {
        event.respondWith(networkFirst(request));
        return;
    }

    if (url.pathname.startsWith("/static/")) {
        event.respondWith(staleWhileRevalidate(request));
    }
});

async function networkFirst(request) {
    const cache = await caches.open(CACHE_NAME);
    try {
        const response = await fetch(request);
        if (response.ok) {
            await cache.put(request, response.clone());
        }
        return response;
    } catch {
        let cached = await cache.match(request);
        if (!cached) {
            cached = await cache.match(OFFLINE_URL);
        }
        return cached || new Response("You are offline and this page has not been cached yet.", {
            status: 503,
            headers: { "Content-Type": "text/plain; charset=utf-8" },
        });
    }
}

async function staleWhileRevalidate(request) {
    const cache = await caches.open(CACHE_NAME);
    const cached = await cache.match(request);

    const refresh = fetch(request).then(async response => {
        if (response.ok) {
            await cache.put(request, response.clone());
        }
        return response;
    });

    if (cached) {
        // Refresh in the background so the next request gets the new copy.
        refresh.catch(() => undefined);
        return cached;
    }

    try {
        return await refresh;
    } catch {
        return Response.error();
    }
}
