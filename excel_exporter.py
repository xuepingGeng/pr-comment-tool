"""
Excel 导出模块
将采集的 PR 评论数据导出为多 Sheet Excel 文件
"""

from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
from openpyxl.utils import get_column_letter
from data_collector import PRComment, RepoSummary
from typing import List
import datetime

HEADER_FONT = Font(name="微软雅黑", bold=True, size=11, color="FFFFFF")
HEADER_FILL = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
TITLE_FONT = Font(name="微软雅黑", bold=True, size=14, color="1F4E79")
SUBTITLE_FONT = Font(name="微软雅黑", bold=True, size=11, color="1F4E79")
CELL_FONT = Font(name="微软雅黑", size=10)
WRAP_ALIGN = Alignment(horizontal="left", vertical="top", wrap_text=True)
CENTER_ALIGN = Alignment(horizontal="center", vertical="center", wrap_text=True)
THIN_BORDER = Border(
    left=Side(style="thin"), right=Side(style="thin"),
    top=Side(style="thin"), bottom=Side(style="thin"),
)
OVERVIEW_FILL = PatternFill(start_color="D6E4F0", end_color="D6E4F0", fill_type="solid")
TOTAL_FILL = PatternFill(start_color="E2EFDA", end_color="E2EFDA", fill_type="solid")
RESOLVED_FILL = PatternFill(start_color="C6EFCE", end_color="C6EFCE", fill_type="solid")
UNRESOLVED_FILL = PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid")

DETAIL_COLUMNS = [
    ("仓库名", "repo_full_name", 20),
    ("MD文件路径", "md_file_path", 35),
    ("文档名称", "doc_book", 16),
    ("语言", "doc_lang", 8),
    ("PR名称", "pr_title", 30),
    ("PR编号", "pr_number", 8),
    ("PR分支", "pr_branch", 12),
    ("PR创建时间", "pr_created_at", 15),
    ("PR关闭时间", "pr_closed_at", 15),
    ("PR存活时间", "pr_alive_time", 12),
    ("评论位置", "comment_position", 12),
    ("评论内容", "comment_content", 50),
    ("评论人", "comment_author", 12),
    ("状态", "comment_resolved", 8),
    ("解决人", "comment_resolved_by", 12),
    ("评审回复", "replies", 50),
    ("评论时间", "comment_time", 12),
    ("PR地址", "pr_url", 30),
]
# 状态列序号（着色用；列结构变化时自动适配）
STATUS_COL = next(i for i, (_, attr, _) in enumerate(DETAIL_COLUMNS, 1) if attr == "comment_resolved")


