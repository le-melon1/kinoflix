#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WORK_DIR="${WORK_DIR:-/tmp/lampa-win-build}"
DL_DIR="$WORK_DIR/dl"
STAGE_DIR="$WORK_DIR/stage"
ASAR_DIR="$WORK_DIR/app_asar"
OUT_DIR="${OUT_DIR:-$HOME/Downloads/Lampa-SmartWatch-Win}"
OUT_EXE="$OUT_DIR/Lampa-SmartWatch-Windows-x64.exe"

mkdir -p "$DL_DIR" "$OUT_DIR"

# 1. Ensure downloads exist
[ -f "$DL_DIR/lampa-setup.exe" ] || curl -fL --retry 3 -o "$DL_DIR/lampa-setup.exe" "https://github.com/Kolovatoff/lampa-desktop/releases/download/v1.9.0/lampa-1.9.0-x64-setup.exe"
[ -f "$DL_DIR/python-embed.zip" ] || curl -fL --retry 3 -o "$DL_DIR/python-embed.zip" "https://www.python.org/ftp/python/3.12.8/python-3.12.8-embed-amd64.zip"
[ -f "$DL_DIR/TorrServer.exe" ] || curl -fL --retry 3 -o "$DL_DIR/TorrServer.exe" "https://github.com/YouROK/TorrServer/releases/latest/download/TorrServer-windows-amd64.exe"
[ -f "$DL_DIR/yt-dlp.exe" ] || curl -fL --retry 3 -o "$DL_DIR/yt-dlp.exe" "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe"
[ -f "$DL_DIR/ffmpeg.zip" ] || curl -fL --retry 3 -o "$DL_DIR/ffmpeg.zip" "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
[ -f "$DL_DIR/lzma-sdk.7z" ] || curl -fL --retry 3 -o "$DL_DIR/lzma-sdk.7z" "https://www.7-zip.org/a/lzma2600.7z"

# 2. Extract Lampa Windows x64 Electron app from NSIS installer
rm -rf "$STAGE_DIR" "$ASAR_DIR" "$WORK_DIR/nsis_extract" "$WORK_DIR/ffmpeg_extract"
mkdir -p "$STAGE_DIR" "$WORK_DIR/nsis_extract" "$WORK_DIR/ffmpeg_extract"

7zz x -y "-o$WORK_DIR/nsis_extract" "$DL_DIR/lampa-setup.exe" >/dev/null
APP_7Z="$(find "$WORK_DIR/nsis_extract" -name 'app-64.7z' | head -n 1)"
if [ -z "$APP_7Z" ]; then
  echo "ERROR: app-64.7z not found inside lampa-setup.exe" >&2
  exit 1
fi
7zz x -y "-o$STAGE_DIR" "$APP_7Z" >/dev/null

# 3. Extract, patch, and repack resources/app.asar
npx --yes @electron/asar extract "$STAGE_DIR/resources/app.asar" "$ASAR_DIR"
node "$SCRIPT_DIR/lampa_win_patch.js" "$ASAR_DIR"
npx --yes @electron/asar pack "$ASAR_DIR" "$STAGE_DIR/resources/app.asar"

# 4. Embed smart-watch-backend + portable Windows binaries
BACKEND_DIR="$STAGE_DIR/resources/smart-watch-backend"
mkdir -p "$BACKEND_DIR/localapp/smart-watch" "$BACKEND_DIR/bin/python"

python3 -m py_compile "$SCRIPT_DIR/serve.py" "$SCRIPT_DIR/adapters.py" "$SCRIPT_DIR/torr_hls.py"
node --check "$SCRIPT_DIR/localapp/smart-watch/lampa.mjs" "$SCRIPT_DIR/localapp/smart-watch/sources.mjs" "$SCRIPT_DIR/localapp/smart-watch/quality.mjs"

cp "$SCRIPT_DIR/serve.py" "$SCRIPT_DIR/adapters.py" "$SCRIPT_DIR/torr_hls.py" "$BACKEND_DIR/"
cp "$SCRIPT_DIR/localapp/smart-watch/lampa.mjs" \
   "$SCRIPT_DIR/localapp/smart-watch/sources.mjs" \
   "$SCRIPT_DIR/localapp/smart-watch/quality.mjs" \
   "$SCRIPT_DIR/localapp/smart-watch/player.css" \
   "$SCRIPT_DIR/localapp/smart-watch/plugin.js" \
   "$SCRIPT_DIR/localapp/smart-watch/providers.json" \
   "$BACKEND_DIR/localapp/smart-watch/"

