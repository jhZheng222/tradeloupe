#!/bin/bash
# 双击这个文件就能启动（macOS）。不用懂命令行。
cd "$(dirname "$0")" || exit 1
clear
echo "=============================================="
echo "  交易放大镜 · TradeLoupe"
echo "  模拟盘（paper）· 不接真钱"
echo "=============================================="
echo

PY=""
for c in python3 python3.13 python3.12 python3.11; do
  if command -v "$c" >/dev/null 2>&1; then PY="$c"; break; fi
done

if [ -z "$PY" ]; then
  echo "没找到 Python。这个程序需要 Python 3.11 或更新版本。"
  echo "装法：打开 https://www.python.org/downloads/ 下载安装，装完关掉这个窗口，再双击一次。"
  echo
  read -n 1 -s -r -p "按任意键关闭窗口…"
  exit 1
fi

VER=$("$PY" -c 'import sys;print("%d.%d.%d"%sys.version_info[:3])')
OK=$("$PY" -c 'import sys;print(1 if sys.version_info>=(3,11) else 0)')
if [ "$OK" != "1" ]; then
  echo "你现在的 Python 是 $VER，需要 3.11 或更新版本。"
  echo "装法：https://www.python.org/downloads/ 下载安装新版，然后重新双击本文件。"
  echo
  read -n 1 -s -r -p "按任意键关闭窗口…"
  exit 1
fi

echo "Python $VER 检查通过，正在启动……"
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
