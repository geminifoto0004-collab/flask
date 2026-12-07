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

    const counters = {memoryHits:0,diskHits:0,diskMisses:0,networkRequests:0,
        networkFallbacks:0,storageErrors:0,stored:0};
    function remember(sha,blob) {
        if (!stillAllowed(sha)) return null;
        if (blobs.has(sha)) return blobs.get(sha);
        const url=URL.createObjectURL(blob);
        blobs.set(sha,url);
        return url;
    }
    // Disk reads are not network requests. Even while the four network slots
    // are busy, a cached thumbnail on the current screen can be painted.
    async function readLocal(sha) {
        if (!stillAllowed(sha)) return null;
        if (blobs.has(sha)) {counters.memoryHits++;return blobs.get(sha);}
        try {
            const store=await cache;
            if (store) {
                const saved=await store.match(cacheKey(sha));
                const stamp=Number(saved?.headers.get('X-Order-Cached-At')||0);
                if (saved && stamp>0 && Date.now()-stamp<=RETAIN_MS) {
                    const blob=await saved.blob();
                    const url=remember(sha,blob);
                    if(url){counters.diskHits++;return url;}
                }
            }
        } catch (_) {counters.storageErrors++;}
        counters.diskMisses++;
        return null;
    }

    async function obtainNetwork(sha, source, route) {
        if (!stillAllowed(sha)) return null;
        if (blobs.has(sha)) return blobs.get(sha);
        // Recheck in case a different tab completed the same download while
        // this task was waiting for network capacity.
        const local=await readLocal(sha);
        if(local)return local;
        let blob=null;
        for (const candidate of new Set([source,route])) {
            if(!stillAllowed(sha))break;
            if(!candidate)continue;
            try {
                counters.networkRequests++;
                const response=await fetch(candidate,{credentials:'omit',mode:'cors',cache:'no-store',
                    referrerPolicy:'no-referrer'});
                if(!response.ok || response.headers.get('X-Order-CDN-Version')!=='order-images-v2'
                    || response.headers.get('ETag')!=='"sha256-'+sha+'"'
                    || !String(response.headers.get('Content-Type')||'').toLowerCase().startsWith('image/'))continue;
                blob=await response.blob();
                break;
            } catch (_) {}
        }
        if(!blob||!stillAllowed(sha))return null;
        const url=remember(sha,blob);
        // Keep persistence independent of painting; handle storage failures
        // explicitly rather than silently sending the image down the B2 path.
        cache.then(store=>{
            if(!store){counters.storageErrors++;return;}
            if(!active||!allowed.has(sha))return;
            return store.put(cacheKey(sha),new Response(blob,{headers:{
                'Content-Type':blob.type,'X-Order-Cached-At':String(Date.now())
            }})).then(()=>{
                if(!active||!allowed.has(sha))return store.delete(cacheKey(sha));
                counters.stored++;
            });
        }).catch(()=>{counters.storageErrors++;});
        return url;
    }

    function finish(task,url) {
        if(pending.get(task.sha)===task)pending.delete(task.sha);
        task.resolve(url);
    }
    function pump() {
        while(running<MAX_INFLIGHT&&queue.length){
            queue.sort((a,b)=>effectivePriority(a)-effectivePriority(b));
            const task=queue[0];
            if(effectivePriority(task)!==INTERACTIVE&&running>=MAX_INFLIGHT-1)break;
            queue.shift();
            if(!stillAllowed(task.sha)||![...task.images].some(img=>img.isConnected)){
                finish(task,null);continue;
            }
            running++;
            obtainNetwork(task.sha,task.source,task.route).then(url=>finish(task,url),()=>finish(task,null))
                .finally(()=>{running--;pump();});
        }
    }
    const visibleImages=new WeakSet();
    function effectivePriority(task) {
        return [...task.images].some(img=>img.isConnected&&visibleImages.has(img))?INTERACTIVE:task.priority;
    }
    function setVisible(img,visible) {
        if(!img)return;
        if(visible){visibleImages.add(img);load(img,COVER);}
        else visibleImages.delete(img);
        pump();
    }
    function paint(img,url) {
        // A blob already resident in memory should not be delayed by native
        // lazy loading, particularly on mobile WebKit after a fast scroll.
        if(url.startsWith('blob:'))img.loading='eager';
        img.src=url;
        img.removeAttribute('data-src');
    }
    function load(img, priority=COVER) {
        const sha=img?.dataset.orderPreviewSha;
        if(!valid(sha))return false;
        if(!stillAllowed(sha))return true;
        priority=priorityOf(priority);
        if(priority===INTERACTIVE)interactiveUntil=Date.now()+1500;
        let task=pending.get(sha);
        if(task){
            task.priority=Math.min(task.priority,priority);
            task.images.add(img);
            pump();
        }
        if(img.dataset.orderCacheLoading==='1'||img.getAttribute('src'))return true;
        const source=img.dataset.src||'',route=img.dataset.orderPreviewRoute||'';
        img.dataset.orderCacheLoading='1';
        state(img,'loading');
        if(blobs.has(sha)){
            counters.memoryHits++;
            paint(img,blobs.get(sha));
            delete img.dataset.orderCacheLoading;
            return true;
        }
        if(!task){
            let resolve;
            const promise=new Promise(done=>{resolve=done;});
            task={sha,source,route,resolve,promise,priority,images:new Set([img])};
            pending.set(sha,task);
            const current=task;
            readLocal(sha).then(url=>{
                if(url){finish(current,url);return;}
                if(!stillAllowed(sha)||![...current.images].some(i=>i.isConnected)){finish(current,null);return;}
                queue.push(current);pump();
            },()=>{queue.push(current);pump();});
        }
        task.promise.then(url=>{
            delete img.dataset.orderCacheLoading;
            if(!stillAllowed(sha)||!img.isConnected||img.dataset.orderPreviewSha!==sha)return;
            const fallback=route?route+(route.includes('?')?'&':'?')+'cdn_bypass=1':source;
            if(!url)counters.networkFallbacks++;
            if(url||fallback)paint(img,url||fallback);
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
    window.OrderGuestImages = {load,reconcile,invalidate,renew,setVisible,stats:()=>({...counters}),INTERACTIVE,NEIGHBOUR,COVER,WARM,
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
