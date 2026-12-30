#!/usr/bin/env bash
# Agent-Venus on one Modal RTX PRO 6000: loads .env, sets the launch settings, then calls serve.sh. Override any of them from the caller (N=1 live/venus.sh).
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; source .env; set +a
export WHICH="${WHICH:-none}" GPU="${GPU:-RTX-PRO-6000}" N="${N:-1}" HOURS="${HOURS:-2}" IDLE="${IDLE:-5}" LIVE_MODEL=venus LIVE_ASR=0
export PATH="$PWD/.modal_venv/bin:$HOME/.rustup/toolchains/stable-aarch64-apple-darwin/bin:$PATH"
exec live/serve.sh "${1:-serve}"
