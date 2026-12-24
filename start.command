#!/bin/bash
# 双击这个文件就能启动（macOS）。不用懂命令行。
cd "$(dirname "$0")" || exit 1
clear
echo "=============================================="
echo "  交易放大镜 · TradeLoupe"
echo "  模拟盘（paper）· 不接真钱"
echo "=============================================="
echo

# 逐个候选试，取第一个版本达标的（很多机器上 python3 是 3.9，但另装了 3.12）
PY=""
PYVER=""
FOUND_OLD=""
for c in python3.13 python3.12 python3.11 python3.10 python3.9 python3 python; do
  if ! command -v "$c" >/dev/null 2>&1; then continue; fi
  V=$("$c" -c 'import sys;print("%d.%d.%d"%sys.version_info[:3])' 2>/dev/null) || continue
  OK=$("$c" -c 'import sys;print(1 if sys.version_info>=(3,9) else 0)' 2>/dev/null)
  if [ "$OK" = "1" ]; then PY="$c"; PYVER="$V"; break; fi
  if [ -z "$FOUND_OLD" ]; then FOUND_OLD="$c $V"; fi
done

if [ -z "$PY" ]; then
  echo "没找到能用的 Python。这个程序需要 Python 3.9 或更新版本。"
  if [ -n "$FOUND_OLD" ]; then echo "这台机器上找到的是 $FOUND_OLD，版本太旧。"; fi
  echo "装法：打开 https://www.python.org/downloads/ 下载安装，装完关掉这个窗口，再双击一次。"
  echo
  read -n 1 -s -r -p "按任意键关闭窗口…"
  exit 1
fi

echo "用 $PY（Python $PYVER）启动……"
echo
"$PY" run.py "$@"
CODE=$?

echo
if [ "$CODE" -ne 0 ]; then
  echo "程序退出了（代码 $CODE）。上面那几行提示通常是原因；"
  echo "把上面的文字发出来，就能定位问题，不用自己猜。"
else
  echo "程序已正常停止。"
fi
read -n 1 -s -r -p "按任意键关闭窗口…"
