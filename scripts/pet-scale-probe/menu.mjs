// Controlled component replay inside the real Tauri WebView, not a physical DPI transition.
import { writeFile } from "node:fs/promises";
import { resolve } from "node:path";
import assert from "node:assert/strict";

export async function replayMenu({ evaluate, send, output }) {
  const rows = [];
  try {
    await evaluate(`(async () => {
      const {default:React}=await import('/node_modules/.vite/deps/react.js');
      const {default:{createRoot}}=await import('/node_modules/.vite/deps/react-dom_client.js');
      const {ActionBar}=await import('/src/pages/pet/ActionBar.tsx');
      const geometry=await import('/src/pet/accessoryLayout/geometry.ts');
      const metrics=await import('/src/pet/accessoryLayout/actionBarMetrics.ts');
      const settings=await import('/src/lib/settings/index.ts');
      const context=await window.__TAURI_INTERNALS__.invoke('get_pet_accessory_context');
      const host=document.createElement('div');host.dataset.menuReplay='';document.body.append(host);
      const root=createRoot(host), savedPage=settings.getSettingsSnapshot().petActionBarPage;
      const noop=()=>{};
      window.__menuReplay={root,host,settings,savedPage,context,clicks:0,
        render(dpr,monitorIndex,vertical){
          const monitor=context.monitors[monitorIndex];
          const physical={x:monitor.x+(vertical?30:monitor.width/2),y:monitor.y+monitor.height/2,w:80,h:100};
          const anchor=geometry.physicalToPetCss({x:physical.x,y:physical.y,width:physical.w,height:physical.h},context.origin,dpr);
          const display=geometry.selectAccessoryDisplay?.(anchor,context,dpr);
          const scale=display?.scale??1;
          const workArea=display?.workArea??geometry.selectAccessoryWorkArea(anchor,context,dpr);
          const spacing=metrics.readAccessorySpacing();
          const layout=geometry.computeAccessoryLayout({anchor,workArea,
            sizes:metrics.actionBarMetrics(16,spacing*scale),minimumSizes:metrics.actionBarMinimumMetrics(16,spacing*scale),
            bubble:null,minimumBubbleSize:{w:1,h:1},gap:spacing*scale*2});
          if(!layout)throw Error('No fixture layout');
          layout.actionBar.scale=scale;
          this.expected=layout;this.monitor=monitor;
          root.render(React.createElement(ActionBar,{
            accessoryLayout:layout,actionBarAnchor:anchor,viewport:{x:0,y:0,w:innerWidth,h:innerHeight},
            petAvatarSize:'normal',voiceCallActive:false,passthroughDisabled:false,memoryInspectorEnabled:false,
            onMouseEnter:noop,onMouseLeave:noop,onOpenChat:()=>this.clicks++,onOpenOnboarding:noop,
            onOpenScheduledTasks:noop,onOpenTodos:noop,onCollapseToEdge:noop,onRestoreNormal:noop,
            onOpenSettings:noop,onOpenFeedback:noop,onOpenIMConnect:noop,onStartVoiceCall:noop,
            onTogglePassthrough:noop,onOpenMemoryInspector:noop,onOpenLive2DDebugger:noop,
            onInjectShort:noop,onInjectLong:noop,onInjectReminder:noop,onClearDebugNotifications:noop
          }));
        }
      };
      return {monitors:context.monitors};
    })()`);
    const dimensions = await evaluate(`({width:innerWidth*devicePixelRatio,height:innerHeight*devicePixelRatio,count:__menuReplay.context.monitors.length})`);
    for (let round = 0; round < 3; round++) {
      for (const dpr of [1.25, 1.5]) {
        await send("Emulation.setDeviceMetricsOverride", { width: Math.round(dimensions.width / dpr), height: Math.round(dimensions.height / dpr), deviceScaleFactor: dpr, mobile: false });
        for (let monitor = 0; monitor < dimensions.count; monitor++) {
          for (const vertical of [false, true]) {
            await evaluate(`__menuReplay.render(${dpr},${monitor},${vertical})`);
            await new Promise(r => setTimeout(r, 180));
            const row = await evaluate(`(() => {
              const probe=__menuReplay,bar=probe.host.querySelector('[data-anchor-diagnostics="actionbar"]');
              if(!bar)throw Error('Menu did not mount');
              const rect=bar.getBoundingClientRect(),button=bar.querySelector('[data-pet-action="打开对话"]'),b=button.getBoundingClientRect();
              const hit=document.elementFromPoint(b.x+b.width/2,b.y+b.height/2)?.closest('button')===button;
              return {dpr:devicePixelRatio,monitorScale:probe.monitor.scaleMilli/1000,orientation:probe.expected.actionBar.orientation,
                rect:{x:rect.x,y:rect.y,w:rect.width,h:rect.height},expected:probe.expected.actionBar,hit,
                button:{x:b.x,y:b.y,w:b.width,h:b.height},stripCount:bar.querySelectorAll('[data-pet-action]').length};
            })()`);
            rows.push({ round, monitor, ...row });
            assert.ok(Math.abs(row.button.w * dpr - 32 * row.monitorScale) < 1, "Button must follow target monitor");
            assert.ok(Math.abs(row.rect.w - row.expected.width) < 1 && Math.abs(row.rect.h - row.expected.height) < 1, "DOM/layout geometry differs");
            assert.ok(row.hit, "Scaled button is not the topmost hit");
            for (const type of ["mousePressed", "mouseReleased"]) {
              await send("Input.dispatchMouseEvent", { type, button: "left", clickCount: 1, x: row.button.x + row.button.w / 2, y: row.button.y + row.button.h / 2 });
            }
            assert.equal(await evaluate("__menuReplay.clicks"), rows.length, "Real pointer click must reach fixture callback");
            await send("Input.dispatchMouseEvent", { type: "mouseMoved", x: row.button.x + row.button.w / 2, y: row.button.y + row.button.h / 2 });
            await new Promise(r => setTimeout(r, 650));
            const tooltip = await evaluate(`(() => {const t=document.querySelector('[data-hit="actionbar-tooltip"]');if(!t)return null;const r=t.getBoundingClientRect();return {x:r.x,y:r.y,w:r.width,h:r.height,fontSize:parseFloat(getComputedStyle(t).fontSize),boundary:__menuReplay.expected.tooltipBoundary};})()`);
            rows.at(-1).tooltip = tooltip;
            assert.ok(tooltip, "Tooltip did not open");
            assert.ok(Math.abs(tooltip.fontSize * dpr - 12 * row.monitorScale) < 0.2, "Tooltip must follow target monitor");
            assert.ok(tooltip.x >= tooltip.boundary.x - 1 && tooltip.y >= tooltip.boundary.y - 1 && tooltip.x + tooltip.w <= tooltip.boundary.x + tooltip.boundary.w + 1 && tooltip.y + tooltip.h <= tooltip.boundary.y + tooltip.boundary.h + 1, "Tooltip outside its lane");
            if (round === 0 && !vertical) {
              const shot = await send("Page.captureScreenshot", { format: "png", clip: { x: row.rect.x, y: Math.min(row.rect.y, tooltip.y), width: row.rect.w, height: Math.max(row.rect.y + row.rect.h, tooltip.y + tooltip.h) - Math.min(row.rect.y, tooltip.y), scale: 1 } });
              await writeFile(resolve(output, `menu-${monitor}-${dpr}.png`), Buffer.from(shot.data, "base64"));
            }
            await send("Input.dispatchMouseEvent", { type: "mouseMoved", x: 1, y: 1 });
          }
        }
      }
    }
  } finally {
    await send("Emulation.clearDeviceMetricsOverride");
    await evaluate(`(async()=>{const p=window.__menuReplay;if(p){p.root.unmount();await p.settings.setSetting('petActionBarPage',p.savedPage);delete window.__menuReplay;}document.querySelectorAll('[data-menu-replay]').forEach(e=>e.remove());})()`);
    await writeFile(resolve(output, "menu-replay.json"), JSON.stringify({ evidence: "Tauri WebView component fixture with CDP DPR emulation; not physical lock/unlock", rows }, null, 2));
  }
}
