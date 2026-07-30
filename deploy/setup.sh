#!/usr/bin/env bash
# setup.sh — provision a fresh Ubuntu/Debian server for the paper run.
#
# Run this ON THE SERVER, after you have created the VM yourself and can ssh
# into it. It does not touch any cloud account or credentials.
#
#   curl -fsSL <your repo>/deploy/setup.sh -o setup.sh && bash setup.sh
# or just copy this file across and: bash setup.sh
#
# Safe to re-run.

set -euo pipefail

# Which account to run as.
#
# Defaulting blindly to `bot` was wrong once a run existed: this host installed
# as `ubuntu`, so re-running would have built a SECOND install under /home/bot
# with its own empty database, started a second trader against it, and left the
# dashboard reading the old one. Two bots, two databases, one silently forked
# experiment. So: adopt whatever is already installed, then the invoking user,
# and only fall back to `bot` on a genuinely fresh host.
UNIT=/etc/systemd/system/bettingbot.service
if [ -n "${BOT_USER:-}" ]; then
  :                                            # explicit override wins
elif [ -f "${UNIT}" ] && grep -q '^User=' "${UNIT}"; then
  BOT_USER=$(sed -n 's/^User=//p' "${UNIT}" | head -1)
  echo "==> Adopting the account this host already runs as: ${BOT_USER}"
elif [ -f "${HOME}/BettingBot/main.py" ]; then
  BOT_USER=$(id -un)
  echo "==> Found an install in ${HOME}/BettingBot, using ${BOT_USER}"
else
  BOT_USER=bot
fi
BOT_HOME=$(getent passwd "${BOT_USER}" 2>/dev/null | cut -d: -f6)
BOT_HOME="${BOT_HOME:-/home/${BOT_USER}}"
APP_DIR="${BOT_HOME}/BettingBot"

# Never let a re-run walk away from a database that has a run in it.
for other in /home/*/BettingBot/paper_trading.db; do
  [ -e "${other}" ] || continue
  if [ "${other}" != "${APP_DIR}/paper_trading.db" ]; then
    cat >&2 <<EOF

  ! A paper-trading database already exists at:
        ${other}
    but this run would install to ${APP_DIR}.

    Continuing would start a second bot on a second, empty database while
    that one keeps its history. Either re-run as the right account:

        BOT_USER=$(basename "$(dirname "$(dirname "${other}")")") bash \$0

    or set FORCE_NEW_INSTALL=1 if a separate install really is intended.

EOF
    [ "${FORCE_NEW_INSTALL:-0}" = "1" ] || exit 1
  fi
done

echo "==> Installing system packages"
# Oracle Cloud defaults to Oracle Linux (dnf); Ubuntu/Debian images use apt.
if command -v apt-get >/dev/null 2>&1; then
  sudo apt-get update -y
  sudo apt-get install -y python3 python3-venv python3-pip rsync
elif command -v dnf >/dev/null 2>&1; then
  sudo dnf install -y python3 python3-pip rsync   # venv ships inside python3
elif command -v yum >/dev/null 2>&1; then
  sudo yum install -y python3 python3-pip rsync
else
  echo "! No supported package manager found (apt/dnf/yum)." >&2
  exit 1
fi

PYV=$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')
echo "    python3 is ${PYV}"
if [ "$(printf '%s\n3.10\n' "${PYV}" | sort -V | head -1)" != "3.10" ]; then
  echo "! Python 3.10+ is required (found ${PYV})." >&2
  echo "  On Oracle Linux 8: sudo dnf install -y python3.11 && use python3.11" >&2
  exit 1
fi

echo "==> Ensuring user '${BOT_USER}' exists"
if ! id -u "${BOT_USER}" >/dev/null 2>&1; then
  sudo useradd -m -s /bin/bash "${BOT_USER}"
fi

echo "==> Creating ${APP_DIR}"
sudo -u "${BOT_USER}" mkdir -p "${APP_DIR}"

# On GCP the files usually land in the login user's home, not /home/bot.
# Move them across rather than making the user re-upload.
if [ ! -f "${APP_DIR}/main.py" ]; then
  for candidate in "${HOME}/BettingBot" /home/*/BettingBot; do
    if [ -f "${candidate}/main.py" ] && [ "${candidate}" != "${APP_DIR}" ]; then
      echo "==> Found app files in ${candidate}, moving to ${APP_DIR}"
      sudo rsync -a "${candidate}/" "${APP_DIR}/"
      sudo chown -R "${BOT_USER}:${BOT_USER}" "${APP_DIR}"
      break
    fi
  done
