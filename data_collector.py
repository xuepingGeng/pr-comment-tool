"""
数据采集模块
负责从 AtomGit 获取 PR 评论数据，进行筛选和组织

AtomGit v5 API 评论结构:
- pr_comment: 通用PR评论 (bot通知、流水线结果、/lgtm指令等，非文件级评审意见)
- diff_comment: 行内代码评审评论 (出现在"文件改动"页签下，含 diff_position 行号、resolved 状态、resolved_by 解决人、reply 回复列表)

默认只采集 diff_comment 类型（文件改动行内评审意见），可通过 include_pr_comments=True 包含通用PR评论。
"""

import re
import time
import datetime
from dataclasses import dataclass, field
from urllib.parse import unquote
from atomgit_client import AtomGitClient, is_md_target_file, is_md_file


@dataclass
class PRComment:
    """单条PR评审评论（含回复合并）"""
    repo_full_name: str = ""
    md_file_path: str = ""
    md_file_name: str = ""
    pr_title: str = ""
    pr_number: int = 0
    pr_state: str = ""
    pr_url: str = ""
    # ===== 新增字段（旧缓存缺字段时容错为空，不影响加载）=====
    pr_branch: str = ""       # PR目标分支（base.ref）
    pr_created_at: str = ""   # PR创建时间 "YYYY-MM-DD HH:MM"
    pr_closed_at: str = ""   # PR关闭时间（未关闭为空，展示层显示"—"）
    pr_alive_time: str = ""   # PR存活时间（统一"N小时"；未关闭=当前时间-创建）
    doc_book: str = ""        # 文档名称（导航文件/关键词/文件名三级归类）
    doc_lang: str = ""        # 文档语言（中英文，按路径标记推断）
    # ===== 新增字段结束 =====
    comment_position: str = ""
    comment_type: str = ""
    comment_content: str = ""
    comment_context: str = ""
    comment_author: str = ""
    comment_resolved: str = ""
    comment_resolved_by: str = ""
    comment_time: str = ""
    pr_author: str = ""
    reply_count: int = 0
    replies: str = ""  # 评审回复内容（合并展示，格式: "回复人1(时间): 内容\n回复人2(时间): 内容"）


# =====================================================================
# 需求4：PR时间字段格式化
# =====================================================================

def _parse_dt(s: str):
    """宽松解析时间字符串 → datetime；失败返回 None"""
    if not s:
        return None
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})[T\s](\d{2}):(\d{2})", s)
    if m:
        return datetime.datetime(*map(int, m.groups()))
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        return datetime.datetime(*map(int, m.groups()))
    return None


def normalize_dt(s: str) -> str:
    """API ISO时间 → 'YYYY-MM-DD HH:MM'；空值返回空串"""
    if not s:
        return ""
    m = re.match(r"(\d{4}-\d{2}-\d{2})[T\s](\d{2}:\d{2})", s)
    if m:
        return f"{m.group(1)} {m.group(2)}"
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
    if m:
        return m.group(1)
    return ""


def format_alive_time(created_at: str, closed_at: str) -> str:
    """
    PR存活时间 = 关闭时间-创建时间（未关闭则用当前时间-创建时间）。
    格式统一为 'N小时'（整数小时，四舍五入）。
    """
    c = _parse_dt(created_at)
    if not c:
        return ""
    e = _parse_dt(closed_at) or datetime.datetime.now()
    hours = int(round((e - c).total_seconds() / 3600))
    return f"{hours}小时"


# =====================================================================
# 需求5：文档名称(doc_book)三级归类
#   a) 导航文件归属：仓库 docs/ 下 menu/toc/sitemap 等导航文件中匹配到该md路径，
#      书名取其所属一级章节标题（无title则用导航文件所在目录名或文件名）
#   b) 否则按 md 文件名关键词映射（不区分大小写、子串匹配，按优先级顺序）
#   c) 都不命中 → 取 md 文件名（去扩展名/语言后缀/版本号）
# =====================================================================

# docs/ 下常见导航文件名（含实测样例：_toc.yaml / _navbar.md / SUMMARY.md 等）
NAV_FILE_NAMES = {
    "menu.yaml", "menu.yml", "menu.json",
    "toc.yaml", "toc.yml", "toc.json", "toc_yaml",
    "_toc.yaml", "_toc.yml",
    "_navbar.md", "_sidebar.md", "navbar.md", "sidebar.md", "summary.md",
    "sitemap.xml", "sitemap.json", "sitemap.yaml", "sitemap.yml",
}


