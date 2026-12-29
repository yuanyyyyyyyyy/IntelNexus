"""仓库根 conftest：保证 experiments 包在 pytest 下可导入。

tests/conftest.py 已把仓库根加入 sys.path，这里再兜一层，
使得直接运行 ``pytest experiments/...`` 或 IDE 导入用例时同样可用。
"""
import os
import sys
import tempfile
from pathlib import Path

# 测试统一使用临时数据目录：注册表/数据源迁移会写盘，绝不能碰仓库真实 data/
if not os.environ.get("INTELNEXUS_TEST_KEEP_DATA_DIR"):
    os.environ["INTELNEXUS_DATA_DIR"] = tempfile.mkdtemp(prefix="intelnexus-test-data-")


ROOT = str(Path(__file__).resolve().parent)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
