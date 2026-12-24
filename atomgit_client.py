"""
AtomGit (Gitee-compatible v5 API) 客户端
负责与 AtomGit API 交互，获取 PR 列表、PR 文件变更、PR 评论数据

AtomGit API 特性:
- API 基础路径: https://atomgit.com/api/v5/
- 认证: PRIVATE-TOKEN 请求头
- 分页: per_page + page 参数
- 评论类型: pr_comment(通用PR评论) / diff_comment(行内代码评审评论)
- diff_comment 含 diff_position(行号)、resolved(是否解决)、resolved_by(解决人)
- 评论不含文件路径，需通过PR文件列表交叉推断
"""

import time
import re
import requests
from urllib.parse import unquote
from typing import Optional
from urllib.parse import urlparse

ATOMGIT_API_BASE = "https://atomgit.com/api/v5"
PAGE_SIZE = 50
PAGE_LIMIT = 4  # 单个接口最多翻页数，防止超大PR卡死
REQUEST_DELAY = 0.1  # 秒，防止触发速率限制
REQUEST_TIMEOUT = 20  # 秒，单次请求超时
REQUEST_RETRIES = 2  # 单次请求重试次数

# ===== 固定采集目标（共8个：2个组织 + 6个单仓），可被 config.txt 的 orgs:/fixed_repos: 行覆盖 =====
DEFAULT_TARGET_ORGS = ["boostkit", "kunpengcompute"]
DEFAULT_TARGET_REPOS = [
    ("openeuler", "dpdk"),
    ("openeuler", "knet"),
    ("openeuler", "omnioperator"),
    ("openeuler", "omnistatestore"),
    ("openeuler", "omnistream"),
    ("openeuler", "libkperf"),
]


class AtomGitClient:
    def __init__(self, token: str = "", base_url: str = ATOMGIT_API_BASE):
        self.token = token
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        if token:
            self.session.headers.update({"PRIVATE-TOKEN": token})
        self.session.headers.update({
            "Accept": "application/json",
            "Content-Type": "application/json",
        })

    def _get_paginated(self, endpoint: str, params: dict = None) -> list:
        """分页获取结果（限制最多 PAGE_LIMIT 页，防卡死）"""
        results = []
        page = 1
        while page <= PAGE_LIMIT:
            q = {"page": page, "per_page": PAGE_SIZE}
            if params:
                q.update(params)
            url = f"{self.base_url}{endpoint}"
            for retry in range(REQUEST_RETRIES + 1):
                try:
                    resp = self.session.get(url, params=q, timeout=REQUEST_TIMEOUT)
                    if resp.status_code == 404:
                        return results
                    if resp.status_code == 401:
                        print(f"[WARN] AtomGit API 返回401: Token无效或已过期，请清除Token匿名访问或更新Token: {url}")
                        return results
                    if resp.status_code == 400 and "private-token" in resp.text.lower():
                        return results
                    resp.raise_for_status()
                    data = resp.json()
                    if not data:
                        return results
                    if isinstance(data, list):
                        results.extend(data)
                        if len(data) < PAGE_SIZE:
                            return results
                    else:
                        return results
                    page += 1
                    time.sleep(REQUEST_DELAY)
                    break
                except (requests.exceptions.Timeout, requests.exceptions.ReadTimeout):
                    if retry < REQUEST_RETRIES:
                        time.sleep(0.5)
                    else:
                        return results
                except requests.exceptions.HTTPError:
                    if resp.status_code == 404:
                        return results
                    if resp.status_code in (403, 429):
                        # 限流：较长退避重试（10s/20s），重试仍失败则抛异常（由调用方记为失败，勿静默当空数据）
                        if retry < REQUEST_RETRIES:
                            time.sleep(10 * (retry + 1))
                            continue
                        raise RuntimeError(
                            f"AtomGit API限流({resp.status_code}): {url}")
                    return results
                except Exception:
                    if retry < REQUEST_RETRIES:
                        time.sleep(0.5)
                    else:
                        return results
        return results

    def get_repo_info(self, owner: str, repo: str) -> Optional[dict]:
        """获取仓库信息。401返回auth_error标记（Token失效），404返回None（仓库不存在）"""
        endpoint = f"/repos/{owner}/{repo}"
        try:
            resp = self.session.get(f"{self.base_url}{endpoint}", timeout=REQUEST_TIMEOUT)
            if resp.status_code == 404:
                return None
            if resp.status_code == 401:
                return {"full_name": f"{owner}/{repo}", "auth_error": True}
            if resp.status_code == 400 and "private-token" in resp.text.lower():
                return {"full_name": f"{owner}/{repo}", "needs_auth": True}
            resp.raise_for_status()
            return resp.json()
        except Exception:
            return None

    def get_all_prs(self, owner: str, repo: str, state: str = "all") -> list:
        """获取仓库所有PR"""
        endpoint = f"/repos/{owner}/{repo}/pulls"
        return self._get_paginated(endpoint, {"state": state})

    def get_org_repos(self, org: str) -> list:
        """获取组织下所有公开仓库（排除私有仓库）"""
        endpoint = f"/orgs/{org}/repos"
        all_repos = []
        page = 1
        while page <= 20:  # 最多20页
            q = {"page": page, "per_page": PAGE_SIZE}
            url = f"{self.base_url}{endpoint}"
            try:
                resp = self.session.get(url, params=q, timeout=REQUEST_TIMEOUT)
                if resp.status_code != 200:
                    break
                data = resp.json()
                if not data:
                    break
                for r in data:
                    if not r.get("private", False) and not r.get("internal", False):
                        all_repos.append({
                            "owner": r.get("namespace", {}).get("path", org),
                            "name": r.get("name", r.get("path", "")),
                            "full_name": r.get("full_name", ""),
                            "description": r.get("description", ""),
                            "fork": r.get("fork", False),
                        })
                if len(data) < PAGE_SIZE:
                    break
                page += 1
                time.sleep(REQUEST_DELAY)
            except Exception:
                break
        return all_repos

    def get_pr_files(self, owner: str, repo: str, pr_index: int) -> list:
        """获取PR变更的文件列表"""
        endpoint = f"/repos/{owner}/{repo}/pulls/{pr_index}/files"
        return self._get_paginated(endpoint)

    def get_pr_review_comments(self, owner: str, repo: str, pr_index: int) -> list:
        """
        获取PR的所有评论（含通用评论和行内评审评论）
        AtomGit v5 API 统一通过此端点返回，通过 comment_type 区分类型
        """
        endpoint = f"/repos/{owner}/{repo}/pulls/{pr_index}/comments"
        return self._get_paginated(endpoint)

    def get_dir_contents(self, owner: str, repo: str, path: str = "docs", ref: str = "") -> Optional[list]:
        """获取指定目录的文件列表（匿名可访问，用于拉取 docs/ 导航文件）；失败返回 None"""
        endpoint = f"/repos/{owner}/{repo}/contents/{path.strip('/')}"
        try:
            params = {"ref": ref} if ref else None
            resp = self.session.get(f"{self.base_url}{endpoint}", params=params,
                                     timeout=REQUEST_TIMEOUT)
            if resp.status_code != 200:
                return None
            data = resp.json()
            return data if isinstance(data, list) else None
        except Exception:
            return None

    def get_file_content(self, owner: str, repo: str, path: str, ref: str = "") -> Optional[str]:
        """获取文本文件内容（base64 自动解码，用于导航文件）；失败返回 None"""
        endpoint = f"/repos/{owner}/{repo}/contents/{path.strip('/')}"
        try:
            params = {"ref": ref} if ref else None
            resp = self.session.get(f"{self.base_url}{endpoint}", params=params,
                                     timeout=REQUEST_TIMEOUT)
            if resp.status_code != 200:
                return None
            info = resp.json()
            if isinstance(info, dict) and info.get("encoding") == "base64" and info.get("content"):
                import base64
                return base64.b64decode(info["content"]).decode("utf-8", errors="replace")
            return None
        except Exception:
            return None

    def test_connection(self) -> bool:
        """测试API连通性"""
        try:
            resp = self.session.get(f"{self.base_url}/user", timeout=10)
            return resp.status_code == 200
        except Exception:
            return False


