(function () {
  'use strict';
  if (window.__smartWatchLoaderInjected) return;
  window.__smartWatchLoaderInjected = true;
  var script = document.currentScript;
  var base = (script && script.src)
    ? script.src.replace(/\/[^/]*$/, '/')
    : 'http://127.0.0.1:18765/smart-watch/';
  var mod = document.createElement('script');
  mod.type = 'module';
  mod.src = base + 'lampa.mjs?v=' + Date.now();
  document.head.appendChild(mod);
})();
