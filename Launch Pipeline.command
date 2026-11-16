#!/bin/zsh
cd -- "${0:A:h}" || exit 1

python_bin=.venv/bin/python
if [[ -x .venv_local/bin/python ]]; then
    python_bin=.venv_local/bin/python
fi
if [[ -x .venv_runtime/bin/python ]]; then
    python_bin=.venv_runtime/bin/python
fi
if [[ -x .venv_repair/bin/python ]]; then
    python_bin=.venv_repair/bin/python
    # Avoid old, offloaded bytecode in the source folders.
    export PYTHONPYCACHEPREFIX="$PWD/.venv_repair/pycache"
fi

if [[ ! -x "$python_bin" ]]; then
    print 'The Python environment is missing: .venv/bin/python'
    read '?Press Enter to close.'
    exit 1
fi

# Wait for the server before opening its page.
(
    for attempt in {1..180}; do
        if /usr/bin/curl --silent --fail http://127.0.0.1:5055/ >/dev/null; then
            /usr/bin/open http://127.0.0.1:5055/
            exit 0
        fi
        sleep 1
    done
) &
browser_waiter=$!
trap 'kill "$browser_waiter" 2>/dev/null' EXIT

print "Starting OIR Analyzer with $python_bin ..."
"$python_bin" app_pipeline.py
print '\nThe server stopped.'
read '?Press Enter to close.'
