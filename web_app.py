"""
Web 界面模块
提供交互式 Web 界面，支持在线输入仓库列表、采集数据、筛选分析、导出 Excel
"""

import sys
import io
# 修复 Windows 控制台编码（防止中文输出报错）
if sys.platform == "win32" and not isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

import json
import time
import threading
import datetime
import re
import base64
import hmac
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel
from pathlib import Path
from data_collector import (DataCollector, PRComment, RepoSummary,
                            classify_doc_book, classify_doc_keyword,
                            pick_representative_md,
                            doc_fallback_stem, build_repo_nav_map,
                            degraded_book_from_pr_files, normalize_dt,
                            format_alive_time, detect_doc_lang,
                            is_excluded_commenter, EXCLUDED_COMMENTERS)

BASE_DIR = Path(__file__).resolve().parent

app = FastAPI(title="PR评论导出工具")

# ===== 固定目标增量采集（需求1）相关常量 =====
CONFIG_FILE = BASE_DIR / "config.txt"
AUTO_CACHE = BASE_DIR / "output" / "auto_cache.json"   # 增量缓存（v2，按仓按PR存元数据）
AUTO_CACHE_VERSION = 3                                  # 版本升级 → 旧缓存触发一次全量重采（v3：过滤非目标md评论+语言字段）
AUTO_REFRESH_INTERVAL = 3600                           # 自动增量刷新间隔：60分钟


# ===== 远程访问口令（Basic Auth）=====
def _load_web_auth() -> dict | None:
    """
    读取 config.txt 中的 web_user:/web_pass: 访问口令。
    未配置或任一为空 → 返回 None（拒绝所有远程访问，仅本机可访问）。
    """
    user, pwd = "", ""
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                low = line.lower()
                if low.startswith("web_user:"):
                    user = line.split(":", 1)[1].strip()
                elif low.startswith("web_pass:"):
                    pwd = line.split(":", 1)[1].strip()
    except Exception:
        return None
    if not user or not pwd:
        return None
    return {"user": user, "pass": pwd}


@app.middleware("http")
async def _basic_auth_guard(request: Request, call_next):
    """远程访问需通过 Basic Auth；本机（127.0.0.1）免鉴权，便于本机日常使用"""
    client_ip = request.client.host if request.client else ""
    if client_ip in ("127.0.0.1", "::1", "localhost"):
        return await call_next(request)

    auth = _load_web_auth()
    if auth is None:
        return JSONResponse(
            {"detail": "服务未配置远程访问口令（config.txt 缺少 web_user:/web_pass:），已拒绝访问"},
            status_code=403,
        )

    header = request.headers.get("authorization", "")
    ok = False
    if header.startswith("Basic "):
        try:
            decoded = base64.b64decode(header[6:]).decode("utf-8")
            username, _, password = decoded.partition(":")
            ok = (hmac.compare_digest(username, auth["user"])
                  and hmac.compare_digest(password, auth["pass"]))
        except Exception:
            ok = False
    if not ok:
        return JSONResponse(
            {"detail": "未授权：请输入访问口令"},
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="PR Comment Tool"'},
        )
    return await call_next(request)



# 全局数据缓存
_app_data = {
    "comments": [],
    "summaries": [],
    "generated_at": "",
}

# 采集任务状态
_collect_status = {
    "running": False,
    "done": False,
    "error": None,
    "progress": [],
    "result": None,
    "stats": {
        "total_repos": 0,
        "current_repo_idx": 0,
        "current_repo": "",
        "total_prs": 0,
        "processed_prs": 0,
        "current_pr": "",
        "start_time": None,
        "elapsed": 0,
        "estimated_remaining": 0,
        "percent": 0,
        "comment_count": 0,
    },
}


