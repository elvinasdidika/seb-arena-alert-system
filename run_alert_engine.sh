#!/bin/zsh
set -euo pipefail
cd "/Users/elvinas.didika/Desktop/Seb time checker"
exec .venv/bin/python alert_engine.py run --poll-seconds 180 --no-debug
