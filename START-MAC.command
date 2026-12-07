#!/bin/bash
cd "$(dirname "$0")" || exit 1
if command -v python3 >/dev/null 2>&1; then
    nohup python3 "$(pwd)/lockin_desktop.py" >/dev/null 2>&1 &
else
    osascript -e 'display dialog "Python 3 is required. Install it from python.org or run: xcode-select --install" buttons {"OK"}'
fi