def set_data(comments, summaries):
    """注入采集数据"""
    _app_data["comments"] = comments
    _app_data["summaries"] = summaries
    _app_data["generated_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _reset_collect_status():
    _collect_status.update({
        "running": False, "done": False, "error": None,
        "progress": [], "result": None,
        "stats": {
            "total_repos": 0, "current_repo_idx": 0, "current_repo": "",
            "total_prs": 0, "processed_prs": 0, "current_pr": "",
            "start_time": None, "elapsed": 0, "estimated_remaining": 0,
            "percent": 0, "comment_count": 0,
        },
    })


def _process_single_pr(client, owner, repo, pr, include_pr_comments, nav_map=None):
    """处理单个PR：获取文件+评论，返回 (md_files, comments_list, error)"""
    pr_index = pr.get("number", 0)
    pr_title = pr.get("title", "")
    pr_state = pr.get("state", "") if not pr.get("merged") else "merged"
    pr_url = pr.get("html_url", "")
    pr_author = pr.get("user", {}).get("login", "")
    # PR分支（base.ref 即目标分支，pulls 天然覆盖全部分支）与时间信息
    pr_branch = (pr.get("base") or {}).get("ref", "") or pr.get("target_branch", "")
    pr_created_at = normalize_dt(pr.get("created_at", ""))
    pr_closed_at = normalize_dt(pr.get("closed_at", ""))
    pr_alive_time = format_alive_time(pr.get("created_at", ""), pr.get("closed_at", ""))

    try:
        pr_files = client.get_pr_files(owner, repo, pr_index)
    except Exception as e:
        return set(), [], f"PR#{pr_index} 文件获取失败: {e}"

    all_md = set()
    for f in pr_files:
        fp = f.get("filename", "")
        if fp.lower().endswith(".md"):
            all_md.add(fp)

    # 采集口径：仅 README 及 docs/ 下的目标 md（其余位置的 md 不在范围）
    from atomgit_client import is_md_target_file
    target_md = {fp for fp in all_md if is_md_target_file(fp)}
    if not target_md:
        return set(), [], None  # 无目标md文件，不是错误

    try:
        api_comments = client.get_pr_review_comments(owner, repo, pr_index)
    except Exception as e:
        return all_md, [], f"PR#{pr_index} 评论获取失败: {e}"

    diff_comments = [c for c in api_comments if c.get("comment_type") == "diff_comment"]
    pr_comments_list = [c for c in api_comments if c.get("comment_type") == "pr_comment"]

    from atomgit_client import is_md_target_file
    from data_collector import extract_file_path_from_reply
    import re

    # 系统噪声回复模式（AtomGit自动生成，非人工回复）
    SYSTEM_REPLY_PATTERNS = [
        r"^changed this line on",
        r"^view \[diff detail\]",
        r"^### Notification",
        r"^### Label Command Feedback",
        r"^### Review Code Feedback",
        r"^### CLA ",
        r"^\| .*pipeline",
        r"^BoostKit docs pipeline",
    ]

    def is_system_reply(body):
        """判断是否为系统自动生成的回复"""
        if not body:
            return True
        text = body.strip()
        for pat in SYSTEM_REPLY_PATTERNS:
            if re.match(pat, text):
                return True
        return False

    def clean_comment_content(body):
        """清理评论内容中的格式噪声，保留实质意见"""
        if not body:
            return ""
        text = body
        # 去除优先级标记行: 🟠 **High Priority** / 🟡 **Medium Priority** 等
        text = re.sub(r'^[🟢🟡🟠🔴⚪]+\s*\*{0,2}[^*\n]*\*{0,2}\s*\n+', '', text)
        # 去除 "#### 变更摘要" 等AI综述标题行
        text = re.sub(r'^#{1,4}\s+[^#\n]+\s*\n+', '', text)
        # 去除开头的空行
        text = text.strip()
        return text

    # 导航文件拉不到时降级：PR变更文件中出现 menu/toc 文件 → 同PR其它md归属其目录名
    degraded_book = "" if nav_map else degraded_book_from_pr_files(
        [f.get("filename", "") for f in pr_files])

    def doc_book_for(file_path):
        if degraded_book:
            fp_first = (file_path or "").split(" / ")[0]
            if fp_first.lower().endswith((".md", ".markdown")) and not fp_first.startswith("("):
                return degraded_book
        return classify_doc_book(file_path, nav_map or None)

    comments = []

    for rc in diff_comments:
        # 排除名单评论人（评论无实际价值，不纳入统计）
        if is_excluded_commenter(rc.get("user", {}).get("login", "")):
            continue
        file_path = extract_file_path_from_reply(rc)
        if file_path:
            # 仅统计目标md文件上的行内评论；.py/.rs/.c 等代码文件的评论不统计
            if not is_md_target_file(file_path):
                continue
        elif len(target_md) == 1:
            file_path = list(target_md)[0]
        else:
            # 多md的PR：推断代表文档（≈前缀标注为推断值），而非整串拼接
            rep = pick_representative_md(" / ".join(sorted(target_md)))
            file_path = "≈" + rep if rep else "(未确定文件)"

        resolved = rc.get("resolved")
        resolved_str = "已解决" if resolved is True else ("未解决" if resolved is False else "未知")
        resolved_by = rc.get("resolved_by", {}).get("login", "") if rc.get("resolved_by") else ""
        replies = rc.get("reply", [])

        # 过滤系统回复，仅保留人工回复（排除名单评论人的回复同样剔除）
        human_replies = []
        for reply in replies:
            r_body = reply.get("body", "")
            if is_system_reply(r_body):
                continue
            if is_excluded_commenter(reply.get("user", {}).get("login", "")):
                continue
            human_replies.append(reply)

        # 格式化人工回复
        reply_lines = []
        for reply in human_replies:
            r_author = reply.get("user", {}).get("login", "")
            r_time = reply.get("created_at", "")[:10]  # YYYY-MM-DD
            r_body = reply.get("body", "").strip()
            reply_lines.append(f"{r_author} ({r_time}):\n{r_body}")
        replies_text = "\n\n".join(reply_lines) if reply_lines else ""

        # 清理评论内容
        clean_content = clean_comment_content(rc.get("body", ""))

        # 时间截取到年月日
        comment_time = rc.get("created_at", "")[:10]

        comment = PRComment(
            repo_full_name=f"{owner}/{repo}",
            md_file_path=file_path,
            md_file_name=file_path.split("/")[-1] if "/" in file_path else file_path,
            pr_title=pr_title,
            pr_number=pr_index,
            pr_state=pr_state,
            pr_url=pr_url,
            pr_branch=pr_branch,
            pr_created_at=pr_created_at,
            pr_closed_at=pr_closed_at,
            pr_alive_time=pr_alive_time,
            doc_book=doc_book_for(file_path),
            doc_lang=detect_doc_lang(file_path),
            comment_position=_format_position(rc),
            comment_content=clean_content,
            comment_author=rc.get("user", {}).get("login", ""),
            comment_resolved=resolved_str,
            comment_resolved_by=resolved_by,
            comment_time=comment_time,
            pr_author=pr_author,
            reply_count=len(human_replies),
            replies=replies_text,
        )
        comments.append(comment)

    if include_pr_comments:
        for rc in pr_comments_list:
            if is_excluded_commenter(rc.get("user", {}).get("login", "")):
                continue
            comment = PRComment(
                repo_full_name=f"{owner}/{repo}",
                md_file_path="(PR整体评论)",
                pr_title=pr_title,
                pr_number=pr_index,
                pr_state=pr_state,
                pr_url=pr_url,
                pr_branch=pr_branch,
                pr_created_at=pr_created_at,
                pr_closed_at=pr_closed_at,
                pr_alive_time=pr_alive_time,
                comment_content=rc.get("body", ""),
                comment_author=rc.get("user", {}).get("login", ""),
                comment_time=rc.get("created_at", ""),
            )
            comments.append(comment)

    return all_md, comments, None


def _format_position(comment: dict) -> str:
    diff_pos = comment.get("diff_position")
    if diff_pos and isinstance(diff_pos, dict):
        start = diff_pos.get("start_new_line", "")
        end = diff_pos.get("end_new_line", "")
        if start and end and start != end:
            return f"第{start}-{end}行"
        elif start:
            return f"第{start}行"
    return ""


# =====================================================================
# 需求1：固定采集目标 + 增量采集（缓存v2按仓按PR存元数据，比对 updated_at）
# =====================================================================

_COMMENT_FIELDS = [
    "repo_full_name", "md_file_path", "md_file_name",
    "pr_title", "pr_number", "pr_state", "pr_url",
    "pr_branch", "pr_created_at", "pr_closed_at", "pr_alive_time", "doc_book", "doc_lang",
    "comment_position", "comment_content", "comment_author",
    "comment_resolved", "comment_resolved_by", "comment_time",
    "pr_author", "reply_count", "replies",
]


def _comment_to_dict(c: PRComment) -> dict:
    return {k: getattr(c, k, "") for k in _COMMENT_FIELDS}


def _load_auto_cache():
    """加载增量缓存；文件不存在/版本不符/损坏时返回 None（触发一次全量重采）"""
    if not AUTO_CACHE.exists():
        return None
    try:
        with open(AUTO_CACHE, "r", encoding="utf-8") as f:
            cache = json.load(f)
        if cache.get("version") != AUTO_CACHE_VERSION:
            return None
        if not isinstance(cache.get("repos"), dict):
            return None
        return cache
    except Exception:
        return None


def _save_auto_cache(cache):
    """保存增量缓存（先写临时文件再替换，避免写一半损坏）"""
    try:
        AUTO_CACHE.parent.mkdir(parents=True, exist_ok=True)
        tmp = AUTO_CACHE.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
        tmp.replace(AUTO_CACHE)
    except Exception as e:
        print(f"[WARN] 缓存保存失败: {e}")


_REPLY_HEADER_RE = re.compile(r"^(.+?) \(\d{4}-\d{2}-\d{2}\):")


def _strip_excluded_replies(co: PRComment):
    """
    旧缓存评论的回复文本中剔除排除名单评论人的回复，并同步回复数。
    回复文本格式为多个 "回复人 (YYYY-MM-DD):\n内容" 块以空行拼接，
    按回复头解析分块后过滤，正文续段归并入前一回复。
    """
    if not co.replies:
        return
    blocks = []  # 每项: [header_author, 块文本]
    for part in co.replies.split("\n\n"):
        first_line = part.split("\n", 1)[0]
        m = _REPLY_HEADER_RE.match(first_line.strip())
        if m:
            blocks.append([m.group(1), part])
        elif blocks:
            blocks[-1][1] += "\n\n" + part  # 正文续段（正文内含空行）
        # 无归属的散段：忽略
    kept = [b[1] for b in blocks if not is_excluded_commenter(b[0])]
    co.replies = "\n\n".join(kept) if kept else ""
    co.reply_count = len(kept)


def _rebuild_from_cache(cache):
    """从缓存重建全局数据（旧缓存缺新字段时容错为空）"""
    comments, summaries = [], []
    for full, entry in cache.get("repos", {}).items():
        repo_comments = []
        for c in entry.get("comments", []):
            try:
                co = PRComment(**c)
            except Exception:
                continue
            # 排除名单评论人：旧缓存数据就地剔除，无需重新采集
            if is_excluded_commenter(co.comment_author):
                continue
            # 多文件拼接（旧缓存）→ 推断代表文档（≈前缀标注），并按其重算文件名/语言
            if " / " in co.md_file_path:
                rep = pick_representative_md(co.md_file_path)
                if rep:
                    co.md_file_path = "≈" + rep
                    co.md_file_name = rep.split("/")[-1] if "/" in rep else rep
                    co.doc_lang = detect_doc_lang(rep)
            # 文档名称升级：新关键词规则命中 → 无条件采用（修复旧缓存错值）；
            # 未命中 → 旧值为空/"文件名式"兜底值/历史"多文档"值时按最新规则重算，否则保留（导航归类）
            kb = classify_doc_keyword(co.md_file_path)
            if kb:
                co.doc_book = kb
            elif (not co.doc_book or co.doc_book == doc_fallback_stem(co.md_file_path)
                  or co.doc_book == "多文档(未定位)"):
                co.doc_book = classify_doc_book(co.md_file_path)
            # 归一：版本说明 / xx版本说明书 → 版本说明书
            if co.doc_book and "版本说明" in co.doc_book and co.doc_book != "版本说明书":
                co.doc_book = "版本说明书"
            # 回复文本中剔除排除名单评论人的回复（旧缓存就地清理）
            _strip_excluded_replies(co)
            repo_comments.append(co)
        md_files, pr_count = set(), 0
        for meta in (entry.get("pr_meta") or {}).values():
            mfs = meta.get("md_files") or []
            md_files.update(mfs)
            if mfs:
                pr_count += 1
        summaries.append(RepoSummary(
            repo_full_name=full,
            md_file_count=len(md_files),
            pr_count=pr_count,
            comment_count=len(repo_comments),
            md_files=md_files,
        ))
        comments.extend(repo_comments)
    return comments, summaries


def _incremental_worker(token, repos_override=None, max_prs=0,
                        include_pr_comments=False, auto=False):
    """
    固定目标增量采集线程（单仓串行、仓内PR串行，请求间加延时避免限流）。
    增量机制：先拉PR列表（轻量元数据），比对每个PR的 updated_at 与缓存记录，
    新增PR或 updated_at 变化的PR才重新采集其评论，未变化的跳过；
    结果与已有缓存合并（同repo同PR号的评论全量替换）。
    """
    from atomgit_client import AtomGitClient, parse_fixed_targets

    def log(msg, echo=False):
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        _collect_status["progress"].append(f"[{ts}] {msg}")
        if echo:
            print(msg)

    try:
        _collect_status.update({
            "running": True, "done": False, "error": None,
            "progress": [], "result": None,
        })
        _collect_status["stats"]["start_time"] = datetime.datetime.now().isoformat()
        client = AtomGitClient(token=token)

        if repos_override is None:
            # 固定目标：2个组织（每次刷新重新枚举、忽略fork、新仓库自动纳入）+ 6个固定单仓
            _, orgs, fixed_repos = parse_fixed_targets(str(CONFIG_FILE))
            repos = []
            for org in orgs:
                try:
                    org_repos = client.get_org_repos(org)
                except Exception as e:
                    log(f"组织 {org} 枚举失败: {e}", True)
                    continue
                non_fork = [r for r in org_repos if not r.get("fork")]
                repos.extend((org, r["name"]) for r in non_fork)
                log(f"组织 {org}: 枚举到 {len(org_repos)} 个仓库，去除fork后 {len(non_fork)} 个", True)
            repos.extend(fixed_repos)
        else:
            repos = list(repos_override)

        _collect_status["stats"]["total_repos"] = len(repos)
        log(f"{'自动' if auto else '手动'}增量刷新开始: 共 {len(repos)} 个仓库"
            f"（Token: {'已设置' if token else '匿名访问'}）", True)

        cache = _load_auto_cache()
        if cache is None:
            cache = {"version": AUTO_CACHE_VERSION, "generated_at": "", "repos": {}}
            log("增量缓存为空或版本不符 → 执行全量采集", True)

        failed_list = []  # 获取PR列表失败的仓（限流等），主循环结束后重试

        def process_repo(owner, repo, pos_desc):
            """处理单个仓库：增量刷新PR评论并写入缓存。返回 True=成功 / False=失败"""
            full = f"{owner}/{repo}"
            log(f"{pos_desc}增量刷新: {full}", True)

            try:
                prs = client.get_all_prs(owner, repo, state="all")
            except Exception as e:
                log(f"  获取PR列表失败: {e}")
                if "限流" in str(e):
                    log("  疑似限流，暂停90秒等待恢复...", True)
                    time.sleep(90)
                return False
            if not prs:
                old_entry = cache["repos"].get(full)
                if old_entry and (old_entry.get("pr_meta") or old_entry.get("comments")):
                    # 旧缓存有数据但现在拉到0个PR：疑似异常（超时吞错等），保留旧数据不覆写
                    log("  拉到0个PR但旧缓存有数据，疑似异常，保留旧缓存")
                    return False
                cache["repos"].setdefault(full, {"pr_meta": {}, "comments": []})
                log("  无PR")
                return True
            if max_prs > 0 and len(prs) > max_prs:
                prs = prs[:max_prs]
                log(f"  限制扫描前 {max_prs} 个PR")

            entry = cache["repos"].get(full) or {"pr_meta": {}, "comments": []}
            old_meta = entry.get("pr_meta") or {}
            old_by_pr = {}
            for c in entry.get("comments") or []:
                old_by_pr.setdefault(str(c.get("pr_number", 0)), []).append(c)

            # 导航文件：每仓拉取一次，该仓所有PR复用（doc_book 归类优先用导航）
            nav_map = build_repo_nav_map(client, owner, repo)

            _collect_status["stats"]["total_prs"] = len(prs)
            _collect_status["stats"]["processed_prs"] = 0
            _collect_status["stats"]["comment_count"] = 0
            new_meta, new_comments = {}, []
            refreshed = skipped = 0
            t0 = datetime.datetime.now()

            for j, pr in enumerate(prs, 1):
                if not _collect_status["running"]:
                    break
                num = str(pr.get("number", 0))
                ua = pr.get("updated_at", "") or ""
                if num in old_meta and ua and (old_meta[num].get("updated_at") or "") == ua:
                    # 未变化的PR：跳过重采，保留缓存中的评论与元数据
                    skipped += 1
                    log(f"  skip PR#{num}（未变化）")
                    new_comments.extend(old_by_pr.get(num, []))
                    new_meta[num] = old_meta[num]
                else:
                    md_files, pr_comments, err = _process_single_pr(
                        client, owner, repo, pr, include_pr_comments, nav_map)
                    if err:
                        log(f"  {err}")
                    refreshed += 1
                    new_comments.extend(_comment_to_dict(c) for c in pr_comments)
                    new_meta[num] = {"updated_at": ua, "md_files": sorted(md_files)}
                    time.sleep(0.3)  # 请求间小延时（0.2-0.5s），避免限流
                _collect_status["stats"]["processed_prs"] = j
                _collect_status["stats"]["comment_count"] = len(new_comments)
                _collect_status["stats"]["percent"] = round(j / len(prs) * 100, 1) if prs else 100

            # 本轮未覆盖到的旧PR（超出翻页/限量范围）：保留其缓存数据不丢失
            for num, meta in old_meta.items():
                if num not in new_meta:
                    new_meta[num] = meta
                    new_comments.extend(old_by_pr.get(num, []))

            entry["pr_meta"] = new_meta
            entry["comments"] = new_comments
            cache["repos"][full] = entry
            cache["generated_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            _save_auto_cache(cache)  # 失败的仓不会走到这里，旧缓存条目不受影响
            cost = (datetime.datetime.now() - t0).total_seconds()
            log(f"  完成: 刷新{refreshed}个PR, 跳过{skipped}个未变化, "
                f"共{len(new_comments)}条评论, 耗时{cost:.0f}s", True)
            return True

        for i, (owner, repo) in enumerate(repos, 1):
            if not _collect_status["running"]:
                log("采集已被用户停止")
                break
            _collect_status["stats"]["current_repo_idx"] = i
            _collect_status["stats"]["current_repo"] = f"{owner}/{repo}"
            if not process_repo(owner, repo, f"[{i}/{len(repos)}] "):
                failed_list.append((owner, repo))

        # 限流等失败的仓：等待限流窗口恢复后重试（最多2轮；已成功的仓不会重进此列表）
        for round_no in (1, 2):
            if not failed_list or not _collect_status["running"]:
                break
            log(f"等待120秒后重试 {len(failed_list)} 个失败仓库（第{round_no}轮）...", True)
            time.sleep(120)
            retry_list, failed_list = failed_list, []
            for i, (owner, repo) in enumerate(retry_list, 1):
                if not _collect_status["running"]:
                    break
                _collect_status["stats"]["current_repo"] = f"{owner}/{repo}"
                if not process_repo(owner, repo, f"[重试{round_no} {i}/{len(retry_list)}] "):
                    failed_list.append((owner, repo))

        # 重建全局数据（合并后的全量视图）
        comments, summaries = _rebuild_from_cache(cache)
        set_data(comments, summaries)
        _collect_status["done"] = True
        _collect_status["result"] = {
            "repos": len(cache.get("repos", {})),
            "md_files": sum(s.md_file_count for s in summaries),
            "prs": sum(s.pr_count for s in summaries),
            "comments": len(comments),
        }
        if failed_list:
            # 剩余失败仓的数据沿用缓存，不阻塞本轮出结果；下轮自动刷新会补齐
            _collect_status["result"]["failed_repos"] = len(failed_list)
            _collect_status["error"] = (f"{len(failed_list)} 个仓库本轮刷新失败（疑似限流），"
                                        "已保留其缓存数据，下轮自动刷新补齐")
        if not _collect_status["running"]:
            _collect_status["result"]["stopped"] = True
        log(f"增量刷新完成! 仓库{len(cache.get('repos', {}))}个, 共{len(comments)}条评论"
            + (f"（{len(failed_list)}个仓失败沿用缓存）" if failed_list else ""), True)

    except Exception as e:
        _collect_status["error"] = str(e)
        _collect_status["progress"].append(f"[错误] {e}")
        import traceback
        traceback.print_exc()
    finally:
        _collect_status["running"] = False


def _auto_refresh_scheduler():
    """后台自动刷新调度：启动后稍等3秒即开始首次增量（缓存空则全量），此后每60分钟一次"""
    time.sleep(3)
    while True:
        if not _collect_status["running"]:
            try:
                from atomgit_client import parse_fixed_targets
                token, _, _ = parse_fixed_targets(str(CONFIG_FILE))
                _incremental_worker(token=token, auto=True)
            except Exception as e:
                print(f"[自动刷新出错] {e}")
        time.sleep(AUTO_REFRESH_INTERVAL)


@app.on_event("startup")
async def _on_startup():
    """Web启动：先加载缓存数据供页面展示，再启动自动增量刷新线程"""
    cache = _load_auto_cache()
    if cache and cache.get("repos"):
        comments, summaries = _rebuild_from_cache(cache)
        set_data(comments, summaries)
        print(f"[启动] 已加载增量缓存: {len(comments)}条评论, {len(summaries)}个仓库")
    else:
        # 兼容旧版缓存（output/data_cache.json，缺新字段容错显示空）
        legacy = BASE_DIR / "output" / "data_cache.json"
        if legacy.exists():
            try:
                with open(legacy, "r", encoding="utf-8") as f:
                    old = json.load(f)
                comments = [PRComment(**c) for c in old.get("comments", [])]
                summaries = [
                    RepoSummary(
                        repo_full_name=s["repo_full_name"],
                        md_file_count=s["md_file_count"],
                        pr_count=s["pr_count"],
                        comment_count=s["comment_count"],
                        md_files=set(s.get("md_files", [])),
                    ) for s in old.get("summaries", [])
                ]
                set_data(comments, summaries)
                print(f"[启动] 已加载旧版缓存（缺新字段按空处理）: {len(comments)}条评论")
            except Exception as e:
                print(f"[启动] 旧缓存加载失败: {e}")
    threading.Thread(target=_auto_refresh_scheduler, daemon=True).start()


def _match_any(field: str, raw: str) -> bool:
    """多选筛选：逗号分隔的多个关键词任一命中即匹配（子串、不区分大小写）"""
    fl = (field or "").lower()
    return any(k in fl for k in raw.lower().split(",") if k.strip())


def _serialize_comments(comments):
    return [
        {
            "repo_full_name": c.repo_full_name,
            "md_file_path": c.md_file_path,
            "md_file_name": c.md_file_name,
            "pr_title": c.pr_title,
            "pr_number": c.pr_number,
            "pr_state": c.pr_state,
            "pr_url": c.pr_url,
            "pr_branch": getattr(c, "pr_branch", ""),
            "pr_created_at": getattr(c, "pr_created_at", ""),
            "pr_closed_at": getattr(c, "pr_closed_at", ""),
            "pr_alive_time": getattr(c, "pr_alive_time", ""),
            "doc_book": getattr(c, "doc_book", ""),
            "doc_lang": getattr(c, "doc_lang", ""),
            "comment_position": c.comment_position,
            "comment_content": c.comment_content,
            "comment_author": c.comment_author,
            "comment_resolved": c.comment_resolved,
            "comment_resolved_by": c.comment_resolved_by,
            "comment_time": c.comment_time,
            "pr_author": c.pr_author,
            "reply_count": c.reply_count,
            "replies": c.replies,
        }
        for c in comments
    ]


def _serialize_summaries(summaries):
    return [
        {
            "repo_full_name": s.repo_full_name,
            "md_file_count": s.md_file_count,
            "pr_count": s.pr_count,
            "comment_count": s.comment_count,
            "md_files": list(s.md_files),
        }
        for s in summaries
    ]


# ==================== API 路由 ====================

class AutoCollectRequest(BaseModel):
    token: str = ""
    max_prs: int = 0
    include_pr_comments: bool = False


@app.get("/", response_class=HTMLResponse)
async def index():
    html_path = BASE_DIR / "templates" / "index.html"
    return html_path.read_text(encoding="utf-8")


@app.post("/api/collect/auto")
async def api_collect_auto(req: AutoCollectRequest):
    """手动触发固定目标增量刷新（Web服务启动后也会自动每60分钟触发一次）"""
    if _collect_status["running"]:
        return JSONResponse({"ok": False, "error": "已有采集任务正在运行"}, status_code=409)

    from atomgit_client import parse_fixed_targets
    token = req.token
    if not token:
        token, _, _ = parse_fixed_targets(str(CONFIG_FILE))

    _reset_collect_status()
    thread = threading.Thread(
        target=_incremental_worker,
        args=(token, None, req.max_prs, req.include_pr_comments, False),
        daemon=True,
    )
    thread.start()
    return JSONResponse({"ok": True})


@app.post("/api/collect/reset")
async def api_collect_reset():
    """强制重置采集状态（卡死时使用）"""
    _reset_collect_status()
    return JSONResponse({"ok": True})

@app.post("/api/collect/stop")
async def api_collect_stop():
    """停止采集任务"""
    _collect_status["running"] = False
    _collect_status["done"] = True
    _collect_status["progress"].append(
        f"[{datetime.datetime.now().strftime('%H:%M:%S')}] 用户手动停止采集"
    )
    if _collect_status.get("stats"):
        _collect_status["stats"]["percent"] = 100
    if not _collect_status.get("result"):
        _collect_status["result"] = {"repos": 0, "md_files": 0, "prs": 0, "comments": 0}
    _collect_status["result"]["stopped"] = True
    return JSONResponse({"ok": True})

@app.get("/api/collect/status")
async def api_collect_status():
    """查询采集进度"""
    # 实时计算已用时间
    stats = dict(_collect_status["stats"])
    if stats.get("start_time") and _collect_status["running"]:
        try:
            start = datetime.datetime.fromisoformat(stats["start_time"])
            stats["elapsed"] = (datetime.datetime.now() - start).total_seconds()
            # 实时预估剩余时间
            processed = stats.get("processed_prs", 0)
            total = stats.get("total_prs", 0)
            if processed > 1 and total > 0:
                stats["estimated_remaining"] = round(stats["elapsed"] / processed * (total - processed))
        except Exception:
            pass

    return JSONResponse({
        "running": _collect_status["running"],
        "done": _collect_status["done"],
        "error": _collect_status["error"],
        "progress": _collect_status["progress"][-80:],
        "progress_total": len(_collect_status["progress"]),
        "result": _collect_status["result"],
        "stats": stats,
    })


@app.get("/api/export/excel")
async def api_export_excel():
    """导出当前数据为 Excel 文件并下载"""
    if not _app_data["comments"] and not _app_data["summaries"]:
        return JSONResponse({"ok": False, "error": "暂无数据，请先采集"}, status_code=400)

    try:
        from excel_exporter import export_to_excel

        tmpdir = BASE_DIR / "output"
        tmpdir.mkdir(parents=True, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        filepath = tmpdir / f"PR评论导出_{ts}.xlsx"

        export_to_excel(_app_data["comments"], _app_data["summaries"], str(filepath))

        data = filepath.read_bytes()
        filename = f"PR评论导出_{ts}.xlsx"
        from urllib.parse import quote
        headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"}
        return StreamingResponse(io.BytesIO(data),
                                 media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                 headers=headers)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JSONResponse({"ok": False, "error": f"导出失败: {e}"}, status_code=500)


@app.get("/api/overview")
async def api_overview():
    comments = _app_data["comments"]
    summaries = _app_data["summaries"]

    total_repos = len(summaries)
    total_md = sum(s.md_file_count for s in summaries)
    total_prs = sum(s.pr_count for s in summaries)
    total_comments = len(comments)

    by_repo = _serialize_summaries(summaries)

    author_stats = {}
    for c in comments:
        a = c.comment_author or "未知"
        if a not in author_stats:
            author_stats[a] = {"total": 0, "resolved": 0, "unresolved": 0}
        author_stats[a]["total"] += 1
        if c.comment_resolved == "已解决":
            author_stats[a]["resolved"] += 1
        elif c.comment_resolved == "未解决":
            author_stats[a]["unresolved"] += 1

    repo_stats = {}
    for c in comments:
        r = c.repo_full_name
        if r not in repo_stats:
            repo_stats[r] = {"total": 0, "resolved": 0, "unresolved": 0}
        repo_stats[r]["total"] += 1
        if c.comment_resolved == "已解决":
            repo_stats[r]["resolved"] += 1
        elif c.comment_resolved == "未解决":
            repo_stats[r]["unresolved"] += 1

    resolved_count = sum(1 for c in comments if c.comment_resolved == "已解决")
    unresolved_count = sum(1 for c in comments if c.comment_resolved == "未解决")
    unknown_count = total_comments - resolved_count - unresolved_count

    return JSONResponse({
        "generated_at": _app_data["generated_at"],
        "totals": {
            "repos": total_repos,
            "md_files": total_md,
            "prs": total_prs,
            "comments": total_comments,
            "resolved": resolved_count,
            "unresolved": unresolved_count,
            "unknown": unknown_count,
        },
        "by_repo": by_repo,
        "by_author": [
            {"author": k, **v} for k, v in
            sorted(author_stats.items(), key=lambda x: x[1]["total"], reverse=True)
        ],
        "comment_distribution": [
            {"repo": k, **v} for k, v in
            sorted(repo_stats.items(), key=lambda x: x[1]["total"], reverse=True)
        ],
    })


@app.get("/api/comments")
async def api_comments(
    repo: str = "",
    author: str = "",
    resolved: str = "",
    keyword: str = "",
    branch: str = "",
    docBook: str = "",
    lang: str = "",
    mdFile: str = "",
    dateFrom: str = "",
    dateTo: str = "",
    page: int = 1,
    page_size: int = 50,
):
    comments = _app_data["comments"]

    filtered = comments
    # 筛选器支持多选（逗号分隔任一命中）与模糊匹配（不区分大小写、子串匹配）
    if repo:
        filtered = [c for c in filtered if _match_any(c.repo_full_name, repo)]
    if mdFile:
        filtered = [c for c in filtered if _match_any(c.md_file_path, mdFile)]
    if author:
        filtered = [c for c in filtered if _match_any(c.comment_author, author)]
    if branch:
        filtered = [c for c in filtered if _match_any(getattr(c, "pr_branch", ""), branch)]
    if docBook:
        filtered = [c for c in filtered if _match_any(getattr(c, "doc_book", ""), docBook)]
    if lang:
        filtered = [c for c in filtered if _match_any(getattr(c, "doc_lang", ""), lang)]
    if resolved:
        filtered = [c for c in filtered if _match_any(c.comment_resolved, resolved)]
    if dateFrom:
        filtered = [c for c in filtered if (c.comment_time or "") >= dateFrom]
    if dateTo:
        filtered = [c for c in filtered if (c.comment_time or "") <= dateTo]
    if keyword:
        kw = keyword.lower()
        filtered = [c for c in filtered
                     if kw in (c.comment_content or "").lower()
                     or kw in (c.pr_title or "").lower()
                     or kw in (c.md_file_path or "").lower()
                     or kw in (c.replies or "").lower()]

    total = len(filtered)
    start = (page - 1) * page_size
    end = start + page_size
    page_data = filtered[start:end]

    return JSONResponse({
        "total": total,
        "page": page,
        "page_size": page_size,
        "data": _serialize_comments(page_data),
    })


@app.get("/api/dashboard")
async def api_dashboard(
    repo: str = "",
    branch: str = "",
    docBook: str = "",
    lang: str = "",
    author: str = "",
    dateFrom: str = "",
    dateTo: str = "",
    resolved: str = "",
):
    """统计看板数据（支持全局筛选：仓/分支/文档名称/语言/作者/时间/状态，多选+模糊匹配）"""
    comments = _app_data["comments"]

    filtered = comments
    # 全维度筛选器（支持多选：逗号分隔任一命中；单项支持模糊匹配：不区分大小写、子串匹配）
    if repo:
        filtered = [c for c in filtered if _match_any(c.repo_full_name, repo)]
    if branch:
        filtered = [c for c in filtered if _match_any(getattr(c, "pr_branch", ""), branch)]
    if docBook:
        filtered = [c for c in filtered if _match_any(getattr(c, "doc_book", ""), docBook)]
    if lang:
        filtered = [c for c in filtered if _match_any(getattr(c, "doc_lang", ""), lang)]
    if author:
        filtered = [c for c in filtered if _match_any(c.comment_author, author)]
    if resolved:
        filtered = [c for c in filtered if _match_any(c.comment_resolved, resolved)]
    if dateFrom:
        filtered = [c for c in filtered if (c.comment_time or "") >= dateFrom]
    if dateTo:
        filtered = [c for c in filtered if (c.comment_time or "") <= dateTo]

    resolved_count = sum(1 for c in filtered if c.comment_resolved == "已解决")
    unresolved_count = sum(1 for c in filtered if c.comment_resolved == "未解决")
    unknown_count = len(filtered) - resolved_count - unresolved_count

    # 按仓库统计
    repo_stats = {}
    for c in filtered:
        r = c.repo_full_name
        if r not in repo_stats:
            repo_stats[r] = 0
        repo_stats[r] += 1
    by_repo = [{"repo_full_name": k, "comment_count": v} for k, v in
               sorted(repo_stats.items(), key=lambda x: x[1], reverse=True)]

    # 按评论人统计
    author_stats = {}
    for c in filtered:
        a = c.comment_author or "未知"
        if a not in author_stats:
            author_stats[a] = 0
        author_stats[a] += 1
    by_author = [{"author": k, "total": v} for k, v in
                 sorted(author_stats.items(), key=lambda x: x[1], reverse=True)]

    # 按月统计
    month_stats = {}
    for c in filtered:
        t = c.comment_time or ""
        month = t[:7] if len(t) >= 7 else "未知"
        if month not in month_stats:
            month_stats[month] = 0
        month_stats[month] += 1
    by_month = [{"month": k, "count": v} for k, v in
                sorted(month_stats.items())]

    # 按分支统计（需求2）：各分支的评论数/PR数/涉及仓数
    branch_stats = {}
    # 按文档名称统计（需求5）：每个文档的评论数/PR数/涉及仓数（多仓同文档合并）
    doc_stats = {}
    # 按语言统计（中英文区分）
    lang_stats = {}
    for c in filtered:
        b = getattr(c, "pr_branch", "") or "(未知分支)"
        st = branch_stats.setdefault(b, {"comment_count": 0, "prs": set(), "repos": set()})
        st["comment_count"] += 1
        st["prs"].add((c.repo_full_name, c.pr_number))
        st["repos"].add(c.repo_full_name)
        d = getattr(c, "doc_book", "") or "(未分类)"
        st2 = doc_stats.setdefault(d, {"comment_count": 0, "prs": set(), "repos": set()})
        st2["comment_count"] += 1
        st2["prs"].add((c.repo_full_name, c.pr_number))
        st2["repos"].add(c.repo_full_name)
        lg = getattr(c, "doc_lang", "") or "(未知)"
        st3 = lang_stats.setdefault(lg, {"comment_count": 0, "prs": set(), "repos": set()})
        st3["comment_count"] += 1
        st3["prs"].add((c.repo_full_name, c.pr_number))
        st3["repos"].add(c.repo_full_name)
    by_branch = [
        {"branch": k, "comment_count": v["comment_count"],
         "pr_count": len(v["prs"]), "repo_count": len(v["repos"])}
        for k, v in sorted(branch_stats.items(),
                           key=lambda x: x[1]["comment_count"], reverse=True)
    ]
    by_doc = [
        {"doc_book": k, "comment_count": v["comment_count"],
         "pr_count": len(v["prs"]), "repo_count": len(v["repos"])}
        for k, v in sorted(doc_stats.items(),
                           key=lambda x: x[1]["comment_count"], reverse=True)
    ]
    by_lang = [
        {"lang": k, "comment_count": v["comment_count"],
         "pr_count": len(v["prs"]), "repo_count": len(v["repos"])}
        for k, v in sorted(lang_stats.items(),
                           key=lambda x: x[1]["comment_count"], reverse=True)
    ]

    return JSONResponse({
        "totals": {
            "comments": len(filtered),
            "resolved": resolved_count,
            "unresolved": unresolved_count,
            "unknown": unknown_count,
        },
        "by_repo": by_repo,
        "by_author": by_author,
        "by_month": by_month,
        "by_branch": by_branch,
        "by_doc": by_doc,
        "by_lang": by_lang,
    })


@app.get("/api/filters")
async def api_filters(
    repo: str = "",
    branch: str = "",
    docBook: str = "",
    lang: str = "",
    author: str = "",
    resolved: str = "",
    mdFile: str = "",
    dateFrom: str = "",
    dateTo: str = "",
):
    """筛选选项联动：每个字段的候选值 = 按“其余字段已选条件”过滤后的数据中提取"""
    comments = _app_data["comments"]
    summaries = _app_data["summaries"]

    def apply_filters(items, exclude=None):
        flt = items
        if exclude != "repo" and repo:
            flt = [c for c in flt if _match_any(c.repo_full_name, repo)]
        if exclude != "mdFile" and mdFile:
            flt = [c for c in flt if _match_any(c.md_file_path, mdFile)]
        if exclude != "author" and author:
            flt = [c for c in flt if _match_any(c.comment_author, author)]
        if exclude != "resolved" and resolved:
            flt = [c for c in flt if _match_any(c.comment_resolved, resolved)]
        if exclude != "branch" and branch:
            flt = [c for c in flt if _match_any(getattr(c, "pr_branch", ""), branch)]
        if exclude != "docBook" and docBook:
            flt = [c for c in flt if _match_any(getattr(c, "doc_book", ""), docBook)]
        if exclude != "lang" and lang:
            flt = [c for c in flt if _match_any(getattr(c, "doc_lang", ""), lang)]
        if exclude != "date" and dateFrom:
            flt = [c for c in flt if (c.comment_time or "") >= dateFrom]
        if exclude != "date" and dateTo:
            flt = [c for c in flt if (c.comment_time or "") <= dateTo]
        return flt

    # 仓库为顶级维度，始终返回全量列表
    repos = list({s.repo_full_name for s in summaries})
    authors = sorted({c.comment_author for c in apply_filters(comments, "author") if c.comment_author})
    resolved_states = sorted({c.comment_resolved for c in apply_filters(comments, "resolved") if c.comment_resolved})
    branches = sorted({getattr(c, "pr_branch", "") for c in apply_filters(comments, "branch") if getattr(c, "pr_branch", "")})
    doc_books = sorted({getattr(c, "doc_book", "") for c in apply_filters(comments, "docBook") if getattr(c, "doc_book", "")})
    langs = sorted({getattr(c, "doc_lang", "") for c in apply_filters(comments, "lang") if getattr(c, "doc_lang", "")})
    files = sorted({c.md_file_path for c in apply_filters(comments, "mdFile")
                    if c.md_file_path and not c.md_file_path.startswith("(")})

    return JSONResponse({
        "repos": repos,
        "authors": authors,
        "resolved_states": resolved_states,
        "branches": branches,
        "doc_books": doc_books,
        "langs": langs,
        "files": files,
    })


def run_web_server(host: str = "127.0.0.1", port: int = 8080):
    import uvicorn
    print(f"\nWeb 界面已启动: http://{host}:{port}")
    print("按 Ctrl+C 停止服务\n")
    uvicorn.run(app, host=host, port=port, log_level="info")
