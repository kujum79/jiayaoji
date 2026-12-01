/* 家肴记 PWA Service Worker
 * 策略：Cache First（离线可用，网络新鲜时自动更新）
 */
const CACHE_NAME = 'jiayaoji-v1';
const ASSETS = [
    '/',
    '/app',
    '/manifest.json',
    '/index.html',
    '/images/logo_icon_t2.png',
    '/images/logo_text_jz.png',
    '/images/logo_home.jpg',
    '/images/pwa-192.png',
    '/images/pwa-512.png',
    '/images/apple-touch-icon.png',
    '/marked.min.js',
    '/fonts/'
];

// Install: 预缓存核心资源
self.addEventListener('install', (e) => {
    e.waitUntil(
        caches.open(CACHE_NAME).then((cache) => {
            return cache.addAll(ASSETS).catch(() => {});
        })
    );
    self.skipWaiting();
});

// Activate: 清理旧缓存
self.addEventListener('activate', (e) => {
    e.waitUntil(
        caches.keys().then((keys) =>
            Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
        )
    );
    self.clients.claim();
});

// Fetch: Cache First → Network Fallback
self.addEventListener('fetch', (e) => {
    const req = e.request;
    if (req.method !== 'GET') return;

    const url = new URL(req.url);

    // API 请求：Network First（保证数据新鲜）
    if (url.pathname.startsWith('/api/')) {
        e.respondWith(
            fetch(req)
                .then((res) => {
                    const clone = res.clone();
                    caches.open(CACHE_NAME).then((cache) => cache.put(req, clone)).catch(() => {});
                    return res;
                })
                .catch(() => caches.match(req))
        );
        return;
    }

    // 其他静态资源：Cache First
    e.respondWith(
        caches.match(req).then((cached) => {
            if (cached) return cached;
            return fetch(req)
                .then((res) => {
                    if (res.ok && res.type === 'basic') {
                        const clone = res.clone();
                        caches.open(CACHE_NAME).then((cache) => cache.put(req, clone)).catch(() => {});
                    }
                    return res;
                })
                .catch(() => {
                    // 离线兜底：HTML 请求返回首页缓存
                    if (req.headers.get('accept')?.includes('text/html')) {
                        return caches.match('/app').catch(() => cached);
                    }
                });
        })
    );
});