fi

if [ ! -f "${APP_DIR}/main.py" ]; then
  cat <<EOF

  ! Application files are not in ${APP_DIR} yet.
    Copy them up, then re-run this script. From Windows PowerShell:

      gcloud compute scp --recurse <repo>\\*.py \\
          <repo>\\requirements.txt <repo>\\deploy \\
          <instance>:~/BettingBot/ --zone <your-zone>

    Do NOT copy .env or any *.db — start the server run with a clean
    database so the results are not mixed with local test data.

EOF
  exit 1
fi

echo "==> Building virtualenv"
sudo -u "${BOT_USER}" python3 -m venv "${APP_DIR}/.venv"
sudo -u "${BOT_USER}" "${APP_DIR}/.venv/bin/pip" install --quiet --upgrade pip
sudo -u "${BOT_USER}" "${APP_DIR}/.venv/bin/pip" install --quiet \
  python-dotenv httpx websockets

echo "==> Preflight: can this host reach everything the bot needs?"
# Tests the CONFIGURED price source, not a hardcoded one. Binance returns
# HTTP 451 from US IP ranges, so hardcoding it here failed on exactly the
# free-tier hosts this script targets.
if ! sudo -u "${BOT_USER}" sh -c \
     "cd '${APP_DIR}' && '${APP_DIR}/.venv/bin/python' deploy/preflight.py"; then
  cat <<'EOF'

  ! Preflight failed — not installing the service.
    A service that cannot reach its price source would sit in a restart
    loop and collect nothing.

    If the price source failed but Polymarket passed, the host is probably
    geoblocked by that exchange. Set PRICE_SOURCE in config.py (or the
    environment) to one this host can reach — "coinbase" works from US
    regions where "binance" does not — and re-run.

EOF
  exit 1
fi

echo "==> Installing the systemd service"
sudo cp "${APP_DIR}/deploy/bettingbot.service" /etc/systemd/system/bettingbot.service
sudo sed -i "s#/home/bot#${BOT_HOME}#g; s#^User=bot#User=${BOT_USER}#" \
  /etc/systemd/system/bettingbot.service

# The dashboard unit carries the same placeholders and needs the same rewrite.
# Installed only when its password file already exists — this script will not
# invent a credential, and a unit with EnvironmentFile= missing just restart-
# loops. Previously it was never installed here at all, which is why the
# template drifted to a hardcoded `ubuntu` without anyone noticing.
if [ -f /etc/bettingbot-dashboard.env ]; then
  echo "==> Installing the dashboard service"
  sudo cp "${APP_DIR}/deploy/dashboard.service" /etc/systemd/system/dashboard.service
  sudo sed -i "s#/home/bot#${BOT_HOME}#g; s#^User=bot#User=${BOT_USER}#" \
    /etc/systemd/system/dashboard.service
else
  echo "    (skipping dashboard: /etc/bettingbot-dashboard.env not present —"
  echo "     create it with DASH_USER= and DASH_PASSWORD=, mode 600, then re-run)"
fi

sudo systemctl daemon-reload
sudo systemctl enable --now bettingbot
# NB: an `[ -f x ] && cmd` one-liner here would abort the whole script under
# `set -e` whenever the file is absent, because the chain returns non-zero.
if [ -f /etc/systemd/system/dashboard.service ]; then
  sudo systemctl enable --now dashboard
fi

sleep 5
echo
echo "==> Status"
sudo systemctl --no-pager --lines=15 status bettingbot || true

cat <<EOF

Done. Useful commands:

  journalctl -u bettingbot -f              # live log
  journalctl -u bettingbot | grep FILL     # fills only
  sudo systemctl restart bettingbot        # restart
  sudo systemctl stop bettingbot           # stop

  cd ${APP_DIR} && .venv/bin/python report.py   # portfolio + calibration

Pull the database back to your PC any time (from Windows PowerShell):

  scp ${BOT_USER}@<server-ip>:${APP_DIR}/paper_trading.db <repo>\\server_run.db

EOF
