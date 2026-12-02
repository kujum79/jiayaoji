/* 家肴记 PWA Service Worker v3
 * 策略：
 *   - HTML (text/html): Network First（每次必拉最新，失败才用缓存）
 *   - API: Network First（数据新鲜）
 *   - 图片/JS/CSS/字体: Cache First（静态资源，不变）
 */
const CACHE_NAME = 'jiayaoji-v13';
const ASSETS = [
    '/',
    '/app',
    '/manifest.json',
    '/images/logo_icon_t2.png',
    '/images/logo_text_jz.png',
    '/images/logo_home.jpg',
    '/images/pwa-192.png',
    '/images/pwa-512.png',
    '/images/apple-touch-icon.png',
    '/marked.min.js'
];

self.addEventListener('install', (e) => {
    e.waitUntil(
        caches.open(CACHE_NAME).then((cache) => cache.addAll(ASSETS).catch(() => {}))
    );
    self.skipWaiting();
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
                // 离线兜底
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
