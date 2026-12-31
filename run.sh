#!/bin/sh
cd "$(dirname "$0")" || exit 1
python3 -c "import tkinter" 2>/dev/null || { echo "Install Tk first (Arch: sudo pacman -S tk)"; exit 1; }
[ -x venv/bin/python ] || python3 -m venv venv || exit 1
venv/bin/python -m pip install -q -r requirements.txt && exec venv/bin/python skinner.py