# =====================================================================
# 需求：区分中英文文档（按 md 路径中的语言标记推断，默认中文）
# =====================================================================

def detect_doc_lang(file_path: str) -> str:
    """
    根据md路径推断文档语言：
    - 路径含 zh / cn / chinese 标记（目录、文件名前后缀）→ 中文
    - 路径含 en / english 标记 → 英文
    - 无语言标记 → 默认中文
    """
    if not file_path:
        return "中文"
    lower = file_path.lower().replace("\\", "/")
    if re.search(r"(^|/)(zh|zh-cn|zh_cn|chinese)(/|_|-|\.)", lower) \
            or re.search(r"[_\-./](zh|cn|zh-cn|zh_cn)(?=\.|$)", lower) \
            or lower.endswith("/zh") or lower.endswith("/cn"):
        return "中文"
    if re.search(r"(^|/)(en|en-us|en_us|english)(/|_|-|\.)", lower) \
            or re.search(r"[_\-./](en|en-us|en_us)(?=\.|$)", lower) \
            or lower.endswith("/en"):
        return "英文"
    return "中文"

# 关键词 → 文档名称映射（有序，先命中先用；匹配时把路径中的 -/空格 归一为 _）
DOC_KEYWORD_MAP = [
    ("readme", "README总览"),
    ("quick", "快速入门"), ("fast_start", "快速入门"), ("getting_started", "快速入门"),  # quick start / quick-start / quick_start
    ("practi", "最佳实践"),   # practice / practise / best-practice(s)
    ("user_guide", "用户指南"), ("usage", "用户指南"),
    ("dev", "开发指南"), ("develop", "开发指南"),
    ("install", "安装指南"), ("deploy", "安装指南"),
    ("compilation", "编译构建指南"), ("compile", "编译构建指南"), ("build_guide", "编译构建指南"),  # compile_guide / compilation_build_guide / build guide
    ("tuning", "调优指南"), ("optimiz", "调优指南"),  # tuning_guide / optimize / optimization / optimize_sgi_injection_guide
    ("benchmark", "性能调优"), ("performance", "性能调优"),
    ("release", "版本说明书"), ("relarase", "版本说明书"), ("changelog", "版本说明书"),  # release notes / relarase notes（拼写变体）
    ("intro", "特性介绍"),   # introduction / feature_introduction（先于 feature 命中）
    ("feature", "特性指南"), ("char", "特性指南"),  # feature guide / feature_guide
    ("design", "设计指南"),
    ("test_guide", "测试指导"),
    ("troubleshooting", "故障排除"), ("trouble", "故障排除"),
    ("api", "API参考"),
    ("tutorial", "教程示例"), ("example", "教程示例"),
    ("faq", "FAQ"), ("known_issue", "FAQ"),
    ("config", "配置指南"),
    ("migration", "迁移升级"), ("upgrade", "迁移升级"),
    ("security", "安全指南"),
]


def is_nav_file_name(path: str) -> bool:
    """判断文件是否为导航文件（按文件名匹配）"""
    if not path:
        return False
    base = path.replace("\\", "/").split("/")[-1].lower()
    return base in NAV_FILE_NAMES


def normalize_doc_name(name: str) -> str:
    """文档名称归一：版本说明/xx版本说明书 统一为 版本说明书"""
    if name and "版本说明" in name and name != "版本说明书":
        return "版本说明书"
    return name


def pick_representative_md(joined_paths: str) -> str:
    """
    多文件拼接（diff评论解析不出所在文件且PR含多个目标md）时，
    推断评论最可能归属的文档：
    - 优先取非 README 的具体文档（README 总览常为 PR 描述页，行内评论更可能在具体文档上）
    - 全是 README 时取第一个
    返回空串表示无法推断。
    """
    parts = [p.strip() for p in (joined_paths or "").split(" / ") if p.strip()]
    if not parts:
        return ""
    def is_readme(p):
        base = p.lower().replace("\\", "/").rstrip("/").split("/")[-1]
        stem = base.rsplit(".", 1)[0] if "." in base else base
        return stem.startswith("readme")  # readme.md / README_zh.md / readme.en.md
    non_readme = [p for p in parts if not is_readme(p)]
    return (non_readme or parts)[0]


