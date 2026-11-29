#!/usr/bin/env python3
"""OMP GA wrapper (MaxKB-free, routed via local :8317 OpenAI-compatible gateway).
Usage: omp_ga.py --prompt-file <prompt_file> <verdict_out.json>
"""
from __future__ import annotations
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import omp_llm


def parse_args():
    a = sys.argv[1:]
    if not a:
        sys.exit("usage: omp_ga.py [--prompt-file] <prompt> <out.json>")
    return (a[1], a[2]) if a[0] == "--prompt-file" else (a[0], a[1])


def main():
    prompt_path, out_path = parse_args()
    text = open(prompt_path, encoding="utf-8").read()
    content, used_model = omp_llm.chat_completion(
        [{"role": "user", "content": text}],
        timeout=300,
    )
    m = re.search(r"\{.*\}", content, re.S)
    v = None
    if m:
        try:
            v = json.loads(m.group(0))
        except Exception:
            v = None
    if not isinstance(v, dict) or v.get("verdict") not in ("RETRY", "REVERT", "STOP"):
        v = {
            "verdict": "STOP",
            "phase": (v or {}).get("phase", "") if isinstance(v, dict) else "",
            "root_cause": "诊断模型输出不可解析(缺JSON或verdict非法), 保守 STOP",
            "evidence": "原始输出前200字: " + content[:200],
        }
    v["_model"] = used_model
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(v, f, ensure_ascii=False, indent=1)
    print(json.dumps(v, ensure_ascii=False))


if __name__ == "__main__":
    main()