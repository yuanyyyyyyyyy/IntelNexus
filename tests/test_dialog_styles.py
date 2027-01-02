"""数据源弹窗样式/尺寸回归（2027-01-02 用户实测三连问题的守卫）。

1. 弹窗 width="large"（1280px）把单列表单拉成细长条，改用 760px 自适应宽度
2. 旧规则给下拉弹层写死 position:relative + z-index:999999（低于模态框
   z-index 1000059），弹层被压到弹窗遮罩后 → 点下拉框毫无反应
3. 弹窗渲染在 stMain 之外，主区域按钮规则不生效，悬停回落到全局
   `.stButton > button:hover` 的 #333 黑底 + 深色字
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STYLES_PY = ROOT / "intelnexus" / "core" / "ui" / "styles.py"
BRIEFING_PY = ROOT / "intelnexus" / "ui" / "briefing_viewer.py"


def test_selectbox_popover_does_not_override_position_or_z_index():
    src = STYLES_PY.read_text(encoding="utf-8")
    # 旧规则：ul/[role=listbox]/下拉弹层统一 relative + z-index:999999
    assert 'div[data-testid="stSelectbox"] ul' not in src
    assert "z-index: 999999 !important;" not in src
    assert 'div[data-testid="stSelectboxVirtualDropdown"] {' in src
    # 保留下来的弹层块不得再改 position（弹层靠 fixed 定位）
    idx = src.index('/* Selectbox 下拉弹层')
    block = src[idx:src.index("/* ============================================================", idx)]
    assert "position:" not in block.split("*/")[1]
    assert "z-index" not in block.split("*/")[1]


def test_dialog_has_own_button_hover_style():
    src = STYLES_PY.read_text(encoding="utf-8")
    assert 'div[data-testid="stDialog"] .stButton button:hover' in src
    # 悬停必须是浅灰底 + 深色字，不能退回全局 #333 黑底
    idx = src.index('div[data-testid="stDialog"] .stButton button:hover')
    block = src[idx:idx + 320]
    assert "#F5F5F5" in block
    assert "color: #1A1A1A" in block


def test_dialog_is_adaptive_not_1280_wide():
    src = BRIEFING_PY.read_text(encoding="utf-8")
    assert 'width="large"' not in src
    assert src.count("width=_SOURCE_DIALOG_WIDTH") == 2
    from intelnexus.ui.briefing_viewer import _SOURCE_DIALOG_WIDTH
    assert 480 <= _SOURCE_DIALOG_WIDTH <= 900


def test_dialog_layout_rules_exist():
    src = STYLES_PY.read_text(encoding="utf-8")
    assert 'div[data-testid="stDialog"] > div' in src
    assert "max-height: calc(100vh - 32px) !important;" in src
    assert 'div[data-testid="stDialog"] [role="dialog"]' in src
