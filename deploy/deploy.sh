#!/usr/bin/env bash
#
# Deploy / update the peptide-blog-agent on a Linux VPS as a systemd timer.
# Idempotent: safe to re-run to pull new code or refresh the units.
#
# Run it ON THE VPS (not from your laptop), as a user with sudo:
#
#     git clone https://github.com/tobiasGPT/peptide-blog-agent /tmp/pba && \
#     sudo bash /tmp/pba/deploy/deploy.sh
#
# After the first run, paste your real secrets into:
#     /opt/agents/peptide-blog-agent/.env
# (the file is created from .env.example with mode 600, owned by the `agent` user)
#
set -euo pipefail

AGENT_NAME="peptide-blog-agent"
AGENT_USER="agent"
BASE_DIR="/opt/agents"
APP_DIR="${BASE_DIR}/${AGENT_NAME}"
REPO_URL="${REPO_URL:-https://github.com/tobiasGPT/peptide-blog-agent}"
BRANCH="${BRANCH:-main}"

if [[ $EUID -ne 0 ]]; then
  echo "Run with sudo (needs to create a user, write to /opt, install systemd units)." >&2
  exit 1
fi

# NOTE: do NOT touch the host timezone here. This box also runs redlineai.ae;
# changing the system clock would shift every other service's schedule and logs.
# The timer pins UTC itself (OnCalendar=... UTC), so the host TZ is irrelevant.

echo "==> Ensuring unprivileged service user '${AGENT_USER}' exists"
if ! id -u "${AGENT_USER}" >/dev/null 2>&1; then
  useradd --system --create-home --shell /usr/sbin/nologin "${AGENT_USER}"
fi

echo "==> Syncing code into ${APP_DIR}"
mkdir -p "${BASE_DIR}"
if [[ -d "${APP_DIR}/.git" ]]; then
  git -C "${APP_DIR}" fetch --depth 1 origin "${BRANCH}"
  git -C "${APP_DIR}" reset --hard "origin/${BRANCH}"
else
  git clone --depth 1 --branch "${BRANCH}" "${REPO_URL}" "${APP_DIR}"
fi

# Pin the interpreter: the agent is developed + CI-tested on 3.12. Don't let the
# venv silently build on whatever `python3` the box happens to ship.
PYTHON_BIN="${PYTHON_BIN:-python3.12}"
if ! command -v "${PYTHON_BIN}" >/dev/null 2>&1; then
  echo "ERROR: '${PYTHON_BIN}' not found — the agent is pinned to Python 3.12." >&2
  echo "  Ubuntu: sudo add-apt-repository ppa:deadsnakes/ppa && sudo apt-get update \\" >&2
  echo "          && sudo apt-get install -y python3.12 python3.12-venv" >&2
  echo "  (or override with PYTHON_BIN=python3.x if you know what you're doing)" >&2
  exit 1
fi

echo "==> Creating / updating the Python virtualenv (${PYTHON_BIN})"
if [[ ! -d "${APP_DIR}/.venv" ]]; then
  "${PYTHON_BIN}" -m venv "${APP_DIR}/.venv"
fi
"${APP_DIR}/.venv/bin/pip" install --quiet --upgrade pip
# Prefer the fully-pinned lock for reproducible installs; fall back to the
# direct-deps file if the lock isn't present.
if [[ -f "${APP_DIR}/requirements.lock" ]]; then
  "${APP_DIR}/.venv/bin/pip" install --quiet -r "${APP_DIR}/requirements.lock"
else
  "${APP_DIR}/.venv/bin/pip" install --quiet -r "${APP_DIR}/requirements.txt"
fi

echo "==> Ensuring .env exists (chmod 600, owned by ${AGENT_USER})"
if [[ ! -f "${APP_DIR}/.env" ]]; then
  cp "${APP_DIR}/.env.example" "${APP_DIR}/.env"
  echo "    Created ${APP_DIR}/.env from the template — EDIT IT and add your real keys."
fi
chmod 600 "${APP_DIR}/.env"

echo "==> Fixing ownership"
chown -R "${AGENT_USER}:${AGENT_USER}" "${APP_DIR}"

echo "==> Making the alert dispatcher executable"
chmod 755 "${APP_DIR}/deploy/alert.sh"

echo "==> Installing systemd units (run + watchdog + alert)"
install -m 644 "${APP_DIR}/deploy/${AGENT_NAME}.service"           "/etc/systemd/system/${AGENT_NAME}.service"
install -m 644 "${APP_DIR}/deploy/${AGENT_NAME}.timer"             "/etc/systemd/system/${AGENT_NAME}.timer"
install -m 644 "${APP_DIR}/deploy/${AGENT_NAME}-watchdog.service"  "/etc/systemd/system/${AGENT_NAME}-watchdog.service"
install -m 644 "${APP_DIR}/deploy/${AGENT_NAME}-watchdog.timer"    "/etc/systemd/system/${AGENT_NAME}-watchdog.timer"
install -m 644 "${APP_DIR}/deploy/${AGENT_NAME}-alert@.service"    "/etc/systemd/system/${AGENT_NAME}-alert@.service"
systemctl daemon-reload

# Guard: never arm the schedule against an unfilled .env. A timer enabled with
# template placeholders would just fire guaranteed-failing runs every 2 hours (and
# now page you via the OnFailure alert). Detect leftover template markers and
# install-but-don't-start until real secrets are in place.
if grep -Eq 'SERVICE_ROLE_KEY_HERE|sk-ant-xxx|xxxxxxxxxxxx' "${APP_DIR}/.env"; then
  echo
  echo "!! ${APP_DIR}/.env still contains template placeholders."
  echo "!! Units are installed but the timers are NOT started yet."
  echo "!! Fill in real secrets, then re-run this script (or:"
  echo "!!   sudo systemctl enable --now ${AGENT_NAME}.timer ${AGENT_NAME}-watchdog.timer)."
else
  systemctl enable --now "${AGENT_NAME}.timer"
  systemctl enable --now "${AGENT_NAME}-watchdog.timer"
fi

echo
echo "==> Done. Status:"
systemctl status "${AGENT_NAME}.timer" --no-pager || true
echo
echo "Next:"
echo "  1. Edit secrets:        sudo -u ${AGENT_USER} nano ${APP_DIR}/.env"
echo "     (set ALERT_WEBHOOK_URL for pushed failure alerts — e.g. an ntfy.sh topic)"
echo "  2. Test a run now:      sudo systemctl start ${AGENT_NAME}.service"
echo "  3. Watch the logs:      journalctl -u ${AGENT_NAME}.service -f"
echo "  4. See the schedule:    systemctl list-timers '${AGENT_NAME}*'"
echo "  5. Test the watchdog:   sudo systemctl start ${AGENT_NAME}-watchdog.service"
echo "                          journalctl -u ${AGENT_NAME}-watchdog.service -n 20 --no-pager"
echo "  6. Test the alert path: sudo systemctl start ${AGENT_NAME}-alert@manual-test.service"
