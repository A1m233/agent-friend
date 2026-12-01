// Local Tauri WebView probe. Results contain pet geometry only, never conversation text.
import { mkdir, writeFile } from "node:fs/promises";
import { resolve } from "node:path";
import assert from "node:assert/strict";

const [output, scenario = "inspect"] = process.argv.slice(2);
if (!output || !["inspect", "calibration", "menu"].includes(scenario)) throw Error("Expected NEW_OUTPUT_DIR [inspect|calibration|menu]");
await mkdir(output, { recursive: false });
const targets = await fetch("http://127.0.0.1:9222/json/list", {
  signal: AbortSignal.timeout(10000),
}).then(r => r.json());
const matches = targets.filter(t => t.url === "http://localhost:1420/pet.html");
if (matches.length !== 1) throw Error("Expected one local dev pet WebView");
const endpoint = new URL(matches[0].webSocketDebuggerUrl);
if (endpoint.hostname !== "127.0.0.1" || endpoint.port !== "9222") throw Error("Unexpected CDP endpoint");
const socket = new WebSocket(endpoint);
await new Promise((done, reject) => {
  const timer = setTimeout(() => { socket.close(); reject(Error("CDP connect timeout")); }, 10000);
  socket.addEventListener("open", () => { clearTimeout(timer); done(); }, { once: true });
  socket.addEventListener("error", error => { clearTimeout(timer); reject(error); }, { once: true });
});
let next = 0;
const pending = new Map();
socket.addEventListener("message", ({ data }) => {
  const message = JSON.parse(data);
  const request = pending.get(message.id);
  if (!request) return;
  pending.delete(message.id);
  clearTimeout(request.timer);
  if (message.error) request.reject(Error(JSON.stringify(message.error)));
  else request.done(message.result);
});
function send(method, params = {}) {
  return new Promise((done, reject) => {
    const id = ++next;
    const timer = setTimeout(() => { pending.delete(id); reject(Error("CDP timeout")); }, 30000);
    pending.set(id, { done, reject, timer });
    socket.send(JSON.stringify({ id, method, params }));
  });
}
async function evaluate(expression) {
  const response = await send("Runtime.evaluate", { expression, returnByValue: true, awaitPromise: true });
  if (response.exceptionDetails) throw Error(JSON.stringify(response.exceptionDetails));
  return response.result.value;
}
try {
  const identity = await evaluate(`({url:location.href,label:window.__TAURI_INTERNALS__?.metadata?.currentWindow?.label})`);
  if (identity.label !== "pet") throw Error("Not the Tauri pet window");
  const sample = await evaluate(`(() => {
    const canvas = document.querySelector('canvas');
    const host = canvas?.parentElement;
    const key = host && Object.keys(host).find(k=>k.startsWith('__reactFiber$'));
    let fiber=key?host[key]:null;
    let refs=[];
    for(let depth=0;fiber&&depth<24;depth++,fiber=fiber.return){
      if(fiber.type?.name!=='Spine38AvatarSurface')continue;
      let hook=fiber.memoizedState;
      for(let i=0;hook&&i<30;i++,hook=hook.next){
        const value=hook.memoizedState?.current;
        if(value===undefined)continue;
        if(value===null||typeof value!=='object'){refs.push({index:i,value});continue;}
        if('accepted' in value||('w' in value&&'h' in value)){refs.push({index:i,value});continue;}
        if('renderer' in value){refs.push({index:i,kind:'app',resolution:value.renderer.resolution});continue;}
        if('scale' in value&&'position' in value){refs.push({index:i,kind:value.constructor.name,x:value.x,y:value.y,scaleX:value.scale.x,scaleY:value.scale.y});}
      }
      break;
    }
    return {at:new Date().toISOString(),timeOrigin:performance.timeOrigin,dpr:devicePixelRatio,
      anchor:window.__AGENT_FRIEND_ANCHOR_DIAGNOSTICS__,canvas:canvas?{width:canvas.width,height:canvas.height}:null,refs};
  })()`);
  await writeFile(resolve(output, "inspect.json"), JSON.stringify({identity,sample},null,2));
  const menu = await evaluate(`(async () => {
    const rect = element => { const r=element?.getBoundingClientRect(); return r?{x:r.x,y:r.y,w:r.width,h:r.height}:null; };
    const bar=document.querySelector('[data-anchor-diagnostics="actionbar"]');
    const context=await window.__TAURI_INTERNALS__.invoke('get_pet_accessory_context');
    return {at:new Date().toISOString(),dpr:devicePixelRatio,context,
      anchor:window.__AGENT_FRIEND_ANCHOR_DIAGNOSTICS__?.actionBarAnchor,
      bar:rect(bar),buttons:bar?[...bar.querySelectorAll('button')].map(b=>({label:b.getAttribute('aria-label'),rect:rect(b)})):[],
      tooltip:rect(document.querySelector('[data-slot="tooltip-content"]'))};
  })()`);
  await writeFile(resolve(output, "menu.json"), JSON.stringify(menu,null,2));
  const screenshot = await send("Page.captureScreenshot", { format: "png" });
  await writeFile(resolve(output,"pet-webview.png"),Buffer.from(screenshot.data,"base64"));
  if (scenario === "menu") {
    const { replayMenu } = await import("./menu.mjs");
    await replayMenu({ evaluate, send, output });
  }
  if (scenario === "calibration") {
    const replay = await evaluate(`(async () => {
      const canvas=document.querySelector('canvas'), host=canvas?.parentElement;
      const key=host&&Object.keys(host).find(k=>k.startsWith('__reactFiber$'));
      let fiber=key?host[key]:null;
      while(fiber&&fiber.type?.name!=='Spine38AvatarSurface')fiber=fiber.return;
      if(!fiber)throw Error('Expected Spine38 surface');
      const refs=[];for(let hook=fiber.memoizedState;hook;hook=hook.next)refs.push(hook.memoizedState);
      const app=refs[1]?.current,slot=refs[2]?.current,spine=refs[4]?.current;
      if(app?.view!==canvas||!refs[24]?.current?.accepted||refs[22]?.current!==true||!slot||!spine)throw Error('Unexpected hook layout or uncalibrated model');
      const original=refs.slice(0,25).map(ref=>ref?.current);
      const position={x:slot.x,y:slot.y}, originalScale=slot.scale.x, autoUpdate=spine.autoUpdate;
      const {findAdaptiveVisibleRegionFromApp,findVisibleRegionFromApp}=await import('/src/pet/avatarRuntime/framebuffer.ts');
      const viewport={x:0,y:0,w:canvas.width/app.renderer.resolution,h:canvas.height/app.renderer.resolution};
      const read=()=>{
        app.render();
        return {scale:slot.scale.x,normalization:refs[18].current,stability:structuredClone(refs[24].current),
          ready:refs[22].current,givenUp:refs[23].current,
          pixels:findVisibleRegionFromApp(app,viewport)?.bounds??null};
      };
      const restore=()=>{
        for(let i=10;i<=24;i++)if(refs[i]&&'current' in refs[i])refs[i].current=original[i];
        slot.position.set(position.x,position.y);slot.scale.set(originalScale);refs[11].current=null;
        spine.autoUpdate=autoUpdate;app.render();
      };
      const rounds=[];
      try {
        spine.autoUpdate=false;
        for(let round=0;round<3;round++){
          restore();spine.autoUpdate=false;
          const before=read();
          if(!before.pixels)throw Error('No full-frame pixels');
          slot.y+=viewport.h-before.pixels.y-before.pixels.h/2;app.render();
          const clipped=read();
          const adaptive=findAdaptiveVisibleRegionFromApp(app,clipped.pixels);
          refs[22].current=false;refs[23].current=false;
          refs[24].current={accepted:null,candidate:null,candidateCount:0,scanAfterMs:0};
          await new Promise(done=>setTimeout(done,round===0?8500:1200));
          const after=read();
          slot.position.set(position.x,position.y);app.render();
          await new Promise(done=>setTimeout(done,1200));
          const recovered=read();
          rounds.push({before,clipped,adaptive,after,recovered,enlargementFactor:after.scale/before.scale});
        }
      } finally {restore();}
      return {evidenceLevel:'real Tauri WebView + actual imported model + injected calibration reset and placement',
        limitation:'Controlled renderer reproduction, not an OS lock/unlock reproduction. Private React refs; original state restored.',rounds,restored:read()};
    })()`);
    await writeFile(resolve(output,"calibration.json"),JSON.stringify(replay,null,2));
    console.log(JSON.stringify({output,rounds:replay.rounds.map(r=>({factor:r.enlargementFactor,accepted:r.after.stability.accepted,ready:r.after.ready})),restored:replay.restored.scale},null,2));
    for (const round of replay.rounds) {
      assert.equal(round.enlargementFactor, 1, "Clipped frames must not enlarge the model");
      assert.equal(round.after.stability.accepted, null, "Clipped samples must stay unaccepted");
      assert.equal(round.after.givenUp, false, "Clipping must not exhaust the empty-frame fallback");
      assert.equal(round.recovered.ready, true, "Full frames must allow calibration to finish");
      assert.ok(Math.abs(round.recovered.scale / round.before.scale - 1) < 0.08,
        "Recovery should preserve the full model scale within animation/rasterization tolerance");
    }
  } else console.log(JSON.stringify({output,identity,dpr:sample.dpr,sprite:sample.anchor?.spriteScreen,refs:sample.refs.filter(r=>[18,22,23,24].includes(r.index))},null,2));
} finally { socket.close(); }
