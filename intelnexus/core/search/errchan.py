"""
last_error 统一通道（批次F6, 2026-10-22）
========================================

把 R7a 教训落成代码：源适配器的 last_error 是健康面板的失败信号源，
写入必须守住两条底线——

1. 非空错误不被 None/空串覆盖（R7a 事故：tor_warning(None) 曾无条件赋值，
   把「0 条重试后仍空」的 R5b 信号冲掉，健康面板退回无解释的空态）；
2. 多来源细节（如自定义站点失败摘要）追加而非替换。

字符串格式即测试契约（test_source_health / test_site_scoped_source /
test_registry 等逐字断言 last_error 文案），本模块只管写入路径，不改任何文案。
"""

__all__ = ["set_last_error", "append_last_error"]


def set_last_error(source, message):
    """仅在 message 非空时覆盖 source.last_error（R7a 底线①）。

    None / 空串一律视为「本次没有新信号」，保留既有错误不冲掉。
    """
    if message:
        source.last_error = message


def append_last_error(source, detail, sep="; "):
    """把 detail 追加到 source.last_error（R7a 底线②）。

    last_error 已有内容时用 sep 拼接；为空时直接设为 detail；
    detail 为空时不动（没有可追加的信号就别制造 "; " 尾巴）。
    """
    if not detail:
        return
    if source.last_error:
        source.last_error = f"{source.last_error}{sep}{detail}"
    else:
        source.last_error = detail
