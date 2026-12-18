"""简报 markdown 规范化测试（2026-12-18 排版修复）。"""
from intelnexus.briefing.md_normalize import hard_line_breaks, normalize_bullets


class TestNormalizeBullets:
    def test_bullet_converted(self):
        assert normalize_bullets("• 项目一\n• 项目二") == "- 项目一\n- 项目二"

    def test_triangle_bullet_converted(self):
        assert normalize_bullets("▸ 要点") == "- 要点"

    def test_keeps_indent(self):
        assert normalize_bullets("  • 子项") == "  - 子项"

    def test_bullet_without_space(self):
        assert normalize_bullets("•项目") == "- 项目"

    def test_empty_line_untouched(self):
        # 回归：空字符串是任何字符串的子串，旧实现把空行变成 "-"
        assert normalize_bullets("段落\n\n下一段") == "段落\n\n下一段"

    def test_normal_lines_untouched(self):
        md = "- 已是标准列表\n普通文本行\n| 表格 |"
        assert normalize_bullets(md) == md


class TestHardLineBreaks:
    def test_plain_lines_get_hard_break(self):
        assert hard_line_breaks("行甲\n行乙") == "行甲  \n行乙"

    def test_list_items_untouched(self):
        assert hard_line_breaks("- 甲\n- 乙") == "- 甲\n- 乙"

    def test_headings_untouched(self):
        assert hard_line_breaks("## 标题\n正文") == "## 标题\n正文"

    def test_blank_line_boundary_untouched(self):
        assert hard_line_breaks("段落一\n\n段落二") == "段落一\n\n段落二"

    def test_code_fence_untouched(self):
        md = "```python\nx = 1\ny = 2\n```"
        assert hard_line_breaks(md) == md

    def test_table_rows_untouched(self):
        md = "| a | b |\n| c | d |"
        assert hard_line_breaks(md) == md

    def test_existing_trailing_spaces_not_duplicated(self):
        assert hard_line_breaks("行甲  \n行乙") == "行甲  \n行乙"