def classify_doc_book(file_path: str, nav_map: dict = None) -> str:
    """按 a→b→c 三级优先级归类文档名称；非法/占位路径返回空串"""
    fp = (file_path or "").strip()
    if not fp or fp.startswith("("):
        return ""
    # 多文件拼接（diff评论解析不出所在文件且PR含多个目标md）：
    # 推断代表文档（优先非README的具体文档）后按其归类
    if " / " in fp:
        rep = pick_representative_md(fp)
        if not rep:
            return ""
        return classify_doc_book(rep, nav_map)
    first = fp.split(" / ")[0].strip()
    if not first or first.startswith("("):
        return ""
    low = first.replace("\\", "/").lstrip("/").lower()
    base = low.split("/")[-1]
    # a) 导航文件归属
    if nav_map:
        book = nav_map.get(low) or nav_map.get(base)
        if book:
            return normalize_doc_name(book)
    # b) 文件名关键词映射（子串、不区分大小写；- 和空格归一为 _ 后匹配）
    norm = low.replace("-", "_").replace(" ", "_")
    for kw, name in DOC_KEYWORD_MAP:
        if kw in norm:
            return name
    # c) 兜底：其余疑似特性类文档统一归为特性指南
    return "特性指南"


def classify_doc_keyword(file_path: str) -> str:
    """仅按 b) 文件名关键词映射返回文档名称；未命中返回空串（不含导航/兜底规则）"""
    fp = (file_path or "").strip()
    if not fp or fp.startswith("("):
        return ""
    # 多文件拼接：与 classify_doc_book 口径一致，按推断的代表文档归类
    if " / " in fp:
        rep = pick_representative_md(fp)
        return classify_doc_keyword(rep) if rep else ""
    first = fp.split(" / ")[0].strip()
    if not first or first.startswith("("):
        return ""
    low = first.replace("\\", "/").lstrip("/").lower()
    norm = low.replace("-", "_").replace(" ", "_")
    for kw, name in DOC_KEYWORD_MAP:
        if kw in norm:
            return name
    return ""


def doc_fallback_stem(file_path: str) -> str:
    """c) 兜底文档名称：文件名去扩展名/语言后缀/版本号；非法/占位路径返回空串"""
    fp = (file_path or "").strip()
    if not fp or fp.startswith("("):
        return ""
    first = fp.split(" / ")[0].strip()
    if not first or first.startswith("("):
        return ""
    low = first.replace("\\", "/").lstrip("/").lower()
    base = low.split("/")[-1]
    stem = base
    if stem.endswith(".markdown"):
        stem = stem[:-9]
    elif stem.endswith(".md"):
        stem = stem[:-3]
    stem = re.sub(r"(?i)[_\s-]+v?\d+(\.\d+)*$", "", stem)  # 版本号后缀
    stem = re.sub(r"(?i)[_\s-]+(?:zh[-_]?cn|zh[-_]?ts|en[-_]?us|zh|en)$", "", stem)  # 语言后缀
    return stem.strip() or base


def _nav_fallback_name(nav_path: str) -> str:
    """导航文件无标题结构时的兜底书名：嵌套目录用所在目录名，docs根下用文件名（去扩展名）"""
    parts = (nav_path or "").replace("\\", "/").rstrip("/").split("/")
    if len(parts) >= 3:
        return parts[-2]
    stem = parts[-1]
    return re.sub(r"\.(ya?ml|json|xml|md)$", "", stem, flags=re.I)


def degraded_book_from_pr_files(file_paths) -> str:
    """
    降级方案（仅当 contents API 拉不到导航文件时使用）：
    PR变更文件列表中出现 menu/toc 导航文件时，同PR的其它md文件归属该书，
    书名取导航文件所在目录名；导航文件在docs根目录时无意义，返回空串走b/c规则。
    """
    for p in file_paths:
        if p and is_nav_file_name(p):
            parts = p.replace("\\", "/").split("/")
            return parts[-2] if len(parts) >= 3 else ""
    return ""


