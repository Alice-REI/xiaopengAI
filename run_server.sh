#!/usr/bin/env bash
# Usage: bash run_server.sh [port]
set -e
cd "$(dirname "$0")"

PORT="${1:-8501}"
SSL_ARGS=()

# Microphone capture outside localhost usually requires HTTPS. Provide your own
# local cert.pem/key.pem files when needed; both files are ignored by Git.
if [ -f cert.pem ] && [ -f key.pem ]; then
    SSL_ARGS=(--server.sslCertFile "$PWD/cert.pem" --server.sslKeyFile "$PWD/key.pem")
fi

if [ -n "${XPENG_ENV_BIN:-}" ] && [ -x "$XPENG_ENV_BIN/streamlit" ]; then
    STREAMLIT_CMD=("$XPENG_ENV_BIN/streamlit")
elif command -v streamlit >/dev/null 2>&1; then
    STREAMLIT_CMD=(streamlit)
elif command -v python3 >/dev/null 2>&1; then
    STREAMLIT_CMD=(python3 -m streamlit)
else
    echo "Python/Streamlit not found. Install dependencies from requirements.txt first."
    exit 1
fi

nohup "${STREAMLIT_CMD[@]}" run app.py \
    --server.address 0.0.0.0 \
    --server.port "$PORT" \
    --server.headless true \
    --browser.gatherUsageStats false \
    "${SSL_ARGS[@]}" \
    > streamlit_server.log 2>&1 &

sleep 3
SCHEME=http
[ ${#SSL_ARGS[@]} -gt 0 ] && SCHEME=https
echo "Started (PID $!)"
echo "Open: ${SCHEME}://localhost:${PORT}"
echo "Log: streamlit_server.log"
