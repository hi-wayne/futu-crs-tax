#!/bin/sh
# 用法: ./run.sh <税表目录> <输出目录> [其他参数，如 --adjust 文件]
set -e
SKILL_DIR="$(cd "$(dirname "$0")" && pwd)"
if [ $# -lt 2 ]; then echo "用法: $0 <税表目录> <输出目录> [--adjust adjustments.json]"; exit 2; fi
DATA="$1"; OUT="$2"; shift 2
if [ ! -x "$SKILL_DIR/.venv/bin/python" ]; then
  python3 -m venv "$SKILL_DIR/.venv"
  "$SKILL_DIR/.venv/bin/pip" install -q -r "$SKILL_DIR/requirements.txt"
fi
# 税表中出现、但 config/fx_rates.json 缺少的年份：从中国外汇交易中心官方接口补充年末中间价（只取公开汇率，写入后不再联网）
"$SKILL_DIR/.venv/bin/python" -I "$SKILL_DIR/scripts/fetch_fx.py" --data "$DATA" || echo "[提示] 自动获取汇率失败，请手工查官方公告补充 config/fx_rates.json"
exec "$SKILL_DIR/.venv/bin/python" -I "$SKILL_DIR/scripts/run.py" --data "$DATA" --out "$OUT" "$@"
