import assert from "node:assert/strict";
import { test } from "node:test";
import { observePet, readPetSurface } from "./pet_surface.mjs";

const bridge = "http://127.0.0.1:28800";
const voice = "http://127.0.0.1:28900";
function sample({ready = true, mode = "model", visible = true, includeRuntime = true, profile = "installer-smoke"} = {}) {
  const runtime = { modelId: "builtin:model", kind: "live2d", ready,
    setPhase() {}, playAction() {}, alphaHitTest() {} };
  const reactRoot = {};
  const mounted = { memoizedState: includeRuntime ? {memoizedState: runtime} : null };
  reactRoot.stateNode = {current: {child: mounted}};
  const canvas = {width: 100, height: 80, checkVisibility: () => true, isConnected: true,
    getBoundingClientRect: () => ({top: 0, left: 0, bottom: 80, right: 100, width: 100, height: 80}),
    parentElement: {"__reactFiber$fixture": {return: reactRoot}}};
  const document = {
    visibilityState: visible ? "visible" : "hidden",
    querySelectorAll: () => [canvas],
    createElement: () => ({getContext: () => ({
      drawImage() {},
      getImageData() {
        const data = new Uint8Array(100 * 80 * 4);
        if (mode === "opaque") data.fill(255);
        if (mode === "model") for (let y=8; y<16; y++) for (let x=20; x<25; x++) data[(100*y+x)*4+3]=255;
        return {data};
      },
    })}),
  };
  const window = {__TAURI_INTERNALS__: {metadata: {currentWindow: {label:"pet"}}},
    __AGENT_FRIEND_SETTINGS__: {avatarModelId: runtime.modelId},
    __AGENT_FRIEND_LOCAL_SERVICES__: {profileId: profile, bridge, voice}};
  const originals = Object.fromEntries(["window","document","innerWidth","innerHeight"].map(k => [k,Object.getOwnPropertyDescriptor(globalThis,k)]));
  Object.assign(globalThis, {document, window, innerWidth: 100, innerHeight: 80});
  try {
    return readPetSurface({bridge,voice});
  } finally {
    for (const [k,descriptor] of Object.entries(originals)) {
      if (descriptor) Object.defineProperty(globalThis,k,descriptor);
      else delete globalThis[k];
    }
  }
}
test("visible configured model clips only its own nontransparent canvas region", () => {
  const result = sample();
  assert.equal(result.stage,"model-pixels");
  assert.equal(result.pixels,40);
  assert.equal(result.cropAllowed,true);
  assert.deepEqual(result.clip,{x:19,y:7,width:7,height:10});
});
test("hidden, fallback, missing readiness, empty and opaque surfaces have separate outcomes", () => {
  assert.equal(sample({visible:false}).stage,"hidden");
  assert.equal(sample({ready:false}).stage,"model-loading");
  assert.equal(sample({includeRuntime:false}).stage,"runtime-unobserved");
  assert.equal(sample({mode:"empty"}).stage,"no-model-pixels");
  assert.equal(sample({mode:"opaque"}).stage,"opaque-background");
  assert.equal(sample({profile:"production"}).stage,"identity-mismatch");
});
test("observer starts independently and saves only a bounded pet crop", async () => {
  let release;
  const delayed = new Promise(resolve => {release=resolve;});
  const state = sample();
  const captures = [];
  const page = {
    url: () => "http://tauri.localhost/pet.html",
    evaluate: async fn => fn===readPetSurface ? delayed : true,
    screenshot: async args => captures.push(args),
  };
  const marks = [];
  const browser = {contexts:()=>[{pages:()=>[page]}]};
  const obs = observePet(browser,{bridge,voice,path:"only-avatar.png"}, e => marks.push(e));
  assert.deepEqual(marks,[]);
  release(state);
  const result = await obs.finish();
  assert.equal(result.screenshot,"pet-webview-model-crop");
  assert.equal(result.nativeWindowVisible,true);
  assert.deepEqual(captures[0].clip,state.clip);
  assert.ok(marks.includes("petModelPixels"));
});
