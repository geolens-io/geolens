/**
 * Regression lock: the catalog home page must not download the map-vendor
 * chunk before any map shows. Vite preloads the entry chunk's transitive
 * dynamic imports in index.html, so the config excludes map-vendor from the
 * HTML preload list and strips its stylesheet link; map code still loads on
 * demand when a map surface mounts. These checks load the real config and
 * invoke its resolveDependencies and HTML hook, so a filter that keeps the
 * wrong dependencies fails them instead of passing on source text. A
 * production build is the real proof that index.html carries no
 * map-vendor preload.
 */
import path from "node:path";
import { describe, it, expect, beforeAll } from "vitest";
import { loadConfigFromFile } from "vite";
import type { Plugin, UserConfig } from "vite";

const configPath = path.resolve(__dirname, "../../vite.config.ts");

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
});

function resolveDependencies(
  deps: string[],
  hostType: "html" | "js",
): string[] {
  const modulePreload = config.build?.modulePreload;
  const resolve =
    modulePreload && typeof modulePreload === "object"
      ? modulePreload.resolveDependencies
      : undefined;
  if (!resolve) {
    throw new Error(
      "The Vite config has no build.modulePreload.resolveDependencies",
    );
  }
  return resolve("index.html", deps, { hostId: "index.html", hostType });
}

function findPlugin(name: string): Plugin | undefined {
  // Plugins may nest (react() returns an array) and may be falsy; flatten
  // as plain values first so the typed PluginOption union does not make
  // flat() recurse the type.
  const plugins = ((config.plugins ?? []) as unknown[]).flat(
    Infinity,
  ) as unknown[];
  return plugins.find(
    (plugin): plugin is Plugin =>
      typeof plugin === "object" &&
      plugin !== null &&
      "name" in plugin &&
      (plugin as Plugin).name === name,
  );
}

function transformIndexHtml(html: string): string {
  const plugin = findPlugin("geolens-no-map-vendor-preload-css");
  if (!plugin) {
    throw new Error(
      "The stylesheet-strip plugin is not registered in the Vite config",
    );
  }
  const hook = plugin.transformIndexHtml;
  const handler = typeof hook === "function" ? hook : hook?.handler;
  if (!handler) {
    throw new Error(
      "The stylesheet-strip plugin has no transformIndexHtml hook",
    );
  }
  const result = (handler as (html: string) => string | { html: string }).call(
    plugin,
    html,
  );
  return typeof result === "string" ? result : result.html;
}

describe("PERF-07: map-vendor is not preloaded on first visit", () => {
  it("resolveDependencies drops map-vendor deps from the HTML preload list", () => {
    const deps = [
      "/assets/index-abc123.js",
      "/assets/map-vendor-def456.js",
      "/assets/draw-vendor-ghi789.js",
    ];
    expect(resolveDependencies(deps, "html")).toEqual([
      "/assets/index-abc123.js",
      "/assets/draw-vendor-ghi789.js",
    ]);
  });

  it("resolveDependencies keeps map-vendor deps for runtime preloads", () => {
    const deps = ["/assets/index-abc123.js", "/assets/map-vendor-def456.js"];
    expect(resolveDependencies(deps, "js")).toEqual(deps);
  });

  it("registers the stylesheet-strip plugin in the plugin list", () => {
    expect(findPlugin("geolens-no-map-vendor-preload-css")).toBeDefined();
  });

  it("transformIndexHtml strips only the map-vendor stylesheet link", () => {
    const html = [
      '<link rel="stylesheet" crossorigin href="/assets/index-abc123.css">',
      '<link rel="stylesheet" crossorigin href="/assets/map-vendor-def456.css">',
      '<link rel="modulepreload" crossorigin href="/assets/map-vendor-def456.js">',
    ].join("\n");
    const result = transformIndexHtml(html);
    expect(result).not.toContain("map-vendor-def456.css");
    expect(result).toContain("/assets/index-abc123.css");
    expect(result).toContain("/assets/map-vendor-def456.js");
  });

  it("transformIndexHtml leaves HTML without a map-vendor stylesheet link unchanged", () => {
    const html =
      '<link rel="stylesheet" crossorigin href="/assets/index-abc123.css">\n' +
      '<link rel="modulepreload" crossorigin href="/assets/map-vendor-def456.js">';
    expect(transformIndexHtml(html)).toBe(html);
  });
});
