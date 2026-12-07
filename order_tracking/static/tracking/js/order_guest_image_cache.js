/* Browser preview cache. Fresh server-rendered HTML is the allowlist.
 * Never serve cached HTML, never enable offline access, never cache opaque B2
 * responses. No share token or signed upstream URL is stored with image bytes.
 */
(function () {
    'use strict';
    const SELECTOR = 'img[data-order-preview-sha]';
    const managedSession = /^[a-f0-9]{64}$/.test(document.body.dataset.orderSessionRevision || '');
    const LEASE_MS = managedSession ? (2*60*60+2*60)*1000 : 90000;
    const RETAIN_MS = 30 * 86400000;
    const MAX_INFLIGHT = 4;
    // Keep one slot available for explicit navigation; passive warming never
    // occupies all four connections. Lower number means higher priority.
    const INTERACTIVE = 0, NEIGHBOUR = 1, COVER = 2, WARM = 3;
    let interactiveUntil = 0;
    const valid = value => /^[a-f0-9]{64}$/.test(value || '');
    const token = document.body.dataset.guestToken || '';
    const scope = document.body.dataset.orderCacheScope || '';
    if (!token || !/^[a-f0-9]{64}$/.test(scope) || !window.caches || !window.URL?.createObjectURL) return;
    const cacheName = 'order-guest-preview-v2-' + scope;
    const cacheKey = sha => new Request(location.origin + '/__order_browser_cache_v2/' + sha);
    const collect = root => new Set(Array.from(root.querySelectorAll(SELECTOR))
        .map(img => img.dataset.orderPreviewSha).filter(valid));
    let allowed = collect(document), deadline = Date.now() + LEASE_MS;
    let active = true, running = 0;
    const queue = [], pending = new Map(), blobs = new Map();
    const stillAllowed = sha => active && Date.now() < deadline && allowed.has(sha);
    const cache = caches.open(cacheName).catch(() => null);
    const priorityOf = p => Number.isInteger(p) ? Math.max(0,Math.min(3,p)) : COVER;
    function state(img, value) {
        if (img?.dataset) img.dataset.orderImageState = value;
    }

    function release(sha) {
        const url = blobs.get(sha);
        if (url) URL.revokeObjectURL(url);
        blobs.delete(sha);
    }

    function mask() {
        active = false;
        allowed.clear();
        for (const img of document.querySelectorAll(SELECTOR)) {
            img.removeAttribute('src');
            img.removeAttribute('data-src');
        }
        for (const sha of blobs.keys()) release(sha);
        // Also hide non-cached previews/details after the permission lease ends.
        document.getElementById('guestOrderArea')?.setAttribute('hidden', '');
        document.getElementById('guestGrid')?.setAttribute('hidden', '');
        const overlay = document.getElementById('guestDesktopDetailOverlay');
        if (overlay) { overlay.hidden = true; overlay.querySelector('#guestDesktopDetailMedia')?.replaceChildren(); }
    }

    async function prune() {
        const store = await cache;
        if (!store) return;
        for (const key of await store.keys()) {
            const sha = new URL(key.url).pathname.split('/').pop();
            const entry = await store.match(key);
            const stamp = Number(entry?.headers.get('X-Order-Cached-At') || 0);
            if (!allowed.has(sha) || !stamp || Date.now() - stamp > RETAIN_MS) {
                await store.delete(key);
            }
        }
    }

    function reconcile(root) {
        if (!active) return false;
        const next = collect(root);
        allowed = next;
        deadline = Date.now() + LEASE_MS;
        for (const img of document.querySelectorAll(SELECTOR)) {
            if (!next.has(img.dataset.orderPreviewSha)) {
                img.removeAttribute('src');
                img.removeAttribute('data-src');
            }
        }
        for (const sha of blobs.keys()) if (!next.has(sha)) release(sha);
        prune().catch(()=>{});
        return true;
    }

    function invalidate() {
        mask();
        // Delete after in-flight writes as well; revoked grants cannot reinsert data.
        caches.delete(cacheName).catch(()=>{});
    }

    // Cache Storage is shared across tabs. A verified disk hit must not wait
    // behind the network queue, even when all passive slots are busy.
    async function obtainCached(sha) {
        if (!stillAllowed(sha)) return null;
        if (blobs.has(sha)) return blobs.get(sha);
        try {
            const store = await cache;
            const saved = await store?.match(cacheKey(sha));
            const stamp = Number(saved?.headers.get('X-Order-Cached-At') || 0);
            if (!saved || !stamp || Date.now() - stamp > RETAIN_MS) return null;
            const blob = await saved.blob();
            if (!stillAllowed(sha)) return null;
            if (blobs.has(sha)) return blobs.get(sha);
            const url = URL.createObjectURL(blob);
            blobs.set(sha,url);
            return url;
        } catch (_) { return null; }
    }

    async function obtain(sha, source, route) {
        if (!stillAllowed(sha)) return null;
        const cached = await obtainCached(sha);
        if (cached) return cached;
        if (!stillAllowed(sha)) return null;
        const store = await cache;
        let blob = null;
        if (!blob) {
            // A direct cover grant may have expired while scrolling. Reauthorize
            // through the stable share route once rather than reuse an old grant.
            for (const candidate of new Set([source, route])) {
                if (!stillAllowed(sha)) break;
                if (!candidate) continue;
                try {
                    const response = await fetch(candidate, {credentials:'omit', mode:'cors', cache:'no-store',
                        referrerPolicy:'no-referrer'});
                    if (!response.ok || response.headers.get('X-Order-CDN-Version') !== 'order-images-v2'
                        || response.headers.get('ETag') !== '"sha256-' + sha + '"'
                        || !/^image\//i.test(response.headers.get('Content-Type') || '')) continue;
                    blob = await response.blob();
                    break;
                } catch (_) {}
            }
            if (blob && store && stillAllowed(sha)) {
                // Painting a verified image must not wait for disk-cache I/O.
                store.put(cacheKey(sha), new Response(blob, {headers:{
                    'Content-Type':blob.type, 'X-Order-Cached-At':String(Date.now())
                }})).then(()=>{
                    if (!active || !allowed.has(sha)) return store.delete(cacheKey(sha));
                }).catch(()=>{}); // Browser storage/quota is best effort.
            }
        }
        if (!blob || !stillAllowed(sha)) return null;
        const url = URL.createObjectURL(blob);
        blobs.set(sha,url);
        return url;
    }

    function pump() {
        while (running < MAX_INFLIGHT && queue.length) {
            queue.sort((a,b)=>a.priority-b.priority);
            const task = queue[0];
            if (task.priority !== INTERACTIVE && running >= MAX_INFLIGHT-1) break;
            queue.shift();
            if (!stillAllowed(task.sha) || ![...task.images].some(img=>img.isConnected)) {
                pending.delete(task.sha); task.resolve(null); continue;
            }
            task.started = true;
            running++;
            obtain(task.sha, task.source, task.route).then(task.resolve,()=>task.resolve(null))
                .finally(()=>{running--; pending.delete(task.sha); pump();});
        }
    }

    function load(img, priority=COVER) {
        const sha = img?.dataset.orderPreviewSha;
        if (!valid(sha)) return false;
        if (!stillAllowed(sha)) return true;
        priority = priorityOf(priority);
        if (priority === INTERACTIVE) interactiveUntil = Date.now()+1500;
        const existing = pending.get(sha);
        if (existing) {
            existing.priority = Math.min(existing.priority,priority);
            existing.images.add(img);
            pump();
        }
        if (img.dataset.orderCacheLoading === '1' || img.getAttribute('src')) return true;
        const source = img.dataset.src || '';
        const route = img.dataset.orderPreviewRoute || '';
        img.dataset.orderCacheLoading = '1';
        state(img,'loading');
        // Already verified in-memory bytes are not blocked by network work.
        if (blobs.has(sha)) {
            img.loading = 'eager';
            img.src = blobs.get(sha);
            delete img.dataset.orderCacheLoading;
            img.removeAttribute('data-src');
            return true;
        }
        if (!pending.has(sha)) {
            let resolve;
            const promise = new Promise(done=>{resolve=done;});
            const task = {sha,source,route,resolve,promise,priority,images:new Set([img]),started:false};
            pending.set(sha,task);
            obtainCached(sha).then(url=>{
                if (url || !stillAllowed(sha)) {
                    pending.delete(sha);
                    task.resolve(url);
                } else {
                    queue.push(task);
                    pump();
                }
            });
        }
        pending.get(sha)?.promise.then(url=>{
            delete img.dataset.orderCacheLoading;
            if (!stillAllowed(sha) || !img.isConnected || img.dataset.orderPreviewSha !== sha) return;
            // Non-v2/unsupported images retain the original authorized path.
            const fallback = route ? route + (route.includes('?') ? '&' : '?') + 'cdn_bypass=1' : source;
            img.loading = 'eager';
            img.src = url || fallback;
            img.removeAttribute('data-src');
        });
        return true;
    }

    function renew() {
        if (!active) return false;
        deadline = Date.now()+LEASE_MS;
        pump();
        // A temporarily expired lease preserves every DOM node and disk entry.
        // Retry only visible previews that never finished, not the entire wall.
        if (managedSession) {
            for (const card of document.querySelectorAll('[data-guest-card]')) {
                if (card.hidden) continue;
                const rect=card.getBoundingClientRect();
                if(rect.bottom<=0 || rect.top>=window.innerHeight) continue;
                const track=card.querySelector('[data-guest-carousel]');
                if(!track) continue;
                const index=Math.max(0,Math.round(track.scrollLeft/(track.clientWidth||1)));
                const img=track.querySelectorAll('img')[index];
                if(img&&!img.getAttribute('src')&&img.dataset.src)load(img,INTERACTIVE);
            }
        }
        return true;
    }
    window.OrderGuestImages = {load,reconcile,invalidate,renew,INTERACTIVE,NEIGHBOUR,COVER,WARM,
        isInteracting:()=>Date.now()<interactiveUntil};
    prune().catch(()=>{});
    // Hosted pages have a separate revision/permission controller. Expiration
    // pauses access without destroying already-authorized image bytes or DOM.
    if (managedSession) return;
    function checkLease() {
        if (active && Date.now() >= deadline) {
            mask();
            if (!document.hidden) location.reload();
        }
    }
    setInterval(checkLease,5000);
    document.addEventListener('visibilitychange',()=>{
        if (!document.hidden) {
            if (!active) location.reload();
            else checkLease();
        }
    });
    window.addEventListener('pageshow',event=>{
        if (event.persisted) { mask(); location.reload(); }
    });
})();
