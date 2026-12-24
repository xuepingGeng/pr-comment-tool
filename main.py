"""
PR评论导出工具 - 主入口
用法:
  python main.py                      # 采集 + 导出Excel + 启动Web
  python main.py --excel-only         # 仅采集 + 导出Excel
  python main.py --web-only           # 仅启动Web（使用已有数据）
  python main.py --config my.txt      # 指定配置文件
  python main.py --port 9090          # 指定Web端口
"""

import sys
import os
import io
import argparse
import json
import datetime
from pathlib import Path

# 修复 Windows 控制台编码
if sys.platform == "win32":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

# 确保能导入同目录模块
sys.path.insert(0, str(Path(__file__).resolve().parent))

from atomgit_client import AtomGitClient, parse_repo_list
from data_collector import DataCollector, PRComment, RepoSummary, is_excluded_commenter
from excel_exporter import export_to_excel
from web_app import set_data, run_web_server


OUTPUT_DIR = Path(__file__).resolve().parent / "output"
DATA_CACHE = OUTPUT_DIR / "data_cache.json"
DEFAULT_CONFIG = Path(__file__).resolve().parent / "config.txt"


def collect_data(client: AtomGitClient, repos: list, max_prs: int = 0,
                 include_pr_comments: bool = False) -> tuple[list[PRComment], list[RepoSummary]]:
    """采集所有仓库的 PR 评论数据"""
    all_comments = []
    all_summaries = []

    for i, (owner, repo) in enumerate(repos, 1):
        print(f"\n[{i}/{len(repos)}] 处理仓库: {owner}/{repo}")

        # 检查仓库是否存在
        repo_info = client.get_repo_info(owner, repo)
        if repo_info is None:
            print(f"  [SKIP] 仓库不存在或无法访问: {owner}/{repo}")
            summary = RepoSummary(repo_full_name=f"{owner}/{repo}")
            all_summaries.append(summary)
            continue
        if repo_info.get("auth_error"):
            print(f"  [SKIP] Token无效或已过期（401），请清除Token或更新后重试: {owner}/{repo}")
            summary = RepoSummary(repo_full_name=f"{owner}/{repo}")
            all_summaries.append(summary)
            continue

        # 采集评论
        collector = DataCollector(client, include_pr_comments=include_pr_comments)
        comments, summary = collector.collect_repo_pr_comments(owner, repo, max_prs=max_prs)
        all_comments.extend(comments)
        all_summaries.append(summary)

    return all_comments, all_summaries


def save_cache(comments: list[PRComment], summaries: list[RepoSummary]):
    """保存数据到本地缓存JSON"""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    cache = {
        "generated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "comments": [
            {k: getattr(c, k, "") for k in [
                "repo_full_name", "md_file_path", "md_file_name",
                "pr_title", "pr_number", "pr_state", "pr_url",
                "pr_branch", "pr_created_at", "pr_closed_at", "pr_alive_time", "doc_book", "doc_lang",
                "comment_position", "comment_content", "comment_author",
                "comment_resolved", "comment_resolved_by", "comment_time",
                "pr_author", "reply_count", "replies"
            ]}
            for c in comments
        ],
        "summaries": [
            {
                "repo_full_name": s.repo_full_name,
                "md_file_count": s.md_file_count,
                "pr_count": s.pr_count,
                "comment_count": s.comment_count,
                "md_files": list(s.md_files),
            }
            for s in summaries
        ],
    }
    with open(DATA_CACHE, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)
    print(f"\n数据缓存已保存: {DATA_CACHE}")


def load_cache() -> tuple[list[PRComment], list[RepoSummary]]:
    """从本地缓存加载数据"""
    if not DATA_CACHE.exists():
        print("未找到数据缓存文件，请先运行采集")
        sys.exit(1)

    with open(DATA_CACHE, "r", encoding="utf-8") as f:
        cache = json.load(f)

    comments = []
    for c in cache.get("comments", []):
        # 排除名单评论人：旧缓存数据加载时剔除
        if is_excluded_commenter(c.get("comment_author", "")):
            continue
        comments.append(PRComment(**c))

    summaries = []
    for s in cache.get("summaries", []):
        summary = RepoSummary(
            repo_full_name=s["repo_full_name"],
            md_file_count=s["md_file_count"],
            pr_count=s["pr_count"],
            comment_count=s["comment_count"],
            md_files=set(s.get("md_files", [])),
        )
        summaries.append(summary)

    print(f"从缓存加载: {len(comments)} 条评论, {len(summaries)} 个仓库")
    return comments, summaries


