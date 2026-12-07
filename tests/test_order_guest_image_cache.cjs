const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const source=fs.readFileSync(path.join(__dirname,'../order_tracking/static/tracking/js/order_guest_image_cache.js'),'utf8');
const SHA='a'.repeat(64), OTHER='b'.repeat(64);
function image(sha=SHA,src='https://images.example.test/order-v2/one'){
  const attrs={};
  return {dataset:{orderPreviewSha:sha,orderPreviewRoute:'/share/token/thumb/'+sha,src},
    isConnected:true,getAttribute:n=>attrs[n]||null,
    removeAttribute(n){delete attrs[n];if(n==='data-src')delete this.dataset.src;},
    set src(v){attrs.src=v},get src(){return attrs.src}};
}
function disk(){
  const stores=new Map();
  return {stores,async open(name){
    if(!stores.has(name))stores.set(name,new Map());
    const map=stores.get(name);
    return {async keys(){return [...map.keys()].map(x=>new Request(x));},
      async match(key){return map.get(key.url)?.clone();},
      async put(key,res){map.set(key.url,res.clone());},
      async delete(key){return map.delete(key.url);}};
    },async delete(name){return stores.delete(name);}};
}
function harness({store=disk(),imgs=[image()],scope='c'.repeat(64),verified=true,fetchGate=null}={}){
  let calls=0, reloads=0; const starts=[];
  const win={caches:store,URL,addEventListener(){}};
  const doc={body:{dataset:{guestToken:'test-token',orderCacheScope:scope}},hidden:false,
    querySelectorAll(){return imgs},getElementById(){return null;},addEventListener(){}};
  vm.runInNewContext(source,{window:win,document:doc,URL,Request,Response,Date,
    caches:store,location:{origin:'https://render.example.test',reload(){reloads++;}},
    setInterval(){},fetch:async url=>{calls++; const sha=imgs.find(i=>i.dataset.src===url||i.dataset.orderPreviewRoute===url)?.dataset.orderPreviewSha||SHA;
      starts.push(sha); if(fetchGate) await fetchGate(sha);
      return new Response('bytes',{headers:{'Content-Type':'image/jpeg','ETag':'"sha256-'+sha+'"',
       'X-Order-CDN-Version':verified?'order-images-v2':'legacy'}});}});
  return {get calls(){return calls},get reloads(){return reloads},api:win.OrderGuestImages,imgs,store,starts};
}
async function drain(){for(let i=0;i<20;i++)await new Promise(resolve=>setImmediate(resolve));}
test('fresh page allows existing bytes after signed URL and backend change',async()=>{
  const store=disk(),a=harness({store});
  assert.equal(a.api.load(a.imgs[0]),true);await drain();
  assert.equal(a.calls,1);assert.match(a.imgs[0].src,/^blob:/);
  const b=harness({store,imgs:[image(SHA,'https://images.example.test/order-v2/two')]});
  b.api.load(b.imgs[0]);await drain();
  assert.equal(b.calls,0);assert.match(b.imgs[0].src,/^blob:/);
});
test('new version removes old preview and cannot read unauthorized cache',async()=>{
  const a=harness();a.api.load(a.imgs[0]);await drain();
  a.api.reconcile({querySelectorAll:()=>[image(OTHER)]});await drain();
  assert.equal(a.imgs[0].src,undefined);
  a.api.load(a.imgs[0]);await drain();
  assert.equal(a.calls,1);
  assert.equal([...a.store.stores.values()][0].size,0);
});
test('different share cannot reuse bytes; revoked share deletes cache',async()=>{
  const store=disk(),a=harness({store});a.api.load(a.imgs[0]);await drain();
  const b=harness({store,scope:'d'.repeat(64)});b.api.load(b.imgs[0]);await drain();
  assert.equal(b.calls,1);
  a.api.invalidate();await drain();
  assert.equal(a.imgs[0].src,undefined);
  assert.equal(store.stores.has('order-guest-preview-v2-'+'c'.repeat(64)),false);
  assert.equal(store.stores.has('order-guest-preview-v2-'+'d'.repeat(64)),true);
});
test('unverified or legacy response falls back without storing image',async()=>{
  const a=harness({verified:false});a.api.load(a.imgs[0]);await drain();
  assert.equal(a.imgs[0].src,a.imgs[0].dataset.orderPreviewRoute+'?cdn_bypass=1');
  assert.equal([...a.store.stores.values()][0].size,0);
});

