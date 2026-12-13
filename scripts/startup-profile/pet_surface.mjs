// Installed WebView observation. The page function is serialized by Playwright.
import { setTimeout as wait } from "node:timers/promises";

export function readPetSurface({bridge, voice}) {
  const internals = window.__TAURI_INTERNALS__;
  const endpoints = window.__AGENT_FRIEND_LOCAL_SERVICES__;
  const state = { stage: "bootstrap" };
  if (!internals?.metadata?.currentWindow?.label || !endpoints) return state;
  if (internals.metadata.currentWindow.label !== "pet" || endpoints.profileId !== "installer-smoke"
      || endpoints.bridge !== bridge || endpoints.voice !== voice) return { stage: "identity-mismatch" };
  state.pageVisible = document.visibilityState === "visible";
  if (!state.pageVisible) return {...state, stage: "hidden"};
  const canvases = [...document.querySelectorAll("canvas")].filter(c => c.isConnected
    && c.width > 0 && c.height > 0 && c.checkVisibility({opacityProperty: true, visibilityProperty: true}));
  if (canvases.length !== 1) return {...state, stage: canvases.length ? "ambiguous-canvas" : "canvas-pending"};
  const canvas = canvases[0];
  const rect = canvas.getBoundingClientRect();
  if (rect.width < 1 || rect.height < 1 || rect.right <= 0 || rect.bottom <= 0
      || rect.left >= innerWidth || rect.top >= innerHeight) return {...state, stage: "canvas-outside-view"};
  state.canvasVisible = true;

  // Production anchor diagnostics are dev-only. Read only a committed ancestor's
  // existing PetAvatarRuntime state, matching its structural contract. If React
  // changes this representation, report the missing signal rather than counting
  // the load-error drawing or the transparent slot as the configured character.
  const mount = canvas.parentElement;
  const key = mount && Object.keys(mount).find(k => k.startsWith("__reactFiber$"));
  const fiber = key ? mount[key] : null;
  if (!fiber) return {...state, stage: "runtime-unobserved"};
  let root = fiber;
  while (root.return) root = root.return;
  if (!root.stateNode?.current) return {...state, stage: "runtime-unobserved"};
  const expected = window.__AGENT_FRIEND_SETTINGS__?.avatarModelId;
  let runtime;
  // Reused host nodes can still point into the previous alternate. Start from
  // the committed root and match only the active avatar runtime interface.
  const nodes = [root.stateNode.current];
  for (let depth = 0; nodes.length && depth < 512 && !runtime; depth++) {
    const node = nodes.pop();
    if (node.sibling) nodes.push(node.sibling);
    if (node.child) nodes.push(node.child);
    for (let hook = node.memoizedState, i = 0; hook && i < 192; hook = hook.next, i++) {
      const value = hook.memoizedState;
      if (value?.modelId === expected && expected && ["live2d","spine"].includes(value.kind)
          && typeof value.ready === "boolean" && typeof value.setPhase === "function"
          && typeof value.playAction === "function" && typeof value.alphaHitTest === "function") {
        runtime = value;
        break;
      }
    }
  }
  if (!runtime) return {...state, stage: "runtime-unobserved"};
  state.backend = runtime.kind;
  if (!runtime.ready) return {...state, stage: "model-loading"};
  state.modelReady = true;
  // Read a small, scaled copy of only the owned model canvas, after model readiness.
  // No new WebGL context, forced model render, or full-desktop pixel capture.
  const scale = Math.min(1, 256 / Math.max(canvas.width, canvas.height));
  const copy = document.createElement("canvas");
  const w = copy.width = Math.max(1, Math.ceil(canvas.width * scale));
  const h = copy.height = Math.max(1, Math.ceil(canvas.height * scale));
  let rgba;
  try {
    const ctx = copy.getContext("2d", {willReadFrequently: true});
    ctx.drawImage(canvas, 0, 0, w, h);
    rgba = ctx.getImageData(0, 0, w, h).data;
  } catch { return {...state, stage: "pixel-read-unavailable"}; }
  let x0 = w, x1 = -1, y0 = h, y1 = -1, pixels = 0;
  for (let i = 3, p = 0; i < rgba.length; i += 4, p++) {
    if (rgba[i] < 48) continue;
    const x = p % w, y = Math.floor(p / w);
    x0 = Math.min(x0, x); x1 = Math.max(x1, x);
    y0 = Math.min(y0, y); y1 = Math.max(y1, y); pixels++;
  }
  if (pixels < 8 || x1 - x0 < 2 || y1 - y0 < 2) return {...state, stage: "no-model-pixels"};
  if (pixels > w * h * 0.8) return {...state, stage: "opaque-background"};
  // Allow one downsample cell of padding. Intersect with the current WebView viewport.
  const x = Math.max(0, Math.floor(rect.left + (x0 - 1) * rect.width / w));
  const y = Math.max(0, Math.floor(rect.top + (y0 - 1) * rect.height / h));
  const right = Math.min(innerWidth, Math.ceil(rect.left + (x1 + 2) * rect.width / w));
  const bottom = Math.min(innerHeight, Math.ceil(rect.top + (y1 + 2) * rect.height / h));
  if (right <= x || bottom <= y) return {...state, stage: "pixels-outside-view"};
  const clip = { x, y, width: right - x, height: bottom - y };
  return {...state, stage: "model-pixels", sampleWidth: w, sampleHeight: h, pixels, clip,
    cropAllowed: clip.width <= 1200 && clip.height <= 1200 && clip.width * clip.height <= innerWidth * innerHeight * 0.75};
}

