"""批次F5：架构门禁（AST 静态检查，随全量回归执行）。

规则①  intelnexus/** 禁止「模块级」读取环境变量（os.getenv / os.environ.get /
        os.environ[...]读）。import 期读 env 是 R6 事故根因：应用导入链
        （ui → sidebar → …）可能先于 config.py 的 load_dotenv()，读到的恒为空。
        合法例外：
        - intelnexus/config/**：config 层本身，职责就是收敛 env 读取；
        - intelnexus/search_app/darkweb.py：R6/R16a 门控设计——先触发 config
          导入（完成 load_dotenv 与 search_settings.json 合并）再在模块级解析
          ENABLE_DARKWEB，独立脚本无 config 时回退 env；测试亦锁定该模块属性
          （monkeypatch.setattr(dw, "ENABLE_DARKWEB", ...)），不做函数化改造。
        os.environ 写入（setdefault / 下标赋值）不受限（如 HF telemetry 关闭）。

规则②  代理 env 键嗅探（requests 自身会读取并参与代理合并的键：HTTP_PROXY /
        HTTPS_PROXY / ALL_PROXY / NO_PROXY，大小写不限）只允许出现在
        intelnexus/config/proxy_settings.py——业务模块各自嗅探代理环境是
        R7b/R17b 事故土壤（requests 合并顺序 env > 请求级 > 会话级），
        统一走 read_env_proxy()。TOR_PROXY_PORT 属应用自定义配置（与 requests
        的代理合并机制无关），不在本规则范围。

规则③  intelnexus/** 禁止裸 `except:`——吞掉包括 KeyboardInterrupt 在内的
        一切异常且不可观测。存量曾为 0，本规则防回归。
"""
import ast
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "intelnexus"

RULE1_ALLOW_FILES = {
    Path("intelnexus") / "search_app" / "darkweb.py",
}
RULE1_ALLOW_DIRS = {
    Path("intelnexus") / "config",
}
PROXY_SETTINGS_REL = Path("intelnexus") / "config" / "proxy_settings.py"
# requests 自身会读取并参与代理合并的环境键（trust_env=True 时），大小写不限
REQUESTS_PROXY_ENV_KEYS = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}


def _iter_py_files():
    for dirpath, dirnames, filenames in os.walk(PKG):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for fn in filenames:
            if fn.endswith(".py"):
                yield Path(dirpath) / fn


def _is_os_environ(node):
    """node 是否为 os.environ 属性链。"""
    return (isinstance(node, ast.Attribute) and node.attr == "environ"
            and isinstance(node.value, ast.Name) and node.value.id == "os")


class _Collector(ast.NodeVisitor):
    """收集模块级 env 读、代理键嗅探、裸 except。"""

    def __init__(self):
        self.module_level_reads = []  # (lineno, 描述)
        self.proxy_sniffs = []        # (lineno, 键名)
        self.bare_excepts = []        # lineno
        self._func_depth = 0

    # ---- 嵌套跟踪：函数/lambda 体内视为调用期 ----
    def visit_FunctionDef(self, node):
        self._func_depth += 1
        self.generic_visit(node)
        self._func_depth -= 1

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Lambda(self, node):
        self._func_depth += 1
        self.generic_visit(node)
        self._func_depth -= 1

    # ---- 规则①②：env 读取识别 ----
    def _record_env_read(self, node, key):
        if key and key.upper() in REQUESTS_PROXY_ENV_KEYS:
            self.proxy_sniffs.append((node.lineno, key))
        if self._func_depth == 0:
            self.module_level_reads.append((node.lineno, "os.getenv/os.environ.get"))

    def visit_Call(self, node):
        func = node.func
        # os.getenv("KEY")
        if (isinstance(func, ast.Attribute) and func.attr == "getenv"
                and isinstance(func.value, ast.Name) and func.value.id == "os"):
            key = node.args[0].value if (node.args and isinstance(node.args[0], ast.Constant)
                                         and isinstance(node.args[0].value, str)) else None
            self._record_env_read(node, key)
        # os.environ.get("KEY")
        elif (isinstance(func, ast.Attribute) and func.attr == "get"
              and _is_os_environ(func.value)):
            key = node.args[0].value if (node.args and isinstance(node.args[0], ast.Constant)
                                         and isinstance(node.args[0].value, str)) else None
            self._record_env_read(node, key)
        self.generic_visit(node)

    def visit_Subscript(self, node):
        # os.environ["KEY"]（仅 Load 读；Store 写入不限）
        if _is_os_environ(node.value) and isinstance(node.ctx, ast.Load):
            key = node.slice.value if (isinstance(node.slice, ast.Constant)
                                       and isinstance(node.slice.value, str)) else None
            self._record_env_read(node, key)
        self.generic_visit(node)

    # ---- from os import getenv / environ —— 换形式绕不过门禁 ----
    def visit_ImportFrom(self, node):
        if node.module == "os":
            for alias in node.names:
                if alias.name in ("getenv", "environ"):
                    self.module_level_reads.append(
                        (node.lineno, f"from os import {alias.name}（请改用 os.getenv 形式）"))
        self.generic_visit(node)

    # ---- 规则③：裸 except ----
    def visit_ExceptHandler(self, node):
        if node.type is None:
            self.bare_excepts.append(node.lineno)
        self.generic_visit(node)


def _collect(path: Path) -> _Collector:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    c = _Collector()
    c.visit(tree)
    return c


def test_rule1_no_module_level_env_reads():
    violations = []
    for path in _iter_py_files():
        rel = path.relative_to(ROOT)
        if rel in RULE1_ALLOW_FILES:
            continue
        if any(rel == d or d in rel.parents for d in RULE1_ALLOW_DIRS):
            continue
        for lineno, kind in _collect(path).module_level_reads:
            violations.append(f"  {rel.as_posix()}:{lineno}  {kind}")
    assert not violations, "规则① 违规（模块级读 env，R6 事故模式）：\n" + "\n".join(violations)


def test_rule2_proxy_env_sniffing_centralized():
    violations = []
    for path in _iter_py_files():
        rel = path.relative_to(ROOT)
        if rel == PROXY_SETTINGS_REL:
            continue
        for lineno, key in _collect(path).proxy_sniffs:
            violations.append(f"  {rel.as_posix()}:{lineno}  嗅探 {key!r}")
    assert not violations, "规则② 违规（代理 env 嗅探未收口到 proxy_settings）：\n" + "\n".join(violations)


def test_rule3_no_bare_except():
    violations = []
    for path in _iter_py_files():
        rel = path.relative_to(ROOT)
        for lineno in _collect(path).bare_excepts:
            violations.append(f"  {rel.as_posix()}:{lineno}")
    assert not violations, "规则③ 违规（裸 except:）：\n" + "\n".join(violations)
