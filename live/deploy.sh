#!/usr/bin/env bash
# Deploy Live once so it can be woken without a Modal token (this step needs a working `modal token new`; afterwards nothing does).
#   live/deploy.sh            deploy the Qwen4 server (rt-live) and the wake endpoint (rt-live-wake)
# The settings are those of live/qwen4.sh (one RTX PRO 6000); LIVE_MODEL=venus live/deploy.sh deploys Agent-Venus instead of Qwen4; override any of them from the caller. Wake it with live/wake.py.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"; L="$ROOT/live"
source "$ROOT/tools/env.sh"
export WHICH="${WHICH:-none}" GPU="${GPU:-RTX-PRO-6000}" LIVE_MODEL="${LIVE_MODEL:-qwen4}" LIVE_ASR="${LIVE_ASR:-0}" LIVE_QWEN_PROCESSOR="${LIVE_QWEN_PROCESSOR:-/models/processor}"
"$L/net/build.sh" -q
if ! "$MODAL" secret list | grep -q 'rt-live-wake'; then
  token=$("$PY" -c 'import secrets; print(secrets.token_urlsafe(32))')
  "$MODAL" secret create rt-live-wake "WAKE_TOKEN=$token" >/dev/null
  echo "Created the secret rt-live-wake. Keep this wake token (it is not stored anywhere else you can read it): $token"
fi
"$MODAL" deploy "$L/modal_live.py"
"$MODAL" deploy "$L/modal_wake.py"
echo "Wake it with: LIVE_WAKE_URL=<the rt-live-wake URL printed above> LIVE_WAKE_TOKEN=<token> python live/wake.py wake"