test('passive covers leave an interactive slot and queued navigation jumps ahead',async()=>{
  const shas=['a','b','c','d','e','f','1'].map(x=>x.repeat(64));
  const imgs=shas.map(sha=>image(sha,'/share/token/thumb/'+sha));
  const releases=new Map();
  const h=harness({imgs,fetchGate:sha=>new Promise(resolve=>releases.set(sha,resolve))});
  for(let i=0;i<6;i++)h.api.load(imgs[i],2);
  await drain();
  assert.equal(h.starts.length,3);
  h.api.load(imgs[5],0);
  await drain();
  assert.equal(h.starts.length,4);
  assert.equal(h.starts[3],shas[5]);
  h.api.load(imgs[6],0);
  releases.get(shas[0])();
  await drain();
  assert.equal(h.starts[4],shas[6]);
  for(const release of releases.values())release();
  await drain();
  for(const release of releases.values())release();
  await drain();
});
test('already verified preview displays without waiting behind network queue',async()=>{
  const imgs=[image(SHA,'/share/token/thumb/'+SHA),image(SHA,'/share/token/thumb/'+SHA)];
  const h=harness({imgs});
  h.api.load(imgs[0]);await drain();
  h.api.load(imgs[1],0);
  assert.match(imgs[1].src,/^blob:/);
  assert.equal(h.calls,1);
});

test('disk cache in a second tab bypasses a saturated network queue',async()=>{
  const store=disk(), cached=image(OTHER,'/share/token/thumb/'+OTHER);
  const first=harness({store,imgs:[cached]});
  first.api.load(cached);await drain();assert.equal(first.api.stats().stored,1);
  const imgs=['c','d','e','f'].map(x=>image(x.repeat(64),'/share/token/thumb/'+x.repeat(64))).concat(image(OTHER,'/share/token/thumb/'+OTHER));
  const releases=new Map();
  const second=harness({store,imgs,fetchGate:sha=>new Promise(resolve=>releases.set(sha,resolve))});
  for(let i=0;i<4;i++)second.api.load(imgs[i],0);
  await drain();assert.equal(second.calls,4);
  second.api.load(imgs[4],0);await drain();
  assert.match(imgs[4].src,/^blob:/);assert.equal(second.calls,4);
  assert.equal(second.api.stats().diskHits,1);
  assert.equal(imgs[4].loading,'eager');
  for(const release of releases.values())release();
  await drain();
});
test('newly visible thumbnail is promoted ahead of old offscreen queue',async()=>{
 const shas=['a','b','c','d','e'].map(x=>x.repeat(64));
 const imgs=shas.map(sha=>image(sha,'/share/token/thumb/'+sha));
 const releases=new Map();
 const h=harness({imgs,fetchGate:sha=>new Promise(resolve=>releases.set(sha,resolve))});
 imgs.forEach(img=>h.api.load(img,2));await drain();
 assert.equal(h.starts.length,3);
 h.api.setVisible(imgs[4],true);await drain();
 assert.equal(h.starts[3],shas[4]);
 for(const release of releases.values())release();
 await drain();for(const release of releases.values())release();await drain();
});
test('cache storage read failure uses normal verified network, not B2 bypass',async()=>{
 const store=disk(),original=store.open;
 store.open=async name=>{const opened=await original(name);opened.match=async()=>{throw Error('storage read unavailable')};return opened};
 const h=harness({store});h.api.load(h.imgs[0]);await drain();
 assert.equal(h.calls,1);assert.match(h.imgs[0].src,/^blob:/);
 assert.ok(h.api.stats().storageErrors>=1);assert.equal(h.api.stats().networkFallbacks,0);
});
