#!/usr/bin/env bash
# deploy_oracle.sh — run ON the Oracle VM to install Docker and deploy claude-rev.
# Automates steps 3-4 of DEPLOY_ORACLE.md.
#
# Usage (on the VM):
#   chmod +x deploy_oracle.sh && ./deploy_oracle.sh
# Env (optional):
#   ADMIN_TOKEN   default: generate a random one and print it
#   PORT          default 8000
set -euo pipefail

PORT="${PORT:-8000}"
ADMIN_TOKEN="${ADMIN_TOKEN:-$(head -c 24 /dev/urandom | base64 | tr -d '/+=' | cut -c1-32)}"

echo "==> [1/5] Installing Docker ..."
if ! command -v docker >/dev/null 2>&1; then
  sudo apt update
  sudo apt install -y docker.io docker-compose-v2
  sudo usermod -aG docker "$USER"
  # allow current session without re-login
  sudo chmod 666 /var/run/docker.sock 2>/dev/null || true
fi
docker --version

echo "==> [2/5] Cloning claude-rev ..."
if [ ! -d claude-rev ]; then
  git clone https://github.com/BLD933/claude-rev.git
fi
cd claude-rev

echo "==> [3/5] Building image (may take a few minutes) ..."
docker build -t claude-rev .

echo "==> [4/5] Starting container ..."
docker rm -f claude-rev >/dev/null 2>&1 || true
docker run -d --name claude-rev --restart unless-stopped \
  -p "$PORT:8000" \
  -e CLAUDE_REV_ADMIN_TOKEN="$ADMIN_TOKEN" \
  -e CLAUDE_REV_JAR_DIR=/data/jars \
  -v claude-rev-jars:/data/jars \
  claude-rev

echo "==> [5/5] Verifying ..."
sleep 3
curl -sf "http://localhost:$PORT/v1/models" >/dev/null && echo "OK: /v1/models reachable" || { echo "FAIL: server not responding"; exit 1; }

echo
echo "=========================================================="
echo "Deployé sur le port $PORT"
echo "ADMIN_TOKEN : $ADMIN_TOKEN"
echo
echo "À faire depuis ta machine :"
echo "  CLAUDE_REV_SERVER=http://<IP_VM>:$PORT \\"
echo "  CLAUDE_REV_ADMIN_TOKEN='$ADMIN_TOKEN' \\"
echo "  CLAUDE_REV_WATCH=3600 ./push_jar.sh"
echo "=========================================================="