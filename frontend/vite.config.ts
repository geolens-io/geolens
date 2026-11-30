import fs from 'fs'
import { defineConfig } from 'vitest/config'
import type { Plugin } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import path from 'path'

// Dev proxy settings stay server-side; no VITE_ prefix.
const apiProxyTarget =
  process.env.API_PROXY_TARGET ||
  'http://localhost:8000'

// Explicit tunnel/proxy hosts extend Vite's DNS-rebinding allowlist.
const allowedHosts = (process.env.FRONTEND_ALLOWED_HOSTS ?? '')
  .split(',')
  .map((h) => h.trim())
  .filter(Boolean)

// The issue-report flow uses the build-time version without a runtime fetch.
const appVersion = JSON.parse(
  fs.readFileSync(path.resolve(__dirname, 'package.json'), 'utf-8'),
).version as string

function resolveExistingPath(target: string): string[] {
  if (!fs.existsSync(target)) return []

  const resolved = fs.realpathSync.native(target)
  return resolved === target ? [target] : [target, resolved]
}

const fsAllow = Array.from(new Set([
  path.resolve(__dirname),
  ...resolveExistingPath(path.resolve(__dirname, 'node_modules')),
  ...resolveExistingPath(path.resolve(__dirname, '../node_modules')),
]))

function manualChunks(id: string) {
  if (id.includes('/src/i18n/locales/')) {
    if (id.includes('/locales/de/')) return 'i18n-de'
    if (id.includes('/locales/es/')) return 'i18n-es'
    if (id.includes('/locales/fr/')) return 'i18n-fr'
    if (id.includes('/locales/zh/')) return 'i18n-zh'
    return 'i18n-en'
  }

  if (!id.includes('node_modules')) {
    return undefined
  }

  if (
    id.includes('react-dom') ||
    id.includes('/react/') ||
    id.includes('react-router') ||
    id.includes('@tanstack/react-query') ||
    id.includes('zustand') ||
    id.includes('sonner') ||
    id.includes('i18next') ||
    id.includes('react-i18next')
  ) {
    return 'app-vendor'
  }
  if (id.includes('@radix-ui') || id.includes('radix-ui')) return 'ui-vendor'
  if (id.includes('lucide-react')) return 'icon-vendor'
  if (id.includes('maplibre-gl') || id.includes('@vis.gl/react-maplibre')) return 'map-vendor'
  if (id.includes('terra-draw')) return 'draw-vendor'
  if (id.includes('@dnd-kit')) return 'dnd-vendor'
  if (id.includes('react-colorful')) return 'color-vendor'

  return undefined
}

// Exported styles name these fonts, so another origin's map must be able to
// fetch them, and a range that isn't shipped must 404 rather than fall through
// to the SPA page, which MapLibre would parse as a glyph PBF. nginx does the
// same in production.
const fontsCors: Plugin = {
  name: 'geolens-fonts-cors',
  configureServer(server) {
    const fontsDir = path.join(server.config.publicDir, 'fonts')
    const mount = `${new URL(server.config.base, 'http://base.invalid').pathname.replace(/\/?$/, '/')}fonts/`
    server.middlewares.use(mount, (req, res, next) => {
      let file = ''
      try {
        file = path.join(fontsDir, decodeURIComponent((req.url ?? '').split('?')[0]))
      } catch {
        // A malformed escape names no file.
      }
      if (!file.startsWith(fontsDir + path.sep) || !fs.existsSync(file)) {
        res.statusCode = 404
        res.end()
        return
      }
      res.setHeader('Access-Control-Allow-Origin', '*')
      next()
    })
  },
}

const licenseJson = 'third-party-licenses.json'

interface LicenseEntry {
  name: string
  version: string
  identifier: string
  text?: string
}

// maplibre-gl publishes a dist that already contains its dependencies, so the
// bundler never sees them and build.license can't list them.
const prebundled = ['maplibre-gl']

function packageRoot(name: string, parent?: string): string {
  const nested = parent && path.resolve(__dirname, 'node_modules', parent, 'node_modules', name)
  return nested && fs.existsSync(nested) ? nested : path.resolve(__dirname, 'node_modules', name)
}

function shippedLicenseText(name: string, parent?: string): string {
  const root = packageRoot(name, parent)
  const file = fs.existsSync(root) && fs.readdirSync(root).find((f) => /^licen[cs]e/i.test(f))
  const source = file ? path.join(root, file) : path.resolve(__dirname, 'licenses', `${name}.txt`)
  return fs.existsSync(source) ? fs.readFileSync(source, 'utf-8').trim() : ''
}

