/**
 * The catalog home page must not download the map-vendor chunk before any map
 * shows.
 *
 * Left to the bundler, Vite's __vitePreload helper can land in map-vendor, and
 * the entry then imports map-vendor statically to reach it; manualChunks sends
 * the helper to app-vendor instead. Filtering the preload list or stripping the
 * stylesheet link doesn't help, since the helper adds the stylesheet back at
 * runtime. The config checks pass for a wrong fix too, so the built-output
 * checks are the proof: a production build's index.html has no map-vendor
 * link, its entry chunk has no static import of map-vendor, and a map chunk
 * still reaches it.
 */
import fs from "node:fs";
import path from "node:path";
import { describe, it, expect, beforeAll } from "vitest";
import { loadConfigFromFile, build } from "vite";
import type { UserConfig } from "vite";

const frontendDir = path.resolve(__dirname, "../..");
const configPath = path.join(frontendDir, "vite.config.ts");
const distDir = path.join(frontendDir, "dist");

let config: UserConfig;

beforeAll(async () => {
  const loaded = await loadConfigFromFile(
    { command: "build", mode: "production" },
    configPath,
  );
  if (!loaded) {
    throw new Error(`Could not load the Vite config from ${configPath}`);
  }
  config = loaded.config;
}, 60_000);

function manualChunks(id: string): string | undefined {
  const output = config.build?.rollupOptions?.output;
  const fn = Array.isArray(output) ? undefined : output?.manualChunks;
  if (typeof fn !== "function") {
    throw new Error("The Vite config has no rollupOptions.output.manualChunks");
  }
  return (fn as (id: string) => string | undefined)(id);
}

function pluginNames(): string[] {
  const plugins = ((config.plugins ?? []) as unknown[]).flat(
    Infinity,
  ) as unknown[];
  return plugins
    .filter(
      (plugin): plugin is { name: string } =>
        typeof plugin === "object" &&
        plugin !== null &&
        "name" in plugin &&
        typeof (plugin as { name: unknown }).name === "string",
    )
    .map((plugin) => plugin.name);
}

describe("manualChunks routes the preload helper away from the entry", () => {
  it("sends Vite's preload helper to app-vendor", () => {
    // The helper is a virtual module; this is the id Rollup sees.
    expect(manualChunks("\0vite/preload-helper.js")).toBe("app-vendor");
  });

  it("still isolates MapLibre in map-vendor", () => {
    expect(
      manualChunks(
        "/app/node_modules/maplibre-gl/dist/maplibre-gl.js",
      ),
    ).toBe("map-vendor");
    expect(
      manualChunks(
        "/app/node_modules/@vis.gl/react-maplibre/dist/index.js",
      ),
    ).toBe("map-vendor");
  });

  it("leaves the rest of the chunk routing unchanged", () => {
    expect(
      manualChunks("/app/node_modules/react-dom/index.js"),
    ).toBe("app-vendor");
    expect(
      manualChunks("/app/node_modules/lodash-es/lodash.js"),
    ).toBeUndefined();
  });

  it("does not filter the preload list or strip stylesheet links", () => {
    expect(config.build?.modulePreload).toBeUndefined();
    expect(pluginNames()).not.toContain("geolens-no-map-vendor-preload-css");
  });
});

describe("The built output carries no map-vendor on first visit", () => {
  let indexHtml: string;
  let entryFile: string;
  let entrySource: string;
  let assetFiles: string[];

  beforeAll(async () => {
    // Vitest runs with NODE_ENV=test, which Vite keeps, and would build a
    // development graph rather than what `npm run build` ships.
    const nodeEnv = process.env.NODE_ENV;
    process.env.NODE_ENV = "production";
    try {
      await build({ configFile: configPath, logLevel: "silent" });
    } finally {
      if (nodeEnv === undefined) delete process.env.NODE_ENV;
      else process.env.NODE_ENV = nodeEnv;
    }
    indexHtml = fs.readFileSync(path.join(distDir, "index.html"), "utf-8");
    const scriptMatch = indexHtml.match(
      /<script type="module"[^>]*src="\/assets\/(index-[^"]+\.js)"/,
    );
    if (!scriptMatch) {
      throw new Error("dist/index.html has no entry <script> tag");
    }
    entryFile = scriptMatch[1];
    entrySource = fs.readFileSync(
      path.join(distDir, "assets", entryFile),
      "utf-8",
    );
    assetFiles = fs.readdirSync(path.join(distDir, "assets"));
  }, 300_000);

  it("dist/index.html has no map-vendor link", () => {
    expect(indexHtml).not.toContain("map-vendor");
  });

  it("the entry chunk has no static import of map-vendor", () => {
    // Lazy routes still import map-vendor dynamically (import('./...')),
    // and the preload manifest lists its filename; only a static import
    // downloads it on first visit, so that is what this asserts.
    expect(entrySource).not.toMatch(/from\s*["']\.\/map-vendor[^"']*\.js["']/);
  });

  it("map-vendor is still emitted and reachable from a map chunk", () => {
    const mapVendorJs = assetFiles.find((f) => /^map-vendor-.*\.js$/.test(f));
    expect(mapVendorJs).toBeDefined();
    expect(assetFiles.some((f) => /^map-vendor-.*\.css$/.test(f))).toBe(true);
    const referrers = assetFiles
      .filter((f) => f !== entryFile && f !== mapVendorJs && f.endsWith(".js"))
      .filter((f) =>
        fs
          .readFileSync(path.join(distDir, "assets", f), "utf-8")
          .includes(mapVendorJs as string),
      );
    expect(referrers.length).toBeGreaterThan(0);
  });
});
