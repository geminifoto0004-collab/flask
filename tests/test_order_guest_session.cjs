const {test}=require('node:test'), assert=require('node:assert/strict'), fs=require('node:fs'), path=require('node:path'), vm=require('node:vm');
const html=fs.readFileSync(path.join(__dirname,'../order_tracking/templates/tracking/guest_customer.html'),'utf8');
const source=[...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m=>m[1]).find(s=>s.includes('window.OrderGuestSession={check,deny}'));
const SAME='a'.repeat(64), NEW='b'.repeat(64), TWO=7200000;
function harness(){
 let time=0,calls=0,reloads=0,renewed=0,invalidated=0,status=200,revision=SAME;
 const handlers={},winHandlers={},timers=[];
 const node=()=>({dataset:{},hidden:true,inert:false,tagName:'DIV',addEventListener(){}});
 const notice=node(),message=node(),retry=node(),wall=node();
 const body={dataset:{orderSessionRevision:SAME},children:[notice,wall]};
 const doc={body,hidden:false,getElementById:id=>({orderGuestSessionNotice:notice,orderGuestSessionMessage:message,orderGuestSessionRetry:retry})[id],addEventListener:(k,v)=>handlers[k]=v};
 const window={addEventListener:(k,v)=>winHandlers[k]=v,OrderGuestImages:{renew(){renewed++},invalidate(){invalidated++}}};
 vm.runInNewContext(source,{window,document:doc,Date:{now:()=>time},AbortController,
   location:{pathname:'/share/test',reload(){reloads++}},setInterval:f=>timers.push(f),setTimeout:()=>0,clearTimeout(){},
   fetch:async()=>{calls++;return {status,ok:status===200,json:async()=>({ok:true,revision})}}});
 return {doc,notice,wall,window,handlers,winHandlers,timers,set time(v){time=v},set status(v){status=v},set revision(v){revision=v},get calls(){return calls},get reloads(){return reloads},get renewed(){return renewed},get invalidated(){return invalidated}};
}
async function flush(){for(let i=0;i<6;i++)await Promise.resolve();}
test('no polling or rebuilding in a normal two-hour session',async()=>{
 const h=harness();h.time=119*60000;h.timers[0]();h.handlers.visibilitychange();await flush();
 assert.equal(h.calls,0);assert.equal(h.reloads,0);assert.equal(h.wall.inert,false);
 h.time=TWO;h.timers[0]();await flush();
 assert.equal(h.calls,1);assert.equal(h.renewed,1);assert.equal(h.reloads,0);assert.equal(h.notice.hidden,true);
});
test('hidden tab does not poll; return verifies without destroying matching content',async()=>{
 const h=harness();h.doc.hidden=true;h.time=TWO+180000;h.timers[0]();assert.equal(h.calls,0);
 h.doc.hidden=false;h.handlers.visibilitychange();await flush();
 assert.equal(h.calls,1);assert.equal(h.reloads,0);assert.equal(h.invalidated,0);assert.equal(h.wall.inert,false);
});
test('only new revision reloads; denied share clears cache, temporary error pauses without clearing',async()=>{
 const changed=harness();changed.time=TWO;changed.revision=NEW;await changed.window.OrderGuestSession.check();assert.equal(changed.reloads,1);
 const revoked=harness();revoked.time=TWO;revoked.status=410;await revoked.window.OrderGuestSession.check();assert.equal(revoked.invalidated,1);assert.equal(revoked.reloads,0);assert.equal(revoked.wall.inert,true);
 const failed=harness();failed.time=TWO+180000;failed.status=503;await failed.window.OrderGuestSession.check();assert.equal(failed.invalidated,0);assert.equal(failed.reloads,0);assert.equal(failed.wall.inert,true);
 failed.status=200;await failed.window.OrderGuestSession.check(true);assert.equal(failed.wall.inert,false);assert.equal(failed.renewed,1);
});
