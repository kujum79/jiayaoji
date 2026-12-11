/* 家肴记 PWA Service Worker v4
 * 策略：
 *   - HTML (text/html): Network First（每次必拉最新，失败才用缓存）
 *   - API: Network First（数据新鲜）
 *   - manifest.json: Network First（图标/配置更新必须生效）
 *   - 图片/JS/CSS/字体: Cache First（静态资源，加 ?v=3 版本号绕过缓存）
 */
const CACHE_NAME = 'jiayaoji-v126';
const ASSETS = [
    '/',
    '/app',
    '/manifest.json',
    '/images/pwa-192.png?v=orange20261202',
    '/images/pwa-512.png?v=orange20261202',
    '/images/apple-touch-icon.png?v=orange20261202',
    '/images/icon-48.png?v=orange20261202',
    '/images/icon-72.png?v=orange20261202',
    '/images/icon-96.png?v=orange20261202',
    '/images/icon-144.png?v=orange20261202',
    '/marked.min.js'
];

self.addEventListener('install', (e) => {
    e.waitUntil(
        caches.open(CACHE_NAME).then((cache) => cache.addAll(ASSETS).catch(() => {}))
    );
    self.skipWaiting();
});

self.addEventListener('message', (e) => {
    if (e.data && e.data.action === 'SKIP_WAITING') {
        self.skipWaiting();
    }
});

self.addEventListener('activate', (e) => {
    e.waitUntil(
        caches.keys().then((keys) =>
            Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
        )
    );
    self.clients.claim();
});

self.addEventListener('fetch', (e) => {
    const req = e.request;
    if (req.method !== 'GET') return;

    const url = new URL(req.url);

    // API: Network First
    if (url.pathname.startsWith('/api/')) {
        e.respondWith(
            fetch(req).then((res) => {
                const clone = res.clone();
                caches.open(CACHE_NAME).then((c) => c.put(req, clone)).catch(() => {});
                return res;
            }).catch(() => caches.match(req))
        );
        return;
    }

    // HTML: Network First（保证用户每次拿到最新 HTML）
    if (req.headers.get('accept')?.includes('text/html')) {
        e.respondWith(
            fetch(req, { cache: 'no-cache' }).then((res) => {
                if (res.ok) {
                    const clone = res.clone();
                    caches.open(CACHE_NAME).then((c) => c.put(req, clone)).catch(() => {});
                }
                return res;
            }).catch(() => {
                return caches.match(req).then((r) => r || caches.match('/app'));
            })
        );
        return;
    }

    // manifest.json: Network First（图标/配置更新必须生效）
    if (url.pathname === '/manifest.json') {
        e.respondWith(
            fetch(req, { cache: 'no-cache' }).then((res) => {
                if (res.ok) {
                    const clone = res.clone();
                    caches.open(CACHE_NAME).then((c) => c.put(req, clone)).catch(() => {});
                }
                return res;
            }).catch(() => caches.match(req))
        );
        return;
    }

    // 其他静态资源: Cache First
    e.respondWith(
        caches.match(req).then((cached) => {
            if (cached) return cached;
            return fetch(req).then((res) => {
                if (res.ok && res.type === 'basic') {
                    const clone = res.clone();
                    caches.open(CACHE_NAME).then((c) => c.put(req, clone)).catch(() => {});
                }
                return res;
            });
        })
    );
});