def export_to_excel(all_comments, summaries, output_path):
    wb = Workbook()

    # === Sheet 1: 总览 ===
    ws = wb.active
    ws.title = "总览"
    ws.merge_cells("A1:F1")
    ws["A1"] = "PR评论意见导出汇总 - 总览统计"
    ws["A1"].font = TITLE_FONT
    ws["A1"].alignment = CENTER_ALIGN
    ws.merge_cells("A2:F2")
    ws["A2"] = f"生成时间：{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
    ws["A2"].font = Font(name="微软雅黑", size=9, color="808080")
    ws["A2"].alignment = CENTER_ALIGN

    row = 4
    ws.cell(row=row, column=1, value="整体统计").font = SUBTITLE_FONT
    row += 1

    total_repos = len(summaries)
    total_md = sum(s.md_file_count for s in summaries)
    total_prs = sum(s.pr_count for s in summaries)
    total_comments = len(all_comments)
    resolved_count = sum(1 for c in all_comments if c.comment_resolved == "已解决")
    unresolved_count = sum(1 for c in all_comments if c.comment_resolved == "未解决")

    stats = [
        ("统计项", "数量"),
        ("开源仓库总数", total_repos),
        ("涉及MD文件总数", total_md),
        ("相关PR总数", total_prs),
        ("评论意见总数", total_comments),
        ("已解决评论数", resolved_count),
        ("未解决评论数", unresolved_count),
    ]
    for label, value in stats:
        ws.cell(row=row, column=1, value=label).font = CELL_FONT
        ws.cell(row=row, column=1).fill = OVERVIEW_FILL
        ws.cell(row=row, column=1).border = THIN_BORDER
        ws.cell(row=row, column=2, value=value).font = Font(name="微软雅黑", size=11, bold=True)
        ws.cell(row=row, column=2).alignment = CENTER_ALIGN
        ws.cell(row=row, column=2).border = THIN_BORDER
        row += 1

    row += 2
    ws.cell(row=row, column=1, value="按仓库明细统计").font = SUBTITLE_FONT
    row += 1
    headers = ["仓库名称", "MD文件数", "相关PR数", "评论意见数", "评论密度(条/PR)", "备注"]
    for col, h in enumerate(headers, 1):
        c = ws.cell(row=row, column=col, value=h)
        c.font = HEADER_FONT; c.fill = HEADER_FILL; c.alignment = CENTER_ALIGN; c.border = THIN_BORDER
    row += 1
    for s in summaries:
        density = f"{s.comment_count / s.pr_count:.1f}" if s.pr_count > 0 else "0"
        for col, v in enumerate([s.repo_full_name, s.md_file_count, s.pr_count, s.comment_count, density, ""], 1):
            c = ws.cell(row=row, column=col, value=v)
            c.font = CELL_FONT; c.alignment = CENTER_ALIGN; c.border = THIN_BORDER
        row += 1
    totals = ["合计", total_md, total_prs, total_comments,
              f"{total_comments / total_prs:.1f}" if total_prs > 0 else "0", ""]
    for col, v in enumerate(totals, 1):
        c = ws.cell(row=row, column=col, value=v)
        c.font = Font(name="微软雅黑", size=10, bold=True); c.fill = TOTAL_FILL
        c.alignment = CENTER_ALIGN; c.border = THIN_BORDER
    row += 2

    ws.cell(row=row, column=1, value="按评论人统计").font = SUBTITLE_FONT
    row += 1
    author_stats = {}
    for c in all_comments:
        a = c.comment_author or "未知"
        if a not in author_stats:
            author_stats[a] = {"total": 0, "resolved": 0, "unresolved": 0}
        author_stats[a]["total"] += 1
        if c.comment_resolved == "已解决":
            author_stats[a]["resolved"] += 1
        elif c.comment_resolved == "未解决":
            author_stats[a]["unresolved"] += 1
    for col, h in enumerate(["评论人", "评论总数", "已解决", "未解决", "N/A", "解决率"], 1):
        c = ws.cell(row=row, column=col, value=h)
        c.font = HEADER_FONT; c.fill = HEADER_FILL; c.alignment = CENTER_ALIGN; c.border = THIN_BORDER
    row += 1
    for author, st in sorted(author_stats.items(), key=lambda x: x[1]["total"], reverse=True):
        na = st["total"] - st["resolved"] - st["unresolved"]
        rate = f"{st['resolved'] / st['total'] * 100:.0f}%" if st["total"] > 0 else "0%"
        for col, v in enumerate([author, st["total"], st["resolved"], st["unresolved"], na, rate], 1):
            c = ws.cell(row=row, column=col, value=v)
            c.font = CELL_FONT; c.alignment = CENTER_ALIGN; c.border = THIN_BORDER
        row += 1

    for col, w in enumerate([25, 12, 12, 12, 16, 20], 1):
        ws.column_dimensions[get_column_letter(col)].width = w

    # === Sheet 2: 评论明细 ===
    ws2 = wb.create_sheet("评论明细")
    for col, (title, _, width) in enumerate(DETAIL_COLUMNS, 1):
        c = ws2.cell(row=1, column=col, value=title)
        c.font = HEADER_FONT; c.fill = HEADER_FILL; c.alignment = CENTER_ALIGN; c.border = THIN_BORDER
        ws2.column_dimensions[get_column_letter(col)].width = width
    for row_idx, comment in enumerate(all_comments, 2):
        for col, (_, attr, _) in enumerate(DETAIL_COLUMNS, 1):
            value = getattr(comment, attr, "")
            if attr == "pr_closed_at" and not value:
                value = "—"  # PR未关闭显示"—"
            c = ws2.cell(row=row_idx, column=col, value=value)
            c.font = CELL_FONT; c.alignment = WRAP_ALIGN; c.border = THIN_BORDER
            if col == STATUS_COL:  # 状态列
                if value == "已解决":
                    c.fill = RESOLVED_FILL
                elif value == "未解决":
                    c.fill = UNRESOLVED_FILL
    ws2.freeze_panes = "A2"
    ws2.auto_filter.ref = f"A1:{get_column_letter(len(DETAIL_COLUMNS))}1"

    # === Sheet 3: 按仓库分类 ===
    ws3 = wb.create_sheet("按仓库分类")
    ws3.merge_cells("A1:I1")
    ws3["A1"] = "按仓库分类的评论明细"
    ws3["A1"].font = TITLE_FONT; ws3["A1"].alignment = CENTER_ALIGN
    repo_groups = {}
    for c in all_comments:
        key = c.repo_full_name
        if key not in repo_groups:
            repo_groups[key] = []
        repo_groups[key].append(c)
    row = 3
    for repo_name, comments in sorted(repo_groups.items()):
        ws3.merge_cells(f"A{row}:I{row}")
        c = ws3.cell(row=row, column=1, value=f"仓库: {repo_name} ({len(comments)}条评论)")
        c.font = Font(name="微软雅黑", bold=True, size=11, color="1F4E79")
        c.fill = OVERVIEW_FILL; c.alignment = Alignment(horizontal="left", vertical="center")
        row += 1
        for col, h in enumerate(["MD文件", "PR名称", "PR编号", "评论内容", "评论人", "状态", "解决人", "评审回复", "评论时间"], 1):
            c = ws3.cell(row=row, column=col, value=h)
            c.font = HEADER_FONT; c.fill = HEADER_FILL; c.alignment = CENTER_ALIGN; c.border = THIN_BORDER
        row += 1
        for cmt in comments:
            for col, v in enumerate([cmt.md_file_path, cmt.pr_title, cmt.pr_number,
                                     cmt.comment_content, cmt.comment_author, cmt.comment_resolved,
                                     cmt.comment_resolved_by, cmt.replies, cmt.comment_time], 1):
                c = ws3.cell(row=row, column=col, value=v)
                c.font = CELL_FONT; c.alignment = WRAP_ALIGN; c.border = THIN_BORDER
            row += 1
        row += 1
    for col, w in enumerate([35, 30, 8, 50, 12, 8, 12, 50, 12], 1):
        ws3.column_dimensions[get_column_letter(col)].width = w

    wb.save(output_path)
    print(f"\nExcel 文件已保存至: {output_path}")
    print(f"  - 总览: {total_repos}个仓库, {total_md}个md文件, {total_prs}个PR, {total_comments}条评论")
    print(f"  - 已解决: {resolved_count}, 未解决: {unresolved_count}")
