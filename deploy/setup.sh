#!/usr/bin/env bash
# Install or update Homeboard on the server (the same box as smallweb). Run as root; safe to re-run.
#   * code in /opt/homeboard, its own system user, data (GTFS cache) in /opt/homeboard/data
#   * gunicorn on 127.0.0.1:8001, published on the tailnet at https://<server>.<tailnet>.ts.net:8001
#   * settings in /etc/homeboard/env (STM_API_KEY etc.), never overwritten
# Optional: SRC=/path/to/code (autodeploy sets it); otherwise the public repo is cloned.
set -euo pipefail
REPO="${REPO:-https://github.com/RanbirSinghLive/homeboard.git}"
APP=/opt/homeboard
PORT=8001
say() { printf '\n==> %s\n' "$*"; }

say "Packages"
command -v python3 >/dev/null && python3 -c 'import venv' 2>/dev/null || {
  export DEBIAN_FRONTEND=noninteractive; apt-get update -qq; apt-get install -y -qq python3 python3-venv rsync git >/dev/null; }

say "Code in $APP"
id homeboard >/dev/null 2>&1 || useradd --system --home "$APP" --shell /usr/sbin/nologin homeboard
mkdir -p "$APP/data"
if [ -z "${SRC:-}" ]; then
  SRC=$(mktemp -d); trap 'rm -rf "$SRC"' EXIT
  git clone -q --depth 1 "$REPO" "$SRC"
fi
rsync -a --delete --exclude '/data/' --exclude '/.venv/' --exclude '/.git/' --exclude '/config.yaml' "$SRC/" "$APP/"
chown -R homeboard: "$APP"
[ -x "$APP/.venv/bin/python" ] || sudo -u homeboard python3 -m venv "$APP/.venv"
sudo -u homeboard "$APP/.venv/bin/pip" install -q --upgrade pip
sudo -u homeboard "$APP/.venv/bin/pip" install -q -r "$APP/requirements.txt"

say "Settings (/etc/homeboard/env, kept between deploys)"
install -d -m 750 -o root -g homeboard /etc/homeboard
if [ ! -f /etc/homeboard/env ]; then
  cat > /etc/homeboard/env <<'ENV'
# Homeboard settings. After editing: systemctl restart homeboard
# STM key from https://portail.developpeurs.stm.info/apihub
STM_API_KEY=
# STM_REALTIME=off   # skip STM's live API (e.g. if it's unreachable from this server) and use the timetable
# Optional overrides (defaults shown):
# STOP_IDS=52886,52887
# LATITUDE=45.4836
# LONGITUDE=-73.5590
# Home first, work last:
# BIXI_STATION_IDS=486,889
# Google Calendar secret iCal address(es), comma separated:
# GCAL_ICS_URLS=
ENV
fi
chmod 640 /etc/homeboard/env && chown root:homeboard /etc/homeboard/env

say "Service on 127.0.0.1:$PORT"
install -m 644 "$APP/deploy/homeboard.service" /etc/systemd/system/homeboard.service
systemctl daemon-reload
systemctl enable homeboard.service >/dev/null
systemctl restart homeboard.service

if command -v tailscale >/dev/null && tailscale status >/dev/null 2>&1; then
  say "Publishing on the tailnet (port $PORT)"
  tailscale serve --bg --https=$PORT http://127.0.0.1:$PORT >/dev/null
  NAME=$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')
  URL="https://$NAME:$PORT"
else
  URL="http://127.0.0.1:$PORT (Tailscale not running: not published)"
fi

for i in 1 2 3 4 5 6 7 8 9 10; do
  curl -fs "http://127.0.0.1:$PORT/api/health" >/dev/null && break; sleep 1
done
if curl -fs "http://127.0.0.1:$PORT/api/health" >/dev/null; then status=running; else status="NOT answering (journalctl -u homeboard -n 50)"; exit_code=1; fi
grep -q '^STM_API_KEY=.\+' /etc/homeboard/env || echo "!! STM_API_KEY is empty in /etc/homeboard/env: transit will say so until you add it."
echo "Homeboard is $status at $URL"
exit "${exit_code:-0}"
