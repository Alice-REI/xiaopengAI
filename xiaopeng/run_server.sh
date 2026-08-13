#!/usr/bin/env bash
# =============================================================
# 一键启动：用 xpeng conda 环境运行车载演示服务
# 用法：bash run_server.sh [端口]   （默认 8501）
# 停止：pkill -f "[s]treamlit run app.py"   # [s] 写法避免误杀当前 shell
# =============================================================
set -e
cd "$(dirname "$0")"

# 本机存在无效 SOCKS 代理环境变量（127.0.0.1:17891 未监听），
# 不清除会导致 httpx（语音识别/千问调用）走代理失败
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY all_proxy ALL_PROXY

# 存在自签证书时启用 HTTPS（浏览器麦克风录音要求安全上下文）
SSL_ARGS=()
if [ -f cert.pem ] && [ -f key.pem ]; then
    SSL_ARGS=(--server.sslCertFile "$PWD/cert.pem" --server.sslKeyFile "$PWD/key.pem")
fi

ENV_BIN="${XPENG_ENV_BIN:-/media/h3c/users/lisheng/.conda/envs/xpeng/bin}"
PORT="${1:-8501}"

if [ ! -x "$ENV_BIN/streamlit" ]; then
    echo "未找到 xpeng 环境，请先创建：conda env create -f environment.yml"
    exit 1
fi

nohup "$ENV_BIN/streamlit" run app.py \
    --server.address 0.0.0.0 \
    --server.port "$PORT" \
    --server.headless true \
    --browser.gatherUsageStats false \
    "${SSL_ARGS[@]}" \
    > streamlit_server.log 2>&1 &

sleep 3
IP=$(hostname -I | awk '{print $1}')
SCHEME=http
[ ${#SSL_ARGS[@]} -gt 0 ] && SCHEME=https
echo "✅ 已启动（PID $!）"
echo "   本机访问: ${SCHEME}://localhost:${PORT}"
echo "   局域网访问: ${SCHEME}://${IP}:${PORT}"
echo "   日志: streamlit_server.log"
