import { resolve } from "node:path";
import { expect, it } from "vitest";
import { createServer } from "vite";
import { chromium } from "playwright";

// Opt in on hosts with a local WebGL2-capable browser. No AF profile or service.
it.runIf(process.env.AF_PET_WEBGL === "1")("compares real Spine frames against the full viewport", async () => {
  const server = await createServer({
    configFile: false,
    resolve: { alias: { "@": resolve(process.cwd(), "src") } },
    esbuild: { jsx: "automatic" },
    optimizeDeps: { entries: ["scripts/pet-canvas-probe.mjs"] },
    server: { host: "127.0.0.1", port: 0, strictPort: false, hmr: false, open: false },
    plugins: [{
      name: "canvas-probe",
      configureServer(dev) {
        dev.middlewares.use("/pet-probe.html", (_req, res) => {
          res.setHeader("Content-Type", "text/html");
          res.end("<!doctype html><title>Canvas test</title><style>.fixed{position:fixed;inset:0}</style>");
        });
      },
    }],
  });
  try {
    await server.listen();
    const browser = await chromium.launch({ channel: process.env.AF_PET_BROWSER || undefined, headless: true });
    try {
      const page = await browser.newPage();
      await page.goto(server.resolvedUrls!.local[0] + "pet-probe.html");
      const allAnimations = process.env.AF_PET_ALL_ANIMATIONS === "1";
      const sampleFPS = process.env.AF_PET_DENSE_SWEEP === "1" ? 60 : 0;
      // The browser must perform the import, outside Vitest's SSR transforms.
      const result = await page.evaluate<{
        models: number; nonempty: number; cropped: number; hits: number;
        referencePixels: number; tilePixels: number; failures: unknown[];
      }>(
        `import("/scripts/pet-canvas-probe.mjs").then(m => m.comparePetCanvases({ steps: 9, sampleFPS: ${sampleFPS}, allAnimations: ${allAnimations} }))`,
      );
      process.stdout.write(JSON.stringify(result) + "\n");
      expect(result.models).toBeGreaterThanOrEqual(14);
      expect(result.nonempty).toBeGreaterThan(0);
      expect(result.cropped).toBeGreaterThan(0);
      expect(result.hits).toBeGreaterThan(0);
      expect(result.tilePixels).toBeLessThan(result.referencePixels);
      expect(result.failures).toEqual([]);
      const imported = await page.evaluate<{ nonempty: number; cropped: number; failures: unknown[] }>(
        'import("/scripts/pet-canvas-probe.mjs").then(m => m.checkImportedSpine())',
      );
      process.stdout.write(JSON.stringify(imported) + "\n");
      expect(imported.nonempty).toBeGreaterThan(0);
      expect(imported.cropped).toBeGreaterThan(0);
      expect(imported.failures).toEqual([]);
      const drag = await page.evaluate<{
        dragging: boolean[]; maxError: number; bitmapWidth: number; full: number;
      }>('import("/scripts/pet-canvas-probe.mjs").then(m => m.checkSpineDrag())');
      expect(drag.dragging).toEqual([true, false, true, false]);
      expect(drag.maxError).toBeLessThan(1);
      expect(drag.bitmapWidth).toBeLessThan(drag.full);
    } finally {
      await browser.close();
    }
  } finally {
    await server.close();
  }
}, 300_000);
