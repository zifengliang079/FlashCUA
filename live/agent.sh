#!/usr/bin/env bash
# Run the live agent (live/agentd.py) in the background:  live/agent.sh start | stop | restart | status | log [-f]
# State is kept in ~/live: agentd.pid and agentd.log. Settings (LIVE_AGENT_URL, LIVE_AGENT_KEY, ...) come from the environment or the repository's .env.
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE="$HOME/live"; PIDFILE="$STATE/agentd.pid"; LOG="$STATE/agentd.log"
PY="${PYTHON:-python3}"

running() { [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; }
strays() { pgrep -f "live/agentd.py" | grep -vx "$(cat "$PIDFILE" 2>/dev/null || echo 0)" || true; }
setting() { [ -n "${!1:-}" ] || grep -qE "^(export )?$1=." "$ROOT/.env" 2>/dev/null; }

case "${1:-status}" in
  start)
    if running; then echo "already running (pid $(cat "$PIDFILE"))"; exit 0; fi
    if [ -n "$(strays)" ]; then echo "another agentd.py is running (pid $(strays | head -1)) that this script did not start; stop it first"; exit 1; fi
    for v in LIVE_AGENT_URL LIVE_AGENT_KEY; do setting "$v" || { echo "$v is not set (environment or $ROOT/.env)"; exit 1; }; done
    "$PY" -c 'import sys; sys.exit(sys.version_info < (3, 9))' || { echo "$PY is older than Python 3.9; set PYTHON=/path/to/python3"; exit 1; }
    mkdir -p "$STATE"; cd "$ROOT" || exit 1
    nohup "$PY" live/agentd.py >> "$LOG" 2>&1 &
    pid=$!; echo "$pid" > "$PIDFILE"
    [ -x /usr/bin/caffeinate ] && { nohup /usr/bin/caffeinate -d -w "$pid" >/dev/null 2>&1 & }      # no display sleep while it runs
    sleep 2
    if running; then echo "started (pid $pid); log: $LOG"; else echo "exited at once; last lines:"; tail -n 8 "$LOG"; rm -f "$PIDFILE"; exit 1; fi ;;
  stop)
    if ! running; then rm -f "$PIDFILE"; echo "not running"; exit 0; fi
    pid="$(cat "$PIDFILE")"; kill "$pid"
    for _ in 1 2 3 4 5 6 7 8 9 10; do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
    kill -0 "$pid" 2>/dev/null && kill -9 "$pid"
    rm -f "$PIDFILE"; echo "stopped" ;;
  restart) "$0" stop; "$0" start ;;
  status)
    if running; then
      pid="$(cat "$PIDFILE")"; echo "running: pid $pid, up $(ps -o etime= -p "$pid" | tr -d ' ')"
    else
      echo "not running"
    fi
    [ -n "$(strays)" ] && echo "note: another agentd.py (pid $(strays | head -1)) is running that this script did not start"
    for v in LIVE_AGENT_URL LIVE_AGENT_KEY; do setting "$v" && echo "$v: set" || echo "$v: MISSING"; done
    if [ -f "$LOG" ]; then echo "log ($LOG), last lines:"; tail -n 5 "$LOG" | sed 's/^/  /'; fi
    echo "(is it connected to the backend? ask /mac-status in Slack)" ;;
  log)
    [ -f "$LOG" ] || { echo "no log yet"; exit 0; }
    if [ "${2:-}" = "-f" ]; then tail -n 20 -f "$LOG"; else tail -n 40 "$LOG"; fi ;;
  *) echo "usage: live/agent.sh start | stop | restart | status | log [-f]"; exit 2 ;;
esac
