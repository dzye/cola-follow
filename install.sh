#!/bin/sh
set -eu
cd "$(dirname "$0")"
case "$(uname -m)" in
    x86_64|amd64) arch=amd64 ;;
    aarch64|arm64) arch=arm64 ;;
    *) echo "此安装包支持 x86_64 或 arm64 的 Linux NAS。"; exit 1 ;;
esac
image="images/cola-follow-linux-$arch.tar"
if [ ! -f "$image" ]; then
    echo "此 NAS 需要 $image，请使用完整项目压缩包。"
    exit 1
fi
docker compose version >/dev/null
docker load -i "$image"
if ! docker image inspect cola-follow:mcp-dev >/dev/null 2>&1; then
    echo "安装包中的镜像与当前 Compose 版本不匹配，请使用包含 MCP 的完整安装包。"
    exit 1
fi
docker compose -f compose.yaml up -d
echo "在浏览器打开 http://你的NAS局域网IP:8787 ，首次管理密码见容器日志。"
