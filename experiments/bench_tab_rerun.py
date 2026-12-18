"""切 Tab rerun 耗时基准（AppTest 模拟真实 rerun）
================================================
用 Streamlit 官方 AppTest 在无浏览器环境下逐页执行 ui.py，
计时每次整页 rerun 的服务端耗时（脚本执行 + delta 计算）。
浏览器端渲染开销另计，但服务端是瓶颈大头。

用法：
    .venv/Scripts/python.exe experiments/bench_tab_rerun.py
"""

import os
import sys
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
os.chdir(_ROOT)

from streamlit.testing.v1 import AppTest

TABS = ["home", "search", "briefing", "kb"]

print("首帧加载（含全部 import + 预热）...")
t0 = time.perf_counter()
at = AppTest.from_file(os.path.join(_ROOT, "ui.py"), default_timeout=120)
at.run()
print(f"  首帧: {time.perf_counter() - t0:.3f}s  (异常: {len(at.exception)})")
if at.exception:
    for e in at.exception:
        print(f"  EXC: {e.value}")

# 预热一轮：把所有 Tab 各跑一遍，让缓存全部变热
for tab in TABS:
    at.radio(key="main_nav_radio").set_value(tab).run()

print("\n热缓存下的逐页 rerun 耗时:")
total = 0.0
for round_no in (1, 2):
    for tab in TABS:
        t = time.perf_counter()
        at.radio(key="main_nav_radio").set_value(tab).run()
        dt = time.perf_counter() - t
        if round_no == 2:
            total += dt
            flag = " !!异常" if at.exception else ""
            print(f"  round{round_no} {tab:<9} {dt * 1000:7.0f} ms{flag}")
print(f"\nround2 四页合计: {total * 1000:.0f} ms, 平均 {total / 4 * 1000:.0f} ms/次")
