#!/usr/bin/env bash
# 安装 mihomo，供运行时代理桥使用。
# 目标路径固定为 RUNNER_TEMP/mihomo/mihomo，便于 net.proxy_bridge 自动发现。

set -euo pipefail

WORK_DIR="${RUNNER_TEMP:-/tmp}/mihomo"
BIN_FILE="${WORK_DIR}/mihomo"
VERSION="v1.19.28"

log() { printf '[install_mihomo] %s\n' "$*"; }

fail() {
  log "❌ $*"
  exit 1
}

detect_asset() {
  case "$(uname -m)" in
    x86_64|amd64) ASSET='linux-amd64'; EXPECTED_SHA256='d5967e079d9f793515a5a8193aabda455f7e012427eccd567dbc4f2f15498204' ;;
    aarch64|arm64) ASSET='linux-arm64'; EXPECTED_SHA256='2474450cd1c41dfa53036a54a4e85579f493d3af524d86c3d4b8e2b240b56cd2' ;;
    *) fail "不支持的运行架构: $(uname -m)" ;;
  esac
}

mkdir -p "${WORK_DIR}"
if [ -x "${BIN_FILE}" ]; then
  log "mihomo 已存在，跳过下载。"
  exit 0
fi

detect_asset
url="https://github.com/MetaCubeX/mihomo/releases/download/${VERSION}/mihomo-${ASSET}-${VERSION}.gz"
tmp="${BIN_FILE}.gz.$$"
log "下载 mihomo ${VERSION} (${ASSET})..."
trap 'rm -f -- "${tmp}" "${BIN_FILE}.new"' EXIT
curl -fsSL --proto '=https' --proto-redir '=https' --max-time 120 -o "${tmp}" "${url}" || fail "mihomo 下载失败"
# Digests pinned from the v1.19.28 GitHub release assets; updates require code review.
printf '%s  %s\n' "${EXPECTED_SHA256}" "${tmp}" | sha256sum -c - >/dev/null || fail "mihomo SHA-256 校验失败，拒绝执行"
gunzip -c "${tmp}" > "${BIN_FILE}.new" || fail "mihomo 解压失败"
chmod 700 "${BIN_FILE}.new"
mv -f "${BIN_FILE}.new" "${BIN_FILE}"
log "mihomo 已安装到临时目录。"
