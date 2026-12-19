# -*- coding: utf-8 -*-
"""从 prompts.json 生成空白审核卡骨架（review.json）。

用法:
    python review_card.py <prompts.json> [--out review.json]

只生成待填结构；评分、结论与问题清单由执行方按 review-checklist.md 填写。
"""
import argparse
import itertools
import json
import sys
from datetime import datetime, timezone, timedelta


def build_skeleton(prompts_path: str) -> dict:
    with open(prompts_path, encoding="utf-8") as f:
        data = json.load(f)

    items = []
    slots = []
    for it in data.get("items", []):
        slot = it.get("slot")
        title_id = it.get("title_id", "")
        slots.append(str(slot))
        items.append({
            "slot": slot,
            "title_id": title_id,
            "cover_short": it.get("cover_short", []),
            "scores": {
                "hook": None,
                "emotion_peak": None,
                "title_support": None,
                "exaggeration": None,
                "eye_catch": None,
            },
            "verdict": "pending",
            "issues": [],
            "alternative_hooks": [],
            "fallback_note": "",
        })

    pairwise = []
    for a, b in itertools.combinations(slots, 2):
        pairwise.append({
            "pair": [a, b],
            "different_axes": [],
            "high_impact_different": [],
            "status": "pending",
        })

    now = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")
    return {
        "schema_version": "review-v1",
        "reviewed_at": now,
        "gate": "pending",
        "summary": "",
        "items": items,
        "matrix": {
            "axes": ["视角", "景别", "机位", "几何", "焦距", "配色", "光线", "核心道具"],
            "pairwise": pairwise,
            "status": "pending",
        },
        "redline_check": {
            "facts": "pending",
            "platform_redlines": "pending",
            "forbidden_visuals": "pending",
            "risk_words": "pending",
        },
        "round": 1,
        "needs_human": [],
        "feedback": {"impressions": None, "ctr": None, "retention": None},
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="生成封面提示词审核卡骨架")
    ap.add_argument("prompts", help="prompts.json 路径")
    ap.add_argument("--out", help="review.json 输出路径；缺省打印到 stdout")
    args = ap.parse_args()

    skeleton = build_skeleton(args.prompts)
    text = json.dumps(skeleton, ensure_ascii=False, indent=2)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"review skeleton saved: {args.out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
