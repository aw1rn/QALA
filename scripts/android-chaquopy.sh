#!/usr/bin/env bash
# Capacitor жасаған android/ жобасына Chaquopy (ендірілген CPython) қосады,
# python-server кодын, QalaKarta картадеректерін және Python серверін іске
# қосатын MainActivity-ді салады. CI-де `npx cap add android`-тан КЕЙІН шақырылады.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
AND="$ROOT/android"
PYSRC="$ROOT/python-server/python_app"

echo "== Chaquopy: android/build.gradle =="
python3 - "$AND/build.gradle" <<'PY'
import sys, re, pathlib
p = pathlib.Path(sys.argv[1]); s = p.read_text()
if "com.chaquo.python" not in s:
    s = s.replace("mavenCentral()", "mavenCentral()\n        maven { url 'https://chaquo.com/maven' }")
    s = re.sub(r"(classpath 'com\.android\.tools\.build:gradle:[^']+')",
               r"\1\n        classpath 'com.chaquo.python:gradle:15.0.1'", s, count=1)
    p.write_text(s)
print("ok")
PY

echo "== Chaquopy: android/app/build.gradle =="
python3 - "$AND/app/build.gradle" <<'PY'
import sys, pathlib
p = pathlib.Path(sys.argv[1]); s = p.read_text()
if "com.chaquo.python" not in s:
    s = s.replace("apply plugin: 'com.android.application'",
                  "apply plugin: 'com.android.application'\napply plugin: 'com.chaquo.python'", 1)
    anchor = "versionName \"1.0\""
    block = ("""versionName \"1.0\"
        ndk { abiFilters \"armeabi-v7a\", \"arm64-v8a\" }
        python {
            version \"3.11\"
            buildPython \"python3\"
        }""")
    s = s.replace(anchor, block, 1)
    p.write_text(s)
print("ok")
PY

echo "== Python модульдерін көшіру =="
mkdir -p "$AND/app/src/main/python"
cp "$PYSRC"/*.py "$AND/app/src/main/python/"
rm -f "$AND/app/src/main/python/mail_test.py" "$AND/app/src/main/python/import_osm.py" || true
cp "$PYSRC/pay_checkout.html" "$AND/app/src/main/python/" 2>/dev/null || true
cp "$ROOT/android-src/android_main.py" "$AND/app/src/main/python/android_main.py"

echo "== QalaKarta.zip ассеттерге =="
mkdir -p "$AND/app/src/main/assets/qala"
cp "$PYSRC/assets/QalaKarta.zip" "$AND/app/src/main/assets/qala/QalaKarta.zip"

echo "== MainActivity + Manifest (TV + Python іске қосу) =="
PKGDIR="$AND/app/src/main/java/kz/qala/app"
mkdir -p "$PKGDIR"
cp "$ROOT/android-src/MainActivity.java" "$PKGDIR/MainActivity.java"
cp "$ROOT/android-src/AndroidManifest.xml" "$AND/app/src/main/AndroidManifest.xml"

echo "== local.properties =="
echo "sdk.dir=${ANDROID_SDK_ROOT:-${ANDROID_HOME:-/usr/local/lib/android/sdk}}" > "$AND/local.properties"

echo "Chaquopy дайын."
