"""主题码本黄金集回归：用真实模型跑人工标注样本，报一级桶 / 二级细类一致率。

用法:
    python scripts/eval_topic_golden.py --model <模型名> [--min-agreement 0.8]
    python scripts/eval_topic_golden.py --model <模型名> --show-mismatch

改码本（intelnexus/config/topic_taxonomy.json）或改提示词后跑一次，
一致率低于阈值返回非 0 退出码——不达标不上线（黄金集见
tests/fixtures/topic_taxonomy_golden.json，当前 30 条人工标注）。
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from intelnexus.analysis import stance  # noqa: E402
from intelnexus.config import topic_taxonomy as taxonomy  # noqa: E402
from intelnexus.core.llm.core import get_llm  # noqa: E402

GOLDEN_PATH = ROOT / "tests" / "fixtures" / "topic_taxonomy_golden.json"
GOLDEN_QUERY = "近期勒索软件攻击事件"


def load_golden(path: Path = GOLDEN_PATH):
    return json.loads(Path(path).read_text("utf-8"))


def evaluate(llm, rows, tax) -> dict:
    """跑模型并比对黄金标注；返回计数字典（纯函数，便于复用/测试）。"""
    buckets = taxonomy.bucket_keys(tax)
    candidates = [{
        "id": i,
        "title": str(r.get("text") or "")[:40],
        "source": "golden",
        "url": "",
        "text": str(r.get("text") or ""),
    } for i, r in enumerate(rows, start=1)]
    raw = stance._invoke_classifier(
        llm,
        stance.build_threat_prompt(GOLDEN_QUERY, tax),
        stance._build_items_payload(candidates),
    )
    parsed = stance._parse_classifications(raw, buckets, item_key="category", tax=tax)
    total = len(rows)
    hit_bucket = 0
    hit_subtopic = 0
    misses = []
    for i, r in enumerate(rows, start=1):
        got = parsed.get(str(i)) or {}
        want_bucket = r["bucket"]
        want_sub = r.get("subtopic") or ""
        got_bucket = got.get("label") or ""
        got_sub = got.get("subtopic") or ""
        ok_bucket = got_bucket == want_bucket
        ok_sub = (
            taxonomy.subtopic_display(tax, want_bucket, want_sub)
            == taxonomy.subtopic_display(tax, got_bucket, got_sub)
        )
        hit_bucket += int(ok_bucket)
        hit_subtopic += int(ok_sub)
        if not ok_bucket or not ok_sub:
            misses.append({
                "id": r.get("id", i - 1),
                "text": str(r.get("text") or "")[:40],
                "want": f"{want_bucket}/{want_sub}",
                "got": f"{got_bucket or '(未返回)'}/{got_sub}",
            })
    return {
        "total": total,
        "bucket": hit_bucket,
        "subtopic": hit_subtopic,
        "misses": misses,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="主题码本黄金集回归")
    ap.add_argument("--model", required=True, help="模型名（同应用内模型配置）")
    ap.add_argument("--min-agreement", type=float, default=0.8)
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 条（调试用）")
    ap.add_argument("--show-mismatch", action="store_true")
    args = ap.parse_args(argv)

    rows = load_golden()
    if args.limit > 0:
        rows = rows[:args.limit]
    tx = taxonomy.get_taxonomy()
    result = evaluate(get_llm(args.model), rows, tx)
    total = result["total"] or 1
    bucket_rate = result["bucket"] / total
    print(f"模型：{args.model}  码本：{taxonomy.version_label(tx)}  样本：{result['total']}")
    print(f"一级桶一致率：{result['bucket']}/{result['total']} = {bucket_rate:.1%}")
    print(f"细类一致率：  {result['subtopic']}/{result['total']} = "
          f"{result['subtopic'] / total:.1%}")
    if result["misses"] and args.show_mismatch:
        print("\n不一致明细：")
        for m in result["misses"]:
            print(f"- [{m['id']}] {m['text']} | 标注 {m['want']} → 模型 {m['got']}")
    if bucket_rate < args.min_agreement:
        print(f"\n未达阈值 {args.min_agreement:.0%}：先修提示词/码本定义，再上线。")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
