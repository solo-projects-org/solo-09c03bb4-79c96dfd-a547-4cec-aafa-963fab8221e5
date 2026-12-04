#!/usr/bin/env bash
# 运行全部离线/端到端测试：核心领域+事务测试、Flask HTTP 冒烟。
set -euo pipefail
cd "$(dirname "$0")"

echo "########## 1/2 核心逻辑与 SQLite 事务 ##########"
python3 tests/test_core.py

echo
echo "########## 2/2 Flask HTTP 端到端冒烟 ##########"
# 若曾按 README 在项目内引导过 .deps（无系统 pip 的环境），优先使用它
if [ -d "$PWD/.deps" ]; then
  export PYTHONPATH="$PWD/.deps${PYTHONPATH:+:$PYTHONPATH}"
fi
python3 tests/smoke_http.py

echo
echo "全部测试通过。"