def print_summary(comments: list[PRComment], summaries: list[RepoSummary]):
    """打印汇总信息"""
    total_repos = len(summaries)
    total_md = sum(s.md_file_count for s in summaries)
    total_prs = sum(s.pr_count for s in summaries)
    total_comments = len(comments)

    print(f"\n{'='*60}")
    print(f"  PR评论意见导出汇总 - 结果总览")
    print(f"{'='*60}")
    print(f"  开源仓库总数:  {total_repos}")
    print(f"  涉及MD文件数:  {total_md}")
    print(f"  相关PR总数:    {total_prs}")
    print(f"  评论意见总数:  {total_comments}")
    print(f"{'='*60}")

    for s in summaries:
        print(f"  {s.repo_full_name}: {s.md_file_count}个md, {s.pr_count}个PR, {s.comment_count}条评论")


def main():
    parser = argparse.ArgumentParser(description="PR评论导出工具")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="配置文件路径")
    parser.add_argument("--excel-only", action="store_true", help="仅导出Excel，不启动Web")
    parser.add_argument("--web-only", action="store_true", help="仅启动Web界面（使用缓存数据）")
    parser.add_argument("--port", type=int, default=8080, help="Web服务端口")
    parser.add_argument("--host", default="127.0.0.1", help="Web服务绑定地址")
    parser.add_argument("--token", default="", help="AtomGit API Token（覆盖配置文件）")
    parser.add_argument("--max-prs", type=int, default=0, help="每个仓库最多扫描PR数量（0=全部）")
    parser.add_argument("--include-pr-comments", action="store_true",
                        help="同时采集PR通用评论（bot通知/流水线结果等，默认只采集文件改动行内评审意见）")
    args = parser.parse_args()

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    if args.web_only:
        # 仅 Web 模式：尝试从缓存加载，无缓存则空数据启动
        if DATA_CACHE.exists():
            try:
                comments, summaries = load_cache()
            except Exception as e:
                print(f"[WARN] 缓存加载失败({e})，以空数据启动")
                comments, summaries = [], []
        else:
            print("[INFO] 未找到缓存文件，以空数据启动（请在Web界面的数据采集页签输入仓库并采集）")
            comments, summaries = [], []
        set_data(comments, summaries)
        run_web_server(host=args.host, port=args.port)
        return

    # 解析配置
    token, repos = parse_repo_list(args.config)
    if args.token:
        token = args.token

    if not repos:
        print("配置文件中未找到有效仓库，请在 config.txt 中添加仓库列表")
        print(f"配置文件路径: {args.config}")
        sys.exit(1)

    print(f"配置已加载: {len(repos)} 个仓库")
    print(f"Token: {'已设置' if token else '未设置（匿名访问，可能受限）'}")

    # 创建客户端
    client = AtomGitClient(token=token)

    # 测试连接
    if token:
        if client.test_connection():
            print("AtomGit API 连接成功")
        else:
            print("[WARN] Token验证失败，将以匿名模式继续（可能受限）")
    else:
        print("[INFO] 未设置Token，以匿名模式访问（公开仓库可访问，但可能受速率限制）")

    # 采集数据
    comments, summaries = collect_data(client, repos, max_prs=args.max_prs,
                                       include_pr_comments=args.include_pr_comments)

    # 保存缓存
    save_cache(comments, summaries)

    # 打印汇总
    print_summary(comments, summaries)

    # 导出 Excel
    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    excel_path = OUTPUT_DIR / f"PR评论导出_{timestamp}.xlsx"
    export_to_excel(comments, summaries, str(excel_path))

    if args.excel_only:
        print(f"\nExcel 文件: {excel_path}")
        print("完成！")
        return

    # 启动 Web
    print(f"\nExcel 文件: {excel_path}")
    set_data(comments, summaries)
    run_web_server(host=args.host, port=args.port)


if __name__ == "__main__":
    main()
