"""
生成 GitHub Pages 静态站点数据：
  output/auto_cache.json (增量缓存 v3) -> docs/data.json (前端直接消费)

复用 web_app._rebuild_from_cache 的全部清洗/升级逻辑（排除名单评论人、
代表文档推断、文档名称归类、版本说明书归一、回复剔除），
保证静态页面与 FastAPI 服务展示的数据完全一致。

用法: python build_static.py
"""

import json
import sys
import io
from pathlib import Path

if sys.platform == "win32":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from web_app import _load_auto_cache, _rebuild_from_cache, _serialize_comments, _serialize_summaries

BASE = Path(__file__).resolve().parent
AUTO_CACHE = BASE / "output" / "auto_cache.json"
DOCS_DIR = BASE / "docs"
DATA_OUT = DOCS_DIR / "data.json"

# 前端页面实际用到的评论字段（瘦身，控制 data.json 体积）
COMMENT_FIELDS = [
    "repo_full_name", "md_file_path", "pr_title", "pr_number", "pr_url",
    "pr_branch", "pr_created_at", "pr_closed_at", "pr_alive_time",
    "doc_book", "doc_lang",
    "comment_content", "comment_author", "comment_resolved", "comment_time",
    "replies",
]
# 汇总字段（overview 仅用三个计数）
SUMMARY_FIELDS = ["repo_full_name", "md_file_count", "pr_count", "comment_count"]


def main():
    cache = _load_auto_cache()
    if cache is None:
        print("auto_cache.json 缺失/版本不符/损坏，请先运行服务完成一次采集")
        sys.exit(1)

    comments, summaries = _rebuild_from_cache(cache)

    # data.json 结构
    data = {
        "generated_at": cache.get("generated_at", ""),
        "comments": [{k: c[k] for k in COMMENT_FIELDS if k in c}
                     for c in _serialize_comments(comments)],
        "summaries": [{k: s[k] for k in SUMMARY_FIELDS if k in s}
                      for s in _serialize_summaries(summaries)],
    }

    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    with open(DATA_OUT, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))

    total = sum(s["md_file_count"] for s in data["summaries"])
    prs = sum(s["pr_count"] for s in data["summaries"])
    size_mb = DATA_OUT.stat().st_size / 1048576
    print(f"生成完成: {DATA_OUT}")
    print(f"  数据时间: {data['generated_at']}")
    print(f"  仓库 {len(data['summaries'])} 个 / MD文件 {total} 个 / PR {prs} 个 / 评论 {len(data['comments'])} 条")
    print(f"  文件大小: {size_mb:.1f} MB")


if __name__ == "__main__":
    main()
