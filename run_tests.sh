#!/bin/sh
# 在本机或 AstrBot 容器内跑测试。
#
# 用例需要 import 插件包（`astrbot_plugin_msg_forward_cc.main`），而插件依赖 astrbot
# 运行时；本机没有 astrbot 时用容器执行（把仓库整包复制到 /tmp/mfrun/ 后跑 pytest）。
#
# 用法：
#   ./run_tests.sh                      # 自动：有 astrbot 就本机跑，否则找容器
#   ./run_tests.sh --container astrbot  # 指定容器名
set -eu

CONTAINER="astrbot"
if [ "${1:-}" = "--container" ]; then
    CONTAINER="${2:?用法: $0 --container <容器名>}"
fi

# 插件包名 = 仓库目录名（AstrBot 按 data.plugins.<目录名> 导入，conftest 依赖同样的名字）
PKG="$(basename "$(cd "$(dirname "$0")" && pwd)")"
REPO="$(cd "$(dirname "$0")" && pwd)"

if python3 -c "import astrbot" >/dev/null 2>&1; then
    echo "[run_tests] 本机已有 astrbot 运行时，直接执行"
    python3 -m pytest
    exit $?
fi

if ! command -v docker >/dev/null 2>&1; then
    echo "[run_tests] 本机没有 astrbot，也没有 docker，无法执行测试" >&2
    exit 1
fi

if ! docker inspect "$CONTAINER" >/dev/null 2>&1; then
    echo "[run_tests] 找不到容器 $CONTAINER，无法执行测试" >&2
    exit 1
fi

echo "[run_tests] 本机没有 astrbot 运行时，改用容器 $CONTAINER 执行"
# 整包同步（分层结构：main.py + core/ + domain/ + utils/ + tests/），
# 排除版本控制与运行时产物；容器内布局为 /tmp/mfrun/<包名>/，上一层即包父目录
tar -C "$REPO/.." \
    --exclude=".git" --exclude="__pycache__" --exclude="*/__pycache__" \
    --exclude=".runs" --exclude="data" --exclude=".dsh-vision-router" \
    -cf - "$PKG" | docker exec -i "$CONTAINER" sh -c 'rm -rf /tmp/mfrun && mkdir -p /tmp/mfrun && tar -C /tmp/mfrun -xf -'
docker exec -i "$CONTAINER" sh -c "cd /tmp/mfrun/$PKG && python -m pytest"