def build_repo_nav_map(client, owner: str, repo: str) -> dict:
    """
    构建仓库 md路径→书名 映射（每次刷新每仓拉取一次、内存复用）。
    实现说明：仓库信息接口匿名返回400拿不到默认分支，故依次尝试 master/main；
    用 GET /repos/{o}/{r}/contents/docs 列目录，识别导航文件并解析内容。
    docs 下无导航文件（或接口失败）时返回空映射，走降级/关键词规则。
    """
    for ref in ("master", "main"):
        entries = client.get_dir_contents(owner, repo, "docs", ref)
        if entries is None:
            continue
        book_map = {}
        for e in entries:
            if e.get("type") != "file":
                continue
            path = e.get("path") or f"docs/{e.get('name')}"
            if not is_nav_file_name(path):
                continue
            content = client.get_file_content(owner, repo, path, ref)
            if content:
                sub = _nav_map_from_content(content, path)
                for k, v in sub.items():
                    book_map.setdefault(k, v)
        return book_map
    return {}


# ---- 导航文件内容解析 ----
_TITLE_LINE_RE = re.compile(r"^\s*(?:[-*+]\s*)?(?:title|label|name)\s*:\s*[\"']?(.*?)[\"']?\s*$", re.I)
_PATH_LINE_RE = re.compile(r"(?:href|path|url|file|link|src)\s*[:=]\s*[\"']?([^\s\"'<>#]+\.(?:md|markdown))", re.I)
_MD_LINK_LINE_RE = re.compile(r"^\s*[-*+]\s+\[([^\]]*)\]\(([^)\s]+\.(?:md|markdown))\)")
_GENERIC_MD_RE = re.compile(r"[^\s\"'<>=]+(?:/[^\s\"'<>=]+)*\.(?:md|markdown)\b", re.I)


def _pairs_from_structured(data, fallback: str) -> list:
    """解析 YAML/JSON 结构化导航：顶层节点为一级章节，其子树中的 .md 路径归属该章节标题"""
    pairs = []

    def walk(node, book):
        if isinstance(node, str):
            if node.lower().endswith((".md", ".markdown")):
                pairs.append((book, node))
        elif isinstance(node, dict):
            for v in node.values():
                walk(v, book)
        elif isinstance(node, list):
            for v in node:
                walk(v, book)

    if isinstance(data, dict):
        t = data.get("title") or data.get("label") or data.get("name")
        book = str(t).strip() if isinstance(t, str) and t.strip() else fallback
        children = None
        for k in ("sections", "chapters", "menu", "items", "children", "entries", "toc"):
            if isinstance(data.get(k), (list, dict)):
                children = data[k]
                break
        if children is None:
            children = [v for v in data.values() if isinstance(v, (list, dict))]
        walk(children, book)
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                t = item.get("title") or item.get("label") or item.get("name")
                book = str(t).strip() if isinstance(t, str) and t.strip() else fallback
                walk(item, book)
            else:
                walk(item, fallback)
    return pairs


def _pairs_from_text_scan(text: str, fallback: str) -> list:
    """无结构化解析可用时的行级扫描：markdown侧边栏 / title:..path:..键值 / 裸md路径（sitemap等）"""
    pairs = []
    lines = text.splitlines()
    # 1) markdown 侧边栏（- [标题](path.md)，缩进最小者为一级章节）
    link_lines = []
    for ln in lines:
        m = _MD_LINK_LINE_RE.match(ln)
        if m:
            link_lines.append((len(ln) - len(ln.lstrip()), m.group(1).strip(), m.group(2)))
    if link_lines:
        level = min(i for i, _, _ in link_lines)
        book = fallback
        for indent, title, path in link_lines:
            if indent == level and title:
                book = title
            pairs.append((book, path))
        return pairs
    # 2) title:/label:/name: 与 path:/href: 键值对（yaml解析失败兜底）
    title_lines = [(len(ln) - len(ln.lstrip()), _TITLE_LINE_RE.match(ln).group(1).strip())
                   for ln in lines if _TITLE_LINE_RE.match(ln)
                   and _TITLE_LINE_RE.match(ln).group(1).strip()]
    if title_lines:
        level = min(i for i, _ in title_lines)
        book = fallback
        for ln in lines:
            m = _TITLE_LINE_RE.match(ln)
            if m and m.group(1).strip() and (len(ln) - len(ln.lstrip())) == level:
                book = m.group(1).strip()
            mp = _PATH_LINE_RE.search(ln)
            if mp:
                pairs.append((book, mp.group(1)))
        if pairs:
            return pairs
    # 3) 裸 md 路径扫描（sitemap.xml 等）
    for m in _GENERIC_MD_RE.finditer(text):
        pairs.append((fallback, m.group(0)))
    return pairs


