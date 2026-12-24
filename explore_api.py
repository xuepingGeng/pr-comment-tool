# -*- coding: utf-8 -*-
"""临时验证脚本（验证后删除）：libkperf 增量采集两轮验证"""
import sys
import time

sys.path.insert(0, ".")
import web_app  # noqa: E402

REPO = [("openeuler", "libkperf")]
MAX_PRS = 12

# ===== 第一轮：全量采集（缓存空） =====
t0 = time.time()
web_app._incremental_worker(token="", repos_override=REPO, max_prs=MAX_PRS)
t_first = time.time() - t0

comments = web_app._app_data["comments"]
print("\n===== 第一轮结果 =====")
print(f"耗时: {t_first:.1f}s, 评论数: {len(comments)}")

assert comments, "未取到任何评论！"

# 验证每条评论的新字段
n_branch = sum(1 for c in comments if c.pr_branch)
n_created = sum(1 for c in comments if c.pr_created_at)
n_alive = sum(1 for c in comments if c.pr_alive_time)
n_closed = sum(1 for c in comments if c.pr_closed_at)
n_book = sum(1 for c in comments if c.doc_book)
print(f"字段统计: pr_branch={n_branch}/{len(comments)}, pr_created_at={n_created}/{len(comments)}, "
      f"pr_alive_time={n_alive}/{len(comments)}, pr_closed_at(已关闭有值)={n_closed}, doc_book={n_book}/{len(comments)}")
assert n_branch == len(comments), "pr_branch 有缺失！"
assert n_created == len(comments), "pr_created_at 有缺失！"
assert n_alive == len(comments), "pr_alive_time 有缺失！"

print("\n样例评论（前5条关键字段）:")
for c in comments[:5]:
    print(f"  PR#{c.pr_number} branch={c.pr_branch!r} created={c.pr_created_at!r} closed={c.pr_closed_at!r} "
          f"alive={c.pr_alive_time!r} book={c.doc_book!r} file={c.md_file_path[:50]!r}")

books = {}
for c in comments:
    books[c.doc_book] = books.get(c.doc_book, 0) + 1
print("doc_book 分布:", books)

# ===== 第二轮：增量刷新（应全部 skip） =====
t1 = time.time()
web_app._incremental_worker(token="", repos_override=REPO, max_prs=MAX_PRS)
t_second = time.time() - t1

print("\n===== 第二轮结果（增量） =====")
print(f"耗时: {t_second:.1f}s（首轮 {t_first:.1f}s）")
assert t_second < t_first * 0.6, f"第二轮未明显加速！first={t_first:.1f}s second={t_second:.1f}s"

skips = [l for l in web_app._collect_status["progress"] if "skip" in l]
print(f"skip 日志条数: {len(skips)}")
for s in skips[:3]:
    print(" ", s)
assert skips, "未出现 skip 日志！"

comments2 = web_app._app_data["comments"]
print(f"第二轮后评论数: {len(comments2)}（应与首轮一致）")
assert len(comments2) == len(comments), "增量合并后评论数不一致！"

print("\n===== 全部断言通过 =====")
