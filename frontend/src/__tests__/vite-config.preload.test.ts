/**
 * Regression lock (PERF-07): the catalog home page must not download the
 * map-vendor chunk before any map shows.
 *
 * Why the entry chunk pulled it in: Vite inlines its __vitePreload helper
 * into the entry chunk, and that helper statically imports every lazy
 * chunk, so the entry transitively imported map-vendor and index.html
 * carried its preload links. The fix is one line in manualChunks: the
 * preload helper goes to app-vendor (already a static import of the
 * entry), so the entry no longer pulls map-vendor in. Filtering the
 * preload list or stripping the stylesheet link cannot fix this — the
 * helper would add the stylesheet back at runtime — so neither mechanism
 * exists in the config anymore.
 *
 * The config-function checks below lock that routing in place, but they
 * pass either way for a wrong fix, so the built-output checks are the
 * real proof: they run a production build and assert index.html carries
 * no map-vendor link, the entry chunk has no static import of
 * map-vendor, and the map code is still emitted and reachable from a map
 * chunk (a dataset page still loads it on demand).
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

describe("PERF-07: manualChunks routes the preload helper away from the entry", () => {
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

describe("PERF-07: built output carries no map-vendor on first visit", () => {
  let indexHtml: string;
  let entryFile: string;
  let entrySource: string;
  let assetFiles: string[];

  beforeAll(async () => {
    await build({ configFile: configPath, logLevel: "silent" });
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
