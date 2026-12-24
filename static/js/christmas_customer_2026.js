(function(){
"use strict";
const parts=new Intl.DateTimeFormat("en-US",{timeZone:"America/Santiago",month:"numeric",day:"numeric"}).formatToParts(new Date());
const month=Number(parts.find(x=>x.type==="month")?.value),day=Number(parts.find(x=>x.type==="day")?.value);
if(month!==12||day<24||day>26)return;
// Keep the one-hour limit independent for each customer share URL.
const cooldownKey="xingwang-christmas-greeting-last-shown-2026:"+location.pathname;
const cooldownMs=60*60*1000;
try {
  const lastShown=Number(localStorage.getItem(cooldownKey)||0);
  if(lastShown>0 && Date.now()-lastShown>=0 && Date.now()-lastShown<cooldownMs)return;
} catch (_) { /* Storage may be disabled; keep greeting functional. */ }

const customer=(
  document.querySelector(".profile-head .guest-qr-trigger")?.textContent ||
  document.querySelector(".profile-copy strong")?.textContent ||
  document.querySelector(".profile-head strong")?.textContent ||
  document.querySelector("[data-customer-name]")?.getAttribute("data-customer-name") ||
  document.querySelector("header strong")?.textContent ||
  document.querySelector("header h1")?.textContent ||
  ""
).trim();
const themes=[
{a:"#690c22",b:"#190d16",c:"#efb957",decor:"🎄",trim:"✦ ✧ ✦"},
{a:"#124b37",b:"#071b19",c:"#f2d48c",decor:"🎄",trim:"❄ ✧ ❄"},
{a:"#152d62",b:"#070e2b",c:"#dce9ff",decor:"❄️",trim:"✧ ❄ ✧"}
],t=themes[Math.floor(Math.random()*themes.length)];
const css=document.createElement("style");
css.textContent=`
#xw-xmas{position:fixed;inset:0;z-index:2147483000;display:grid;place-items:center;background:radial-gradient(circle at 50% 35%,#315444,#091513 75%);font-family:Georgia,serif;overflow:auto;padding:14px}
#xw-xmas *{box-sizing:border-box}
#xw-xmas .xw-card{position:relative;isolation:isolate;width:min(94vw,980px);min-height:min(76vh,580px);border:3px solid ${t.c};border-radius:8px;box-shadow:0 24px 75px #000b,inset 0 0 0 7px #110e17,inset 0 0 0 9px ${t.c}77;background:radial-gradient(ellipse at 50% 40%,${t.a} 0%,${t.b} 95%);color:#fff6dd;display:flex;align-items:center;justify-content:center;flex-direction:column;text-align:center;padding:45px 8%;opacity:0;transform:translateY(40px) scale(.75);transition:opacity .9s,transform .9s;overflow:hidden}
#xw-xmas .xw-card.visible{opacity:1;transform:none}
#xw-xmas .xw-card:before{content:"❧  ✦  ❧";position:absolute;top:18px;left:0;right:0;color:${t.c};letter-spacing:7px;font-size:27px}
#xw-xmas .xw-card:after{content:"❧  ✦  ❧";position:absolute;bottom:17px;left:0;right:0;color:${t.c};letter-spacing:14px;font-size:22px}
#xw-xmas .xw-decor{position:absolute;font-size:clamp(190px,30vw,340px);opacity:.08;right:-3%;bottom:-18%;pointer-events:none}
#xw-xmas h1{font:italic 500 clamp(34px,6vw,72px) Georgia,serif;color:${t.c};margin:0 0 14px;text-shadow:0 3px 12px #000b}
#xw-xmas .xw-person{font:italic 500 clamp(23px,3.1vw,38px) Georgia,serif;color:${t.c};margin:0 0 23px}
#xw-xmas .xw-rule{height:1px;width:180px;background:linear-gradient(90deg,transparent,${t.c},transparent);margin:0 0 20px}
#xw-xmas .xw-wish{font:italic clamp(14px,1.7vw,21px)/1.55 Georgia,serif;max-width:670px;margin:0;text-shadow:0 2px 6px #0007}
#xw-xmas .xw-sign{font-size:clamp(13px,1.6vw,19px);letter-spacing:.08em;margin:27px 0 0;color:${t.c};font-weight:bold}
#xw-xmas .xw-gift{position:absolute;inset:0;display:grid;place-items:center;transition:opacity .7s,visibility .7s}
#xw-xmas .xw-gift.gone{opacity:0;visibility:hidden;pointer-events:none}
#xw-xmas .xw-present{position:relative;width:220px;height:240px;animation:xw-enter .8s both,xw-wiggle .6s 1.2s 2;filter:drop-shadow(0 24px 18px #0008)}
#xw-xmas .xw-box{position:absolute;bottom:0;left:8%;width:84%;height:160px;border:3px solid #ffce71;border-radius:8px;background:linear-gradient(110deg,#8d071c,#e9444a,#970b20)}
#xw-xmas .xw-box:before{content:"";position:absolute;left:42%;top:0;bottom:0;width:16%;background:linear-gradient(90deg,#ac721f,#ffe6a2,#bd8127)}
#xw-xmas .xw-box:after{content:"";position:absolute;top:43%;left:0;right:0;height:15%;background:linear-gradient(#ac721f,#ffe6a2,#bd8127)}
#xw-xmas .xw-lid{position:absolute;left:2%;top:66px;width:96%;height:50px;border:3px solid #ffe0a0;border-radius:7px;background:linear-gradient(90deg,#a40921,#ed454c,#8c091e);transition:transform 1s,opacity .8s}
#xw-xmas .xw-bow{position:absolute;top:0;left:50%;transform:translateX(-50%);font-size:90px;transition:transform 1s,opacity .8s}
#xw-xmas .xw-gift.open .xw-lid{transform:translate(-55px,-160px) rotate(-30deg);opacity:0}
#xw-xmas .xw-gift.open .xw-bow{transform:translate(-90px,-185px) rotate(-35deg);opacity:0}
#xw-xmas .xw-gift.open .xw-present{opacity:0;transition:opacity .8s .7s}
#xw-xmas .xw-hint{position:absolute;bottom:10%;color:#f6e8c7;font-size:17px;text-align:center}
#xw-xmas .xw-close{position:absolute;z-index:5;top:14px;right:15px;border:1px solid #ffffff66;background:#0005;color:white;border-radius:50%;width:35px;height:35px;font-size:23px;cursor:pointer}
#xw-xmas .xw-flake{position:absolute;top:-20px;background:white;border-radius:50%;pointer-events:none;opacity:.65;animation:xw-fall linear infinite}
@keyframes xw-fall{to{transform:translate(35px,110vh)}}
@keyframes xw-enter{from{transform:translateY(140px) scale(.4);opacity:0}to{transform:none;opacity:1}}
@keyframes xw-wiggle{30%{transform:rotate(-4deg)}70%{transform:rotate(4deg)}}
@media(max-width:600px){#xw-xmas .xw-card{min-height:78vh;padding:55px 7%}#xw-xmas .xw-wish{font-size:15px}}
/* Refined luxury holiday stationery: restrained metallic frame and ornaments */
#xw-xmas{background:radial-gradient(ellipse at 50% 35%,#1c4035 0%,#071714 72%,#030b0a 100%)}
#xw-xmas .xw-card{width:min(91vw,890px);min-height:min(72vh,540px);border:1px solid ${t.c};border-radius:3px;box-shadow:0 0 0 7px ${t.b},0 0 0 8px ${t.c}99,0 35px 90px #000b,inset 0 0 90px #0005;background:radial-gradient(ellipse at 50% 35%,${t.a} 0%,${t.b} 88%);padding:65px 11% 60px}
#xw-xmas .xw-card:before{content:"✦   ✧   ✦";font-size:19px;letter-spacing:8px;top:24px;opacity:.9}
#xw-xmas .xw-card:after{content:"✦   ✧   ✦";font-size:19px;letter-spacing:8px;bottom:22px;opacity:.9}
#xw-xmas .xw-decor{font-size:180px;opacity:.035;right:1%;bottom:-3%}
#xw-xmas h1{font-size:clamp(40px,5.2vw,65px);font-weight:400;letter-spacing:-.025em;margin-bottom:17px;text-shadow:0 5px 20px #0007}
#xw-xmas .xw-person{font-size:clamp(20px,2.5vw,29px);font-weight:400;letter-spacing:.025em;color:#fff1d7;margin-bottom:24px}
#xw-xmas .xw-rule{width:min(55%,260px);height:1px;background:linear-gradient(90deg,transparent,${t.c}bb,transparent);margin-bottom:24px}
#xw-xmas .xw-wish{font-size:clamp(16px,1.65vw,20px);line-height:1.8;max-width:630px;font-weight:400}
#xw-xmas .xw-sign{font-size:clamp(12px,1.4vw,16px);letter-spacing:.075em;margin-top:29px}
#xw-xmas .xw-close{top:17px;right:18px;width:40px;height:40px}
@media(max-width:600px){#xw-xmas .xw-card{padding:65px 8% 55px;min-height:65vh}#xw-xmas .xw-wish{font-size:15px;line-height:1.65}}
@media(prefers-reduced-motion:reduce){#xw-xmas *{animation:none!important;transition:none!important}}
`;
document.head.append(css);
const layer=document.createElement("div");layer.id="xw-xmas";layer.setAttribute("role","dialog");layer.setAttribute("aria-modal","true");layer.setAttribute("aria-label","Saludo navideño");
layer.innerHTML='<button class="xw-close" aria-label="Cerrar">×</button><div class="xw-gift"><div class="xw-present"><div class="xw-box"></div><div class="xw-lid"></div><div class="xw-bow">🎀</div></div><div class="xw-hint">Un regalo especial para usted...</div></div><div class="xw-card"><div class="xw-decor"></div><h1>¡Feliz Navidad!</h1><p class="xw-person"></p><div class="xw-rule"></div><p class="xw-wish">Que esta Navidad llene su hogar de alegría y que el 2027 llegue con salud, prosperidad y nuevos éxitos.<br><em>Gracias por su confianza.</em></p><p class="xw-sign">Con cariño, EMPRESA XINGWANG TEXTIL</p></div>';
layer.querySelector(".xw-decor").textContent="✧";
const person=layer.querySelector(".xw-person");
person.textContent=customer?("Estimado "+customer):"Estimado cliente";
person.style.display="block";
document.body.append(layer);
try { localStorage.setItem(cooldownKey,String(Date.now())); } catch (_) {}

const close=()=>{layer.remove();css.remove();document.removeEventListener("keydown",onKey)};
const onKey=e=>{if(e.key==="Escape")close()};
document.addEventListener("keydown",onKey);
layer.querySelector(".xw-close").addEventListener("click",close);
const gift=layer.querySelector(".xw-gift"),card=layer.querySelector(".xw-card");
setTimeout(()=>gift.classList.add("open"),2200);
setTimeout(()=>card.classList.add("visible"),3050);
setTimeout(()=>gift.classList.add("gone"),3400);
// Keep the greeting visible for three seconds, then return to orders.
setTimeout(close,6050);
for(let i=0;i<46;i++){const f=document.createElement("i");f.className="xw-flake";const size=1+Math.random()*4;f.style.cssText="left:"+Math.random()*100+"%;width:"+size+"px;height:"+size+"px;animation-duration:"+(6+Math.random()*10)+"s;animation-delay:-"+Math.random()*16+"s";layer.append(f)}
})();