def parse_repo_list(config_path: str) -> tuple[str, list[tuple[str, str]]]:
    """解析配置文件，返回 (token, [(owner, repo), ...])（跳过 orgs:/fixed_repos:/token: 等固定目标配置行）"""
    token = ""
    repos = []
    with open(config_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            low = line.lower()
            if low.startswith("token:"):
                token = line.split(":", 1)[1].strip()
                continue
            if low.startswith(("orgs:", "fixed_repos:")):
                continue  # 固定目标配置行由 parse_fixed_targets 处理
            if "://" in line:
                parsed = urlparse(line)
                path_parts = [p for p in parsed.path.split("/") if p]
                if len(path_parts) >= 2:
                    owner, repo = path_parts[0], path_parts[1]
                    repos.append((owner, repo))
            elif "/" in line:
                parts = line.split("/")
                if len(parts) >= 2:
                    owner, repo = parts[0].strip(), parts[1].strip()
                    repos.append((owner, repo))
    return token, repos


def parse_fixed_targets(config_path: str) -> tuple[str, list, list]:
    """
    解析固定采集目标：返回 (token, [org名, ...], [(owner, repo), ...])
    读取 config.txt 的 orgs:/fixed_repos: 行；缺失时使用内置默认值
    （组织 boostkit、kunpengcompute 全部仓库 + openeuler 下 6 个单仓）
    """
    token = ""
    cfg_orgs, cfg_repos = None, None
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                low = line.lower()
                if low.startswith("token:"):
                    token = line.split(":", 1)[1].strip()
                elif low.startswith("orgs:"):
                    cfg_orgs = [x for x in line.split(":", 1)[1].replace(",", " ").split() if x]
                elif low.startswith("fixed_repos:"):
                    cfg_repos = []
                    for item in line.split(":", 1)[1].replace(",", " ").split():
                        parts = item.rstrip("/").split("/")
                        if len(parts) >= 2 and parts[0] and parts[1]:
                            cfg_repos.append((parts[0], parts[1]))
    except Exception:
        pass
    orgs = cfg_orgs if cfg_orgs else list(DEFAULT_TARGET_ORGS)
    repos = cfg_repos if cfg_repos else list(DEFAULT_TARGET_REPOS)
    return token, orgs, repos


def is_md_target_file(file_path: str) -> bool:
    """
    判断文件是否为目标 md 文件：
    - README.md（任意目录层级）
    - docs/ 目录下的所有 .md 文件
    """
    if not file_path:
        return False
    lower = file_path.lower().replace("\\", "/")
    if lower.endswith("readme.md"):
        return True
    if lower.endswith(".md") and "/docs/" in lower:
        return True
    if lower.startswith("docs/") and lower.endswith(".md"):
        return True
    return False


def is_md_file(file_path: str) -> bool:
    """判断是否为 .md 文件"""
    return bool(file_path) and file_path.lower().endswith(".md")


def extract_file_path_from_reply(comment: dict) -> str:
    """尝试从评论的回复中提取文件路径"""
    replies = comment.get("reply", [])
    for reply in replies:
        body = reply.get("body", "")
        if "filePath=" in body:
            m = re.search(r"filePath=([^&\s#]+)", body)
            if m:
                return unquote(m.group(1))
    return ""
