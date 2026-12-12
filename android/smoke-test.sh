#!/usr/bin/env bash
# Installs the APK on an emulator, shares a Creative Commons video to it, and checks the app stays up.
set -eu
mkdir -p smoke
adb install -r VideoSaver.apk
adb logcat -c
adb shell am start -W -n app.videosaver/.MainActivity
sleep 15
adb exec-out screencap -p > smoke/1-home.png
adb shell "am start -W -a android.intent.action.SEND -t text/plain --es android.intent.extra.TEXT 'https://www.youtube.com/watch?v=aqz-KE-bpKQ' -n app.videosaver/.MainActivity"
sleep 90
adb exec-out screencap -p > smoke/2-shared-link.png
adb logcat -d > smoke/logcat.txt
if grep -qE "FATAL EXCEPTION|Uncaught" smoke/logcat.txt; then grep -A20 -E "FATAL EXCEPTION|Uncaught" smoke/logcat.txt | head -60; exit 1; fi
adb shell pidof app.videosaver
