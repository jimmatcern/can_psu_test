#!/usr/bin/env bash
# Run the live temperature page (lib/elmbpsu_web.py) in the background.
#
#   ./elmbpsu-web.sh start [elmbpsu-web options]    e.g. start --port 8000 --period 5
#   ./elmbpsu-web.sh stop
#   ./elmbpsu-web.sh restart [options]
#   ./elmbpsu-web.sh status
#   ./elmbpsu-web.sh log [-f]                       show (or follow) the server log
#
# Detached from the terminal (setsid + nohup), so it survives logging out. Needs
# no root. State lives in data/: elmbpsu-web.pid, elmbpsu-web.log; the CSV is
# data/temps-<time>.csv as usual (pass --csv to change). The options after
# "start" go straight to elmbpsu-web; "./elmbpsu-web.sh start --help" lists them.
set -u

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA="$DIR/data"
PIDFILE="$DATA/elmbpsu-web.pid"
LOGFILE="$DATA/elmbpsu-web.log"
SCRIPT="$DIR/lib/elmbpsu_web.py"
PY="$DIR/.venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"

# pid of the running server, or empty. The pidfile is only believed if that pid
# is really our script - a recycled pid must never be signalled.
running_pid() {
  local pid
  [ -f "$PIDFILE" ] || return 1
  pid="$(cat "$PIDFILE" 2>/dev/null)"
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  if [ -r "/proc/$pid/cmdline" ] && tr '\0' ' ' < "/proc/$pid/cmdline" | grep -q "elmbpsu_web.py"; then
    echo "$pid"
    return 0
  fi
  return 1
}

cmd_start() {
  local pid
  if pid="$(running_pid)"; then
    echo "already running, pid $pid"; cmd_status; return 0
  fi
  mkdir -p "$DATA"
  [ -f "$SCRIPT" ] || { echo "error: $SCRIPT not found" >&2; return 1; }
  # -u: unbuffered, so the log shows the startup lines at once
  PYTHONDONTWRITEBYTECODE=1 setsid nohup "$PY" -u "$SCRIPT" "$@" > "$LOGFILE" 2>&1 < /dev/null &
  pid=$!
  echo "$pid" > "$PIDFILE"
  # wait for "Ctrl-C to stop" (listening) or for the process to die (bad option, port taken...)
  for _ in $(seq 1 50); do
    if ! kill -0 "$pid" 2>/dev/null; then
      rm -f "$PIDFILE"
      echo "error: the server exited at startup:" >&2
      sed 's/^/    /' "$LOGFILE" >&2
      return 1
    fi
    grep -q "Ctrl-C to stop" "$LOGFILE" 2>/dev/null && break
    sleep 0.2
  done
  echo "started, pid $pid"
  cmd_status
}

cmd_stop() {
  local pid
  if ! pid="$(running_pid)"; then
    rm -f "$PIDFILE"
    echo "not running"; return 0
  fi
  kill -TERM "$pid" 2>/dev/null
  for _ in $(seq 1 100); do
    kill -0 "$pid" 2>/dev/null || { rm -f "$PIDFILE"; echo "stopped (pid $pid)"; return 0; }
    sleep 0.1
  done
  echo "pid $pid ignored SIGTERM for 10 s, sending SIGKILL" >&2
  kill -KILL "$pid" 2>/dev/null
  rm -f "$PIDFILE"
  echo "killed (pid $pid)"
}

cmd_status() {
  local pid
  if ! pid="$(running_pid)"; then
    echo "not running"; return 3
  fi
  echo "running, pid $pid"
  grep -E "^(page|CSV|OPC-UA) " "$LOGFILE" 2>/dev/null | sed 's/^/  /'
  return 0
}

cmd_log() {
  [ -f "$LOGFILE" ] || { echo "no log yet ($LOGFILE)"; return 1; }
  if [ "${1:-}" = "-f" ]; then tail -n 30 -f "$LOGFILE"; else cat "$LOGFILE"; fi
}

case "${1:-}" in
  start)   shift; cmd_start "$@" ;;
  stop)    cmd_stop ;;
  restart) shift; cmd_stop; cmd_start "$@" ;;
  status)  cmd_status ;;
  log)     shift; cmd_log "$@" ;;
  *) sed -n '2,13p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac
