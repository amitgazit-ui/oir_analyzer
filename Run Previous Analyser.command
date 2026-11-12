#!/bin/zsh
cd -- "${0:A:h}" || exit 1
export MPLCONFIGDIR="$PWD/recovery/stable_2026_07_28/matplotlib_cache"
mkdir -p "$MPLCONFIGDIR"
.venv_local/bin/python -u recovery/stable_2026_07_28/start_previous.py
print '\nThe analyser has stopped.'
read '?Press Enter to close.'