# Portable Python 3.12 (ensure smart-watch-backend root is on sys.path)
7zz x -y "-o$BACKEND_DIR/bin/python" "$DL_DIR/python-embed.zip" >/dev/null
PTH_FILE="$(find "$BACKEND_DIR/bin/python" -name 'python*._pth' | head -n 1)"
if [ -n "$PTH_FILE" ]; then
  printf "\n.\n..\n../..\n" >> "$PTH_FILE"
fi

# TorrServer.exe + yt-dlp.exe
cp "$DL_DIR/TorrServer.exe" "$BACKEND_DIR/bin/TorrServer.exe"
cp "$DL_DIR/yt-dlp.exe" "$BACKEND_DIR/bin/yt-dlp.exe"

# ffmpeg.exe + ffprobe.exe
7zz x -y "-o$WORK_DIR/ffmpeg_extract" "$DL_DIR/ffmpeg.zip" >/dev/null
FFMPEG_BIN="$(find "$WORK_DIR/ffmpeg_extract" -name 'ffmpeg.exe' | head -n 1)"
FFPROBE_BIN="$(find "$WORK_DIR/ffmpeg_extract" -name 'ffprobe.exe' | head -n 1)"
cp "$FFMPEG_BIN" "$BACKEND_DIR/bin/ffmpeg.exe"
cp "$FFPROBE_BIN" "$BACKEND_DIR/bin/ffprobe.exe"

# 5. Add silent Windows installer/launcher script (no console windows, no admin required)
cat > "$STAGE_DIR/install.vbs" <<'VBS'
Option Explicit
Dim sh, fso, srcDir, dstDir, lnk, desktopDir, startMenuDir
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

srcDir = fso.GetParentFolderName(WScript.ScriptFullName)
dstDir = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\Lampa-SmartWatch"

' Close previous instances cleanly if updating
sh.Run "taskkill /IM Lampa.exe /F", 0, True
sh.Run "taskkill /IM TorrServer.exe /F", 0, True
WScript.Sleep 400

If Not fso.FolderExists(dstDir) Then
  fso.CreateFolder dstDir
End If

' Mirror extracted app into %LOCALAPPDATA%\Lampa-SmartWatch silently
sh.Run "robocopy """ & srcDir & """ """ & dstDir & """ /E /NFL /NDL /NJH /NJS /NP /R:2 /W:1 /XF install.vbs", 0, True

' Create Desktop and Start Menu shortcuts
desktopDir = sh.SpecialFolders("Desktop")
Set lnk = sh.CreateShortcut(desktopDir & "\Lampa.lnk")
lnk.TargetPath = dstDir & "\Lampa.exe"
lnk.WorkingDirectory = dstDir
lnk.IconLocation = dstDir & "\Lampa.exe,0"
lnk.Description = "Lampa Smart-Watch"
lnk.Save

startMenuDir = sh.SpecialFolders("Programs")
Set lnk = sh.CreateShortcut(startMenuDir & "\Lampa.lnk")
lnk.TargetPath = dstDir & "\Lampa.exe"
lnk.WorkingDirectory = dstDir
lnk.IconLocation = dstDir & "\Lampa.exe,0"
lnk.Description = "Lampa Smart-Watch"
lnk.Save

' Launch Lampa immediately
sh.Run """" & dstDir & "\Lampa.exe""", 1, False
VBS

# 6. Build single-file self-extracting Windows .exe using official 7-Zip 7zSD.sfx
rm -rf "$WORK_DIR/sfx_bin" "$WORK_DIR/payload.7z" "$WORK_DIR/config.txt"
mkdir -p "$WORK_DIR/sfx_bin"
7zz e -y "-o$WORK_DIR/sfx_bin" "$DL_DIR/lzma-sdk.7z" "bin/7zSD.sfx" >/dev/null

cat > "$WORK_DIR/config.txt" <<'CFG'
;!@Install@!UTF-8!
Title="Lampa Smart-Watch"
ExecuteFile="wscript.exe"
ExecuteParameters="//B //Nologo install.vbs"
;!@InstallEnd@!
CFG

(cd "$STAGE_DIR" && 7zz a -t7z -mx=5 -mmt=on "$WORK_DIR/payload.7z" . >/dev/null)

rm -f "$OUT_DIR"/*
cat "$WORK_DIR/sfx_bin/7zSD.sfx" "$WORK_DIR/config.txt" "$WORK_DIR/payload.7z" > "$OUT_EXE"

file "$OUT_EXE"
7zz t "$OUT_EXE" >/dev/null && echo "SFX INTEGRITY OK"
ls -lh "$OUT_EXE"
