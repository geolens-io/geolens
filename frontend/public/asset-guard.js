// If the shell is stale (heuristically cached before it was served no-cache,
// or a tab left open across a deploy), its hashed /assets/ script/CSS 404 and the app
// renders blank/unstyled with no recovery. Reload once so the no-cache shell
// revalidates to the current build. External file, not inline — the page
// ships a strict script-src 'self' CSP. The startup marker, latch keys and
// window are shared with src/lib/stale-asset-reload.ts for lazy assets.
(function () {
  var startupKey = 'geolens-startup-asset-reload';
  var latchKey = 'geolens-asset-reload-at';

  // The entry module depends on the English bundle, so even i18next can be
  // unavailable. These labels mirror common.errors.loadFailed and actions.retry.
  function offerRetry() {
    var placeholder = document.querySelector('#root > #no-script');
    if (!placeholder) return;
    var labels = {
      en: ['Failed to load', 'Try again'],
      de: ['Laden fehlgeschlagen', 'Erneut versuchen'],
      es: ['Error al cargar', 'Reintentar'],
      fr: ['Échec du chargement', 'Réessayer'],
      zh: ['加载失败', '重试'],
    };
    var text = labels[document.documentElement.lang] || labels.en;
    var message = document.createElement('p');
    message.setAttribute('role', 'alert');
    message.textContent = text[0];
    var retry = document.createElement('button');
    retry.type = 'button';
    retry.textContent = text[1];
    retry.addEventListener('click', function () {
      try {
        sessionStorage.removeItem(startupKey);
        sessionStorage.removeItem(latchKey);
      } catch (err) {}
      window.location.reload();
    });
    placeholder.replaceWith(message, retry);
  }

  window.addEventListener(
    'error',
    function (e) {
      var el = e.target;
      if (!el || !el.tagName) return;
      var tag = el.tagName;
      if (tag !== 'SCRIPT' && tag !== 'LINK') return;
      var url = el.src || el.href || '';
      if (url.indexOf('/assets/') === -1) return;
      if (tag === 'SCRIPT') {
        if (document.readyState === 'loading') {
          document.addEventListener('DOMContentLoaded', offerRetry, { once: true });
        } else {
          offerRetry();
        }
      }
      // The reload has to stay INSIDE the try. sessionStorage throws in a
      // storage-denied context (a sandboxed iframe without allow-same-origin has
      // an opaque origin, so reading the property raises SecurityError).
      // Reloading from the catch would run unlatched and loop at ~1000 req/s.
      // No latch, no reload.
      try {
        var root = document.documentElement;
        if (root.dataset.assetRecovery !== 'ready' && sessionStorage.getItem(startupKey)) return;
        var last = Number(sessionStorage.getItem(latchKey) || 0);
        if (Date.now() - last < 30000) return;
        sessionStorage.setItem(latchKey, String(Date.now()));
        sessionStorage.setItem(startupKey, '1');
        root.dataset.assetRecovery = 'reloading';
        window.location.reload();
      } catch (err) {}
    },
    true
  );
})();