export function observePet(browser, config, emit) {
  let stopping = false;
  const seen = new Set();
  let last = {stage: "pet-target-pending"};
  let nativeVisible = null;
  let visibilityProbeAvailable = true;
  let nativeProbe;
  let capture = "not-requested";
  const once = event => {
    if (!seen.has(event)) { seen.add(event); emit(event); }
  };
  const collect = async () => {
    while (!stopping) {
      const pages = browser.contexts().flatMap(c => c.pages()).filter(page => {
        const url = new URL(page.url());
        return ["http://tauri.localhost","https://tauri.localhost"].includes(url.origin) && url.pathname === "/pet.html";
      });
      if (pages.length > 1) { last = {stage: "ambiguous-pet-target"}; return; }
      const page = pages[0];
      if (page) {
        last = await page.evaluate(readPetSurface, {bridge: config.bridge, voice: config.voice});
        if (stopping || last.stage === "identity-mismatch") return;
        if (last.pageVisible) once("petWebViewVisible");
        if (last.canvasVisible) once("petCanvasVisible");
        if (last.modelReady) once("petModelReady");
        if (last.pageVisible && nativeVisible !== true && visibilityProbeAvailable && !nativeProbe) {
          // This optional native IPC has an independent clock. It must not hold
          // up sampling the WebView's next frame if the shell is busy.
          nativeProbe = page.evaluate(() =>
            window.__TAURI_INTERNALS__.invoke("plugin:window|is_visible", {label: "pet"}))
            .then(visible => {
              if (stopping) return;
              nativeVisible = visible;
              if (nativeVisible === true) once("petWindowVisible");
            })
            .catch(() => { visibilityProbeAvailable = false; })
            .finally(() => { nativeProbe = undefined; });
        }
        if (last.stage === "model-pixels") {
          once("petModelPixels");
          if (config.path && last.cropAllowed) {
            try {
              await page.screenshot({path: config.path, clip: last.clip, omitBackground: true,
                                     timeout: 3000, scale: "css"});
              capture = "pet-webview-model-crop";
            } catch { capture = "capture-unavailable"; }
          } else if (config.path) capture = "crop-outside-limits";
          return;
        }
      }
      await wait(150);
    }
  };
  const done = collect().catch(() => { last = {stage: "pet-observer-unavailable"}; });
  return {
    // Only join after the chat sample has finished. A late or missing avatar is
    // reported as a gap and does not prevent recording the chat measurements.
    async finish() {
      let timer;
      await Promise.race([done, new Promise(resolve => { timer = setTimeout(resolve, config.path ? 15_000 : 5_000); })]);
      clearTimeout(timer);
      if (nativeProbe) {
        await Promise.race([nativeProbe, new Promise(resolve => { timer = setTimeout(resolve, 200); })]);
        clearTimeout(timer);
      }
      stopping = true;
      return { ...last, nativeWindowVisible: nativeVisible, screenshot: capture, samplingIntervalMs: 150, observed: [...seen],
        boundary: "visible isolated WebView, configured model ready and nontransparent canvas pixels; OS compositor presentation unmeasured" };
    },
    stop() { stopping = true; },
  };
}