def _nav_map_from_content(content: str, nav_path: str) -> dict:
    """解析单个导航文件内容 → {归一化md路径: 书名}（多形态索引：全路径/docs相对/文件名）"""
    fallback = _nav_fallback_name(nav_path)
    name = (nav_path or "").lower()
    parsed = None
    if name.endswith(".json"):
        try:
            import json
            parsed = json.loads(content)
        except Exception:
            parsed = None
    elif name.endswith((".yaml", ".yml")):
        try:
            import yaml
            parsed = yaml.safe_load(content)
        except Exception:
            parsed = None
    pairs = []
    if parsed is not None:
        pairs = _pairs_from_structured(parsed, fallback)
    if not pairs:
        pairs = _pairs_from_text_scan(content, fallback)

    book_map = {}
    for book, md in pairs:
        p = (md or "").replace("\\", "/").strip().lstrip("/")
        low = p.lower()
        if not low.endswith((".md", ".markdown")):
            continue
        # 索引多形态：完整路径 / 去docs前缀 / 加docs前缀 / 文件名（先到先得）
        forms = [low, low.split("/")[-1]]
        if low.startswith("docs/"):
            forms.append(low[5:])
        else:
            forms.append("docs/" + low)
        for k in forms:
            book_map.setdefault(k, book)
    return book_map


# =====================================================================
# 排除评论人：该评论人的评论意见无实际价值，全链路（采集/缓存重建/统计）均不纳入
# =====================================================================

EXCLUDED_COMMENTERS = {"openlibing.ci", "openLiBingCI"}  # 前者为显示名，后者为实际登录名；匹配不区分大小写

_EXCLUDED_COMMENTERS_LOWER = {n.lower() for n in EXCLUDED_COMMENTERS}


def is_excluded_commenter(login: str) -> bool:
    """判断评论人是否在排除名单中（登录名不区分大小写精确匹配）"""
    return bool(login) and login.lower() in _EXCLUDED_COMMENTERS_LOWER


@dataclass
class RepoSummary:
    """单个仓库的统计概要"""
    repo_full_name: str = ""
    md_file_count: int = 0
    pr_count: int = 0
    comment_count: int = 0
    md_files: set = field(default_factory=set)


def extract_file_path_from_reply(comment: dict) -> str:
    """从评论的回复中提取文件路径（reply body 中的 filePath= 参数）"""
    for reply in comment.get("reply", []):
        body = reply.get("body", "")
        m = re.search(r"filePath=([^&\s#]+)", body)
        if m:
            return unquote(m.group(1))
    return ""


