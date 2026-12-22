#!/usr/bin/env node
'use strict';

const fs = require('node:fs');
const path = require('node:path');

const appDir = process.argv[2];
if (!appDir) {
  console.error('Usage: node lampa_win_patch.js <extracted_app_asar_dir>');
  process.exit(1);
}

// 1. Patch src/main.js
const mainPath = path.join(appDir, 'src', 'main.js');
let mainSrc = fs.readFileSync(mainPath, 'utf8');

const backendHelper = `
const __swPath = require("node:path");
const __swFs = require("node:fs");
const { spawn: __swSpawn, spawnSync: __swSpawnSync } = require("node:child_process");

let __smartWatchProc = null;

function startSmartWatchBackend() {
  if (__smartWatchProc) return;
  const backendDir = __swPath.join(process.resourcesPath, "smart-watch-backend");
  const servePy = __swPath.join(backendDir, "serve.py");
  if (!__swFs.existsSync(servePy)) return;
  const isWin = process.platform === "win32";
  const winPy = __swPath.join(backendDir, "bin", "python", "python.exe");
  const pythonBin = isWin
    ? (__swFs.existsSync(winPy) ? winPy : "python")
    : (__swFs.existsSync("/opt/homebrew/bin/python3") ? "/opt/homebrew/bin/python3" : "python3");
  const binDir = __swPath.join(backendDir, "bin");
  const pyDir = __swPath.join(binDir, "python");
  const sep = isWin ? ";" : ":";
  const extraPath = isWin ? (binDir + sep + pyDir) : "/opt/homebrew/bin:/usr/local/bin";
  const env = { ...process.env, PATH: extraPath + sep + (process.env.PATH || "") };
  __smartWatchProc = __swSpawn(pythonBin, [servePy, "18765"], {
    cwd: backendDir,
    env,
    stdio: "ignore",
    windowsHide: true,
  });
  __smartWatchProc.on("exit", () => { __smartWatchProc = null; });
}

function stopSmartWatchBackend() {
  if (!__smartWatchProc) return;
  const proc = __smartWatchProc;
  __smartWatchProc = null;
  if (process.platform === "win32" && proc.pid) {
    try {
      __swSpawnSync("taskkill", ["/PID", String(proc.pid), "/T", "/F"], { windowsHide: true, stdio: "ignore" });
    } catch {}
    return;
  }
  try { proc.kill("SIGTERM"); } catch {}
  setTimeout(() => { try { proc.kill("SIGKILL"); } catch {} }, 1200);
}
`;

if (!mainSrc.includes('startSmartWatchBackend')) {
  mainSrc = backendHelper + '\n' + mainSrc;

  // Hook into whenReady -> createWindow
  if (mainSrc.includes('createWindow();')) {
    mainSrc = mainSrc.replace('createWindow();', 'startSmartWatchBackend();\n  createWindow();');
  } else {
    throw new Error('Could not find createWindow(); in src/main.js');
  }

  // Hook into will-quit / before-quit / window-all-closed
  mainSrc += `
app.on("before-quit", () => { stopSmartWatchBackend(); });
app.on("will-quit", () => { stopSmartWatchBackend(); });
app.on("window-all-closed", () => { stopSmartWatchBackend(); });
`;
  fs.writeFileSync(mainPath, mainSrc, 'utf8');
  console.log('Patched src/main.js');
}

// 2. Patch src/plugin.js
const pluginPath = path.join(appDir, 'src', 'plugin.js');
let pluginSrc = fs.readFileSync(pluginPath, 'utf8');

const smartWatchLoader = `
  function loadSmartWatchPlugin(attempt) {
    if (window.__smartWatchLoaderInjected) return;
    attempt = attempt || 0;
    try {
      Lampa.Storage.set("parser_use", false);
      Lampa.Storage.set("torrents_use", false);
      Lampa.Storage.set("torrserver_url", "");
      Lampa.Storage.set("torrserver_use_link", "none");
      Lampa.Storage.set("source", "tmdb");
    } catch (e) {}
    var s = document.createElement("script");
    s.src = "http://127.0.0.1:18765/smart-watch/plugin.js?v=" + Date.now();
    s.onload = function () {
      window.__smartWatchLoaderInjected = true;
    };
    s.onerror = function () {
      s.remove();
      if (attempt < 35) setTimeout(function () { loadSmartWatchPlugin(attempt + 1); }, 400);
    };
    document.head.appendChild(s);
  }
`;

if (!pluginSrc.includes('loadSmartWatchPlugin')) {
  const initRe = /function\s+init\s*\(\s*\)\s*\{/;
  if (!initRe.test(pluginSrc)) {
    throw new Error('Could not find function init() in src/plugin.js');
  }
  pluginSrc = pluginSrc.replace(
    initRe,
    smartWatchLoader + '\n  function init() {\n    loadSmartWatchPlugin(0);'
  );
  fs.writeFileSync(pluginPath, pluginSrc, 'utf8');
  console.log('Patched src/plugin.js');
}