// build.license lists only packages that JavaScript imports, and leaves the
// text empty when a package names its license file differently or ships none.
// This writes the served notices from its JSON, adds the packages index.css
// imports (fonts, Tailwind) and fills the gaps from the package or licenses/.
const thirdPartyLicenses: Plugin = {
  name: 'geolens-third-party-licenses',
  apply: 'build',
  writeBundle({ dir = 'dist' }) {
    const jsonPath = path.join(dir, licenseJson)
    const entries: LicenseEntry[] = JSON.parse(fs.readFileSync(jsonPath, 'utf-8'))
    fs.rmSync(jsonPath)
    const css = fs.readFileSync(path.resolve(__dirname, 'src/index.css'), 'utf-8')
    for (const [, name] of css.matchAll(/@import\s+['"]((?:@[^/'"]+\/)?[^./'"][^/'"]*)/g)) {
      const pkg = JSON.parse(
        fs.readFileSync(path.resolve(__dirname, 'node_modules', name, 'package.json'), 'utf-8'),
      )
      if (!entries.some((e) => e.name === name)) {
        entries.push({ name, version: pkg.version, identifier: pkg.license })
      }
    }
    for (const parent of prebundled) {
      const { dependencies = {} } = JSON.parse(
        fs.readFileSync(path.join(packageRoot(parent), 'package.json'), 'utf-8'),
      )
      for (const name of Object.keys(dependencies)) {
        if (entries.some((e) => e.name === name)) continue
        const pkg = JSON.parse(
          fs.readFileSync(path.join(packageRoot(name, parent), 'package.json'), 'utf-8'),
        )
        entries.push({
          name,
          version: pkg.version,
          identifier: pkg.license,
          text: shippedLicenseText(name, parent),
        })
      }
    }
    entries.sort((x, y) => x.name.localeCompare(y.name))
    const missing: string[] = []
    const sections = entries.map(({ name, version, identifier, text }) => {
      const notice = path.resolve(__dirname, 'licenses', `${name}.notice.txt`)
      const body = [
        text?.trim() || shippedLicenseText(name),
        fs.existsSync(notice) ? fs.readFileSync(notice, 'utf-8').trim() : '',
      ]
        .filter(Boolean)
        .join('\n\n')
      if (!body) missing.push(name)
      return `## ${name} - ${version} (${identifier})\n\n${body}\n`
    })
    if (missing.length) {
      throw new Error(`No license text for ${missing.join(', ')}; add frontend/licenses/<name>.txt`)
    }
    fs.writeFileSync(
      path.join(dir, 'third-party-licenses.txt'),
      `# Licenses\n\nThe app bundles dependencies which contain the following licenses:\n\n${sections.join('\n')}`,
    )
  },
}

// Vite's HTML plugin adds a stylesheet link for every CSS file the entry
// chunk (transitively) imports, and resolveDependencies cannot filter those,
// so map-vendor CSS would still download on first visit even with the JS
// preload removed above. Strip only that link from index.html; __vitePreload
// still loads the same CSS when a map chunk is actually imported.
const noMapVendorPreloadCss: Plugin = {
  name: 'geolens-no-map-vendor-preload-css',
  transformIndexHtml(html) {
    return html.replace(
      /[ \t]*<link[^>]+href="[^"]*map-vendor[^"]*\.css"[^>]*>\n?/g,
      '',
    )
  },
}

export default defineConfig({
  plugins: [react(), tailwindcss(), fontsCors, thirdPartyLicenses, noMapVendorPreloadCss],
  define: {
    __APP_VERSION__: JSON.stringify(appVersion),
  },
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  server: {
    port: 5173,
    host: true,
    // Only narrow the host allowlist when values are provided (tunnel/proxy
    // deployments); otherwise leave Vite's default behavior intact.
    ...(allowedHosts.length > 0 ? { allowedHosts } : {}),
    // Let the API handle CORS preflights; Vite would otherwise answer before
    // the proxy and prevent the API's allowed-origin policy from taking effect.
    cors: false,
    fs: {
      allow: fsAllow,
    },
    proxy: {
      '/health': {
        target: apiProxyTarget,
        changeOrigin: true,
      },
      '/api': {
        target: apiProxyTarget,
        changeOrigin: true,
        rewrite: (p) => p.replace(/^\/api/, ''),
        configure: (proxy) => {
          proxy.on('proxyReq', (proxyReq, req) => {
            if (req.headers.host) proxyReq.setHeader('X-Forwarded-Host', req.headers.host);
          });
          // Rewrite internal API redirects to the external host and preserve HTTPS.
          // Match both pathless and path-bearing URLs to avoid leaking api:8000.
          proxy.on('proxyRes', (proxyRes, req) => {
            const location = proxyRes.headers.location
            if (typeof location === 'string' && /^https?:\/\/api(:\d+)?(\/|$)/.test(location)) {
              const externalHost = req.headers.host || 'localhost:8080'
              const forwardedProto = req.headers['x-forwarded-proto']
              const protoCandidate = Array.isArray(forwardedProto)
                ? forwardedProto[0]
                : forwardedProto
              const scheme = protoCandidate === 'https' ? 'https' : 'http'
              proxyRes.headers.location = location.replace(
                /^https?:\/\/api(:\d+)?/,
                `${scheme}://${externalHost}`,
              )
            }
          });
          // An early API rejection can reset a streamed upload. The original status
          // is then unavailable; return an explained 502 instead of losing the
          // response. Production nginx buffers uploads and preserves that status.
          proxy.on('error', (err, _req, res) => {
            const code = (err as NodeJS.ErrnoException)?.code
            // For proxied WebSocket upgrades `res` is a raw Socket (no writeHead).
            if (res && 'writeHead' in res) {
              if (!res.headersSent) {
                res.writeHead(502, { 'Content-Type': 'application/json' })
                res.end(
                  JSON.stringify({
                    error: 'dev_proxy_upstream_reset',
                    detail:
                      'The API closed the connection before the request body ' +
                      'finished uploading (usually an early rejection of a large ' +
                      'body: size limit or auth). This streaming dev proxy cannot ' +
                      'recover the real status code; production buffers the body ' +
                      'and returns it directly.',
                  }),
                )
              }
            } else if (res && typeof res.destroy === 'function') {
              res.destroy()
            }
            console.warn(
              `[vite] /api proxy upstream error${code ? ` (${code})` : ''}: ${
                err?.message ?? String(err)
              }`,
            )
          });
        },
      },
      '/raster-tiles': {
        target: apiProxyTarget,
        changeOrigin: true,
        rewrite: (p) => {
          // /raster-tiles/{id}/tiles/{z}/{x}/{y}.png → /tiles/raster-proxy/{id}/{z}/{x}/{y}.png
          const m = p.match(/^\/raster-tiles\/([^/]+)\/tiles\/(.+)$/);
          return m ? `/tiles/raster-proxy/${m[1]}/${m[2]}` : p;
        },
      },
    },
  },
  build: {
    // MapLibre is isolated in map-vendor by manualChunks. Keep Vite's generic
    // warning above the current GIS engine chunk so build output only warns when
    // that explicit budget grows materially.
    chunkSizeWarningLimit: 1300,
    // Vite preloads the entry chunk's transitive dynamic imports in
    // index.html, which pulls map-vendor (and its CSS) onto every first
    // visit even though no map shows on the catalog home page — the map
    // surfaces are already dynamically imported and only mount when
    // opened. Keep map-vendor out of the HTML preload list so it
    // downloads only when a map is actually used; runtime __vitePreload
    // for real map navigation is untouched. The map-vendor stylesheet
    // link is stripped separately by noMapVendorPreloadCss below, since
    // resolveDependencies cannot filter stylesheet links.
    modulePreload: {
      resolveDependencies: (_filename, deps, { hostType }) =>
        hostType === 'html'
          ? deps.filter((dep) => !dep.includes('map-vendor'))
          : deps,
    },
    // Minification strips the license headers that MIT and BSD notices require.
    license: { fileName: licenseJson },
    rollupOptions: {
      output: {
        manualChunks,
      },
    },
  },
  test: {
    globals: true,
    environment: 'jsdom',
    // Most component tests can skip stylesheet processing. The map-palette
    // contract test imports index.css as source so it can verify OKLCH/WebGL
    // parity without Node-only fs globals in the frontend TypeScript project.
    css: { include: [/index\.css/] },
    include: ['src/**/*.{test,spec}.{ts,tsx}'],
    setupFiles: ['./src/test/setup.ts'],
    coverage: {
      provider: 'v8',
      reporter: ['text', 'lcov', 'html'],
      include: ['src/**/*.{ts,tsx}'],
      exclude: [
        'src/test/**',
        'src/**/*.d.ts',
        'src/main.tsx',
        'src/vite-env.d.ts',
        'src/components/ui/**',
      ],
      // Coverage thresholds ratchet upward as the suite grows.
      // Never lower one without a documented rationale in CHANGELOG.
      //
      // Measured 2026-10-08: statements 81.56 / branches 77.70 / functions
      // 75.95 / lines 83.63. Each threshold is floor(measured) minus 3 points,
      // so ordinary churn does not trip the gate but a real drop does.
      //
      // To ratchet: re-run `npm run test:coverage`, set each to
      // floor(measured) - 3, and update the measurement above in the same
      // commit.
      thresholds: {
        statements: 78,
        branches: 74,
        functions: 72,
        lines: 80,
      },
    },
  },
})