class DataCollector:
    def __init__(self, client: AtomGitClient, include_pr_comments: bool = False):
        self.client = client
        self.include_pr_comments = include_pr_comments

    def collect_repo_pr_comments(self, owner: str, repo: str,
                                  max_prs: int = 0) -> tuple[list[PRComment], RepoSummary]:
        """采集单个仓库的所有 PR 评论"""
        print(f"\n{'='*60}")
        print(f"正在采集仓库: {owner}/{repo}")
        print(f"{'='*60}")

        summary = RepoSummary(repo_full_name=f"{owner}/{repo}")

        prs = self.client.get_all_prs(owner, repo, state="all")
        print(f"  共获取到 {len(prs)} 个 PR")

        if max_prs > 0 and len(prs) > max_prs:
            print(f"  限制扫描前 {max_prs} 个PR（使用 --max-prs 0 扫描全部）")
            prs = prs[:max_prs]

        all_comments = []
        relevant_pr_count = 0

        # 每仓拉取一次导航文件映射（复用于该仓所有PR的 doc_book 归类）
        nav_map = build_repo_nav_map(self.client, owner, repo)

        for i, pr in enumerate(prs, 1):
            pr_index = pr.get("number", 0)
            pr_title = pr.get("title", "")
            pr_state = pr.get("state", "")
            pr_html_url = pr.get("html_url", "")
            pr_author = pr.get("user", {}).get("login", "")
            pr_merged = pr.get("merged")
            state_str = pr_state if not pr_merged else "merged"
            # PR 分支与时间信息（pulls 天然覆盖全部分支，base.ref 即目标分支）
            pr_branch = (pr.get("base") or {}).get("ref", "") or pr.get("target_branch", "")
            pr_created_at = normalize_dt(pr.get("created_at", ""))
            pr_closed_at = normalize_dt(pr.get("closed_at", ""))
            pr_alive_time = format_alive_time(pr.get("created_at", ""), pr.get("closed_at", ""))

            print(f"  [{i}/{len(prs)}] PR#{pr_index}: {pr_title[:50]}...", end=" ")

            # 获取 PR 变更文件
            pr_files = self.client.get_pr_files(owner, repo, pr_index)
            target_md_files = set()
            all_md_files = set()
            for f in pr_files:
                f_path = f.get("filename", "")
                if f_path.lower().endswith(".md"):
                    all_md_files.add(f_path)
                if is_md_target_file(f_path):
                    target_md_files.add(f_path)

            if not target_md_files and not all_md_files:
                print("跳过")
                continue

            relevant_pr_count += 1
            summary.md_files.update(all_md_files)

            # contents API 拉不到导航文件时降级：PR内出现menu/toc文件 → 同PR其它md归属其目录名
            degraded_book = "" if nav_map else degraded_book_from_pr_files(
                [f.get("filename", "") for f in pr_files])

            def doc_book_for(file_path):
                if degraded_book:
                    fp_first = (file_path or "").split(" / ")[0]
                    if fp_first.lower().endswith((".md", ".markdown")) and not fp_first.startswith("("):
                        return degraded_book
                return classify_doc_book(file_path, nav_map or None)

            # 获取 PR 评论
            api_comments = self.client.get_pr_review_comments(owner, repo, pr_index)

            diff_comments = [c for c in api_comments if c.get("comment_type") == "diff_comment"]
            pr_comments = [c for c in api_comments if c.get("comment_type") == "pr_comment"]

            pr_comment_count = 0

            # 1. 采集 diff_comment（文件改动行内评审意见）
            for rc in diff_comments:
                # 排除名单评论人（评论无实际价值，不纳入统计）
                if is_excluded_commenter(rc.get("user", {}).get("login", "")):
                    continue
                # 提取文件路径：优先从 reply URL 提取
                file_path = extract_file_path_from_reply(rc)
                # 仅统计目标md文件（README/docs下）的行内评论，.py等代码文件评论不统计
                if file_path and not is_md_target_file(file_path):
                    continue
                if not file_path and len(target_md_files) == 1:
                    file_path = list(target_md_files)[0]
                elif not file_path and len(all_md_files) == 1:
                    file_path = list(all_md_files)[0]
                elif not file_path:
                    # 多md的PR：推断代表文档（≈前缀标注为推断值），而非整串拼接
                    joined = " / ".join(sorted(target_md_files or all_md_files))
                    rep = pick_representative_md(joined)
                    file_path = "≈" + rep if rep else "(未确定文件)"

                resolved = rc.get("resolved")
                resolved_str = "已解决" if resolved is True else ("未解决" if resolved is False else "未知")
                resolved_by = rc.get("resolved_by", {}).get("login", "") if rc.get("resolved_by") else ""
                replies = rc.get("reply", [])

                comment = PRComment(
                    repo_full_name=f"{owner}/{repo}",
                    md_file_path=file_path,
                    md_file_name=file_path.split("/")[-1] if "/" in file_path else file_path,
                    pr_title=pr_title,
                    pr_number=pr_index,
                    pr_state=state_str,
                    pr_url=pr_html_url,
                    pr_branch=pr_branch,
                    pr_created_at=pr_created_at,
                    pr_closed_at=pr_closed_at,
                    pr_alive_time=pr_alive_time,
                    doc_book=doc_book_for(file_path),
                    doc_lang=detect_doc_lang(file_path),
                    comment_type="行内评审意见",
                    comment_position=self._format_position(rc),
                    comment_context=self._extract_context(rc, pr_files, file_path),
                    comment_content=rc.get("body", ""),
                    comment_author=rc.get("user", {}).get("login", ""),
                    comment_resolved=resolved_str,
                    comment_resolved_by=resolved_by,
                    comment_time=rc.get("created_at", ""),
                    pr_author=pr_author,
                    reply_count=len(replies),
                )
                all_comments.append(comment)
                pr_comment_count += 1

                # 评审回复也作为独立条目记录（排除名单评论人的回复同样跳过）
                for reply in replies:
                    if is_excluded_commenter(reply.get("user", {}).get("login", "")):
                        continue
                    reply_comment = PRComment(
                        repo_full_name=f"{owner}/{repo}",
                        md_file_path=file_path,
                        md_file_name=file_path.split("/")[-1] if "/" in file_path else file_path,
                        pr_title=pr_title,
                        pr_number=pr_index,
                        pr_state=state_str,
                        pr_url=pr_html_url,
                        pr_branch=pr_branch,
                        pr_created_at=pr_created_at,
                        pr_closed_at=pr_closed_at,
                        pr_alive_time=pr_alive_time,
                        doc_book=doc_book_for(file_path),
                        doc_lang=detect_doc_lang(file_path),
                        comment_type="评审回复",
                        comment_position="",
                        comment_context="",
                        comment_content=reply.get("body", ""),
                        comment_author=reply.get("user", {}).get("login", ""),
                        comment_resolved="",
                        comment_resolved_by="",
                        comment_time=reply.get("created_at", ""),
                        pr_author=pr_author,
                        reply_count=0,
                    )
                    all_comments.append(reply_comment)
                    pr_comment_count += 1

            # 2. 可选：采集 pr_comment（通用PR评论）
            if self.include_pr_comments:
                for rc in pr_comments:
                    if is_excluded_commenter(rc.get("user", {}).get("login", "")):
                        continue
                    file_path = "(PR整体评论)"
                    comment = PRComment(
                        repo_full_name=f"{owner}/{repo}",
                        md_file_path=file_path,
                        md_file_name="",
                        pr_title=pr_title,
                        pr_number=pr_index,
                        pr_state=state_str,
                        pr_url=pr_html_url,
                        pr_branch=pr_branch,
                        pr_created_at=pr_created_at,
                        pr_closed_at=pr_closed_at,
                        pr_alive_time=pr_alive_time,
                        doc_book="",
                        comment_type="PR整体评论",
                        comment_position="",
                        comment_context="",
                        comment_content=rc.get("body", ""),
                        comment_author=rc.get("user", {}).get("login", ""),
                        comment_resolved="",
                        comment_resolved_by="",
                        comment_time=rc.get("created_at", ""),
                        pr_author=pr_author,
                        reply_count=0,
                    )
                    all_comments.append(comment)
                    pr_comment_count += 1

            print(f"-> {pr_comment_count} 条评论 (diff_comment:{len(diff_comments)})")

            time.sleep(0.2)

        summary.pr_count = relevant_pr_count
        summary.comment_count = len(all_comments)
        summary.md_file_count = len(summary.md_files)

        print(f"\n  汇总: {relevant_pr_count}个相关PR, {len(summary.md_files)}个md文件, {len(all_comments)}条评论")
        return all_comments, summary

    def _format_position(self, comment: dict) -> str:
        """格式化评论位置信息"""
        diff_pos = comment.get("diff_position")
        if diff_pos and isinstance(diff_pos, dict):
            start = diff_pos.get("start_new_line", "")
            end = diff_pos.get("end_new_line", "")
            pos_type = diff_pos.get("position_type", "")
            if start and end and start != end:
                return f"第{start}-{end}行"
            elif start:
                return f"第{start}行"
        return ""

    def _extract_context(self, comment: dict, pr_files: list, file_path: str) -> str:
        """从 PR 文件 patch 中提取评论位置的上下文代码片段"""
        diff_pos = comment.get("diff_position")
        if not diff_pos:
            return ""
        target_line = diff_pos.get("start_new_line", 0)
        if not target_line:
            return ""

        # 在 PR 文件列表中找到对应文件的 patch
        for f in pr_files:
            f_name = f.get("filename", "")
            if f_name != file_path:
                continue
            patch = f.get("patch", {})
            if not isinstance(patch, dict):
                continue
            diff_text = patch.get("diff", "")
            if not diff_text:
                continue

            lines = diff_text.split("\n")
            context_lines = []
            new_line = 0
            for dl in lines:
                if dl.startswith("@@"):
                    m = re.search(r'\+(\d+)', dl)
                    if m:
                        new_line = int(m.group(1)) - 1
                elif dl.startswith("+") and not dl.startswith("+++"):
                    new_line += 1
                    if abs(new_line - target_line) <= 3:
                        context_lines.append(dl)
                elif dl.startswith(" "):
                    new_line += 1
                    if abs(new_line - target_line) <= 3:
                        context_lines.append(dl)
                elif dl.startswith("-") and not dl.startswith("---"):
                    if abs(new_line + 1 - target_line) <= 3:
                        context_lines.append(dl)

            if context_lines:
                return "\n".join(context_lines[-5:])
        return ""
