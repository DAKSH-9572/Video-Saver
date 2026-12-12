#!/usr/bin/env bash
# Installs the APK on an emulator, shares links to it, taps Download and checks real files arrive.
set -eu
mkdir -p smoke
adb install -r VideoSaver.apk
adb logcat -c

share() { adb shell "am start -W -a android.intent.action.SEND -t text/plain --es android.intent.extra.TEXT '$1' -n app.videosaver/.MainActivity" >/dev/null; }
shot() { adb exec-out screencap -p > "smoke/$1.png"; }
tap() {  # tap the first button whose label starts like this
  adb shell uiautomator dump /sdcard/ui.xml >/dev/null 2>&1 || return 1
  adb pull /sdcard/ui.xml smoke/ui.xml >/dev/null 2>&1 || return 1
  local at; at=$(python3 - "$1" <<'PY'
import re, sys
import xml.etree.ElementTree as ET
for n in ET.parse("smoke/ui.xml").iter("node"):
    if (n.get("text") or n.get("content-desc") or "").strip().startswith(sys.argv[1]) and n.get("enabled") == "true" and n.get("class", "").endswith("Button"):
        a, b, c, d = map(int, re.findall(r"\d+", n.get("bounds")))
        if d > b: print((a + c) // 2, (b + d) // 2); break
PY
)
  [ -n "$at" ] && adb shell input tap $at
}
files() { adb shell 'ls -l /sdcard/Download/VideoSaver 2>/dev/null' | grep -cE '\.(mp4|webm|mkv|m4a|mp3)' || true; }
save() {  # name, link, quality (optional): returns 0 when one more file has been saved
  local before; before=$(files)
  share "$2"
  for i in $(seq 1 24); do sleep 5
    # The emulator updates Google Play services in the background, and Android then closes apps using it.
    adb shell pidof app.videosaver >/dev/null || { echo "$1: app was closed, sharing again"; share "$2"; continue; }
    if [ -n "${3:-}" ]; then tap "$3" || continue; sleep 2; fi; if tap "Download all ("; then break; fi; done
  shot "$1-found"
  for i in $(seq 1 24); do sleep 5; if [ "$(files)" -gt "$before" ]; then shot "$1-saved"; echo "$1: saved"; return 0; fi; done
  shot "$1-failed"; echo "$1: no file"; return 1
}

adb shell am start -W -n app.videosaver/.MainActivity
sleep 20; shot home
save plain 'https://test-videos.co.uk/vids/bigbuckbunny/mp4/h264/360/Big_Buck_Bunny_360_10s_1MB.mp4' && plain=ok || plain=bad
adb shell am force-stop app.videosaver
save mp3 'https://www.w3schools.com/html/mov_bbb.mp4' MP3 && mp3=ok || mp3=bad
adb shell am force-stop app.videosaver
# YouTube may refuse the test machine because it is in a data centre, so this one only warns.
save youtube 'https://www.youtube.com/watch?v=jNQXAC9IVRw' || echo "::warning::YouTube download did not finish on the test machine"
adb shell ls -l /sdcard/Download/VideoSaver || true
adb logcat -d > smoke/logcat.txt
echo "--- app log"; grep " VideoSaver: " smoke/logcat.txt | cut -c1-600 || true
echo "--- same video, plain yt-dlp on this machine"; pip install -q "yt-dlp[default]" && yt-dlp --js-runtimes node -O "%(title)s" "https://www.youtube.com/watch?v=jNQXAC9IVRw" || true
# Only our own app's crashes and page errors count; the emulator's other apps are noisy.
if grep -A2 "FATAL EXCEPTION" smoke/logcat.txt | grep "Process: app.videosaver" || grep -E "chromium: .*Uncaught.*appassets" smoke/logcat.txt; then grep -A20 "FATAL EXCEPTION" smoke/logcat.txt | head -60; exit 1; fi
[ "$plain" = ok ] && [ "$mp3" = ok ]
