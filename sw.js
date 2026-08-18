/* 学习目标管理台 - Service Worker
 *
 * 缓存策略:
 *   - 页面(index.html / 导航请求): network-first, 只有真离线才回退缓存,
 *     保证前端更新后用户能及时拿到新版本, 不会被旧缓存卡住
 *   - /api/* 数据接口: 一律放行不拦截 (接口自带 no-store)
 *   - 其余静态资源(manifest/icon): 缓存优先 + 后台更新
 *
 * 发布新版本时把 CACHE_VERSION 递增, activate 会自动清理旧版本缓存;
 * skipWaiting + clients.claim 让新 SW 尽快接管页面.
 */
const CACHE_VERSION = 'v1';
const CACHE_NAME = 'learn-desk-' + CACHE_VERSION;
const SHELL = ['./', './index.html', './manifest.json', './icon-192.png', './icon-512.png'];

self.addEventListener('install', function(e){
  e.waitUntil(
    caches.open(CACHE_NAME)
      .then(function(c){ return c.addAll(SHELL); })
      .then(function(){ return self.skipWaiting(); })
  );
});

self.addEventListener('activate', function(e){
  e.waitUntil(
    caches.keys()
      .then(function(keys){
        return Promise.all(
          keys.filter(function(k){ return k !== CACHE_NAME; })
              .map(function(k){ return caches.delete(k); })
        );
      })
      .then(function(){ return self.clients.claim(); })
  );
});

self.addEventListener('fetch', function(e){
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.indexOf('/api/') === 0) return;   // 数据接口放行

  if (req.mode === 'navigate' || url.pathname === '/' || url.pathname.slice(-5) === '.html'){
    // network-first
    e.respondWith(
      fetch(req)
        .then(function(res){
          const copy = res.clone();
          caches.open(CACHE_NAME).then(function(c){ c.put(req, copy); }).catch(function(){});
          return res;
        })
        .catch(function(){
          return caches.match(req).then(function(hit){ return hit || caches.match('./index.html'); });
        })
    );
    return;
  }

  // 静态资源: cache-first + 后台刷新
  e.respondWith(
    caches.match(req).then(function(hit){
      const fetchP = fetch(req)
        .then(function(res){
          if (res && res.ok){
            const copy = res.clone();
            caches.open(CACHE_NAME).then(function(c){ c.put(req, copy); }).catch(function(){});
          }
          return res;
        })
        .catch(function(){ return hit; });
      return hit || fetchP;
    })
  );
});
