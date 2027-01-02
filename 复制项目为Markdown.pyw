# -*- coding: utf-8 -*-
"""把自己的 GitHub 项目整理成文本 / Markdown，支持复制到剪贴板或导出为文件。

流程：
1. 首次运行填入 GitHub Token，验证通过后只保存在本目录的 token.txt；
2. 主界面可一键复制到剪贴板，也可勾选 MD / txt 后导出为文件（弹出另存为窗口选路径）；
3. 可勾选「同时输出项目目录」（固定只输出一层根目录，层数不可指定；目录行排在项目块最后），开头固定附用户名与个人简介；
4. 可勾选「复制是否有发布版」：对每个仓库读取 GitHub Releases，有发布版的仓库另起一行输出
   「有发布版X个:名称 -- 提交日期」（X 取仓库真实发布版总数，默认只列最新 3 个，日期取发布版发布时间，本机时区），位于目录行之前；
5. 「检查泄露风险」支持沿用或临时输入 Token，逐个仓库只读检查 .git 残留、敏感文件、Token 与隐私，
   全程显示总进度、当前仓库进度、实时日志与脱敏报告。

只使用 Python 标准库，只访问 GitHub 的只读接口：
- GET /user（验证 Token、读取用户名与 bio）
- GET /user/repos（读取当前账号名下的仓库）
- GET /repos/{owner}/{repo}/git/trees/...（读取根目录一层或完整文件树）
- GET /repos/{owner}/{repo}/git/blobs/{sha}（泄露检查中按需读取小体积文本内容）
- GET /repos/{owner}/{repo}/releases（勾选「复制是否有发布版」时读取发布版列表）
"""

from __future__ import annotations

import base64
import bisect
import json
import os
import queue
import re
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText
from typing import Any, Callable, Dict, List, Optional, Tuple

APP_TITLE = "GitHub 项目 → Markdown"
API_ROOT = "https://api.github.com"
TOKEN_FILE = Path(__file__).resolve().parent / "token.txt"
# 另存为窗口默认打开的目录；换机器不存在该目录时会自动回退到桌面或脚本目录。
PREFERRED_EXPORT_DIR = Path(r"C:\Users\Administrator\Desktop\工作区(测试别动)\复制项目为Markdown")
REQUEST_TIMEOUT = 25
PER_PAGE = 100
MAX_PAGES = 100
# 「复制是否有发布版」最多列出最新几个发布版（总数仍按仓库真实发布版数量显示）
RELEASE_KEEP = 3

# 泄露检查参数：单文件与单仓库扫描上限，避免大仓库把 API 额度打满
SCAN_MAX_FILE_BYTES = 512 * 1024
SCAN_MAX_FILES_PER_REPO = 150
SCAN_MAX_PER_RULE = 5

# 颜色与字体（界面保持极简）
BG = "#F3F5F9"
CARD = "#FFFFFF"
BORDER = "#E5E7EB"
TEXT = "#111827"
MUTED = "#6B7280"
PRIMARY = "#2563EB"
PRIMARY_ACTIVE = "#1D4ED8"
PRIMARY_DISABLED = "#93C5FD"
DANGER = "#DC2626"
SUCCESS = "#15803D"
WARN = "#B45309"


class AppError(Exception):
    """可以直接展示给用户的错误，可附带 HTTP 状态码。"""

    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


class AuthError(AppError):
    """Token 无效、过期或被撤销（HTTP 401）。"""


class RateLimitError(AppError):
    """触发了 GitHub 接口限流（HTTP 403/429）。"""


# ---------------------------------------------------------------------------
# Token 本地读写
# ---------------------------------------------------------------------------

def normalize_token(raw: str) -> str:
    """去掉首尾空白、BOM 以及可能误粘贴的 Bearer 前缀。"""
    token = (raw or "").strip().lstrip("\ufeff").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return token


def load_token(path: Path) -> str:
    try:
        return normalize_token(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError):
        return ""


def save_token(path: Path, token: str) -> None:
    path.write_text(token, encoding="utf-8")
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def remove_token(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# GitHub 只读接口
# ---------------------------------------------------------------------------

def _api_error_message(body: bytes) -> str:
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except (ValueError, UnicodeError):
        return ""
    if isinstance(data, dict):
        return str(data.get("message") or "").strip()
    return ""


def _request_json_ex(url: str, token: str) -> Tuple[Any, Dict[str, str]]:
    """发起一次只读 GET 请求，返回 (JSON 数据, 小写键的响应头)，并把底层异常转换成中文提示。"""
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "github-repos-md-copier/1.0",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            raw = response.read()
            response_headers = {str(k).lower(): str(v) for k, v in (response.headers or {}).items()}
    except urllib.error.HTTPError as exc:
        body = b""
        try:
            body = exc.read()
        except Exception:
            pass
        message = _api_error_message(body)
        headers = exc.headers or {}
        if exc.code == 401:
            raise AuthError("Token 无效、已过期或已被撤销。", status=401) from None
        if exc.code in (403, 429):
            remaining = str(headers.get("x-ratelimit-remaining") or "").strip()
            if exc.code == 429 or remaining == "0" or "rate limit" in message.lower():
                reset_hint = ""
                reset = str(headers.get("x-ratelimit-reset") or "").strip()
                if reset.isdigit():
                    try:
                        reset_at = datetime.fromtimestamp(int(reset)).strftime("%H:%M")
                        reset_hint = "（约 %s 恢复）" % reset_at
                    except (OverflowError, OSError, ValueError):
                        pass
                raise RateLimitError("已触发 GitHub 接口限流，请稍后再试%s。" % reset_hint, status=exc.code) from None
            detail = "：%s" % message if message else "，请检查 Token 权限。"
            raise AppError("GitHub 拒绝访问（403）%s" % detail, status=403) from None
        detail = "：%s" % message if message else "。"
        raise AppError("GitHub 接口返回错误（%s）%s" % (exc.code, detail), status=exc.code) from None
    except urllib.error.URLError:
        raise AppError("网络连接失败，请检查网络后重试。") from None
    except (TimeoutError, OSError):
        raise AppError("网络请求超时，请检查网络后重试。") from None

    try:
        return json.loads(raw.decode("utf-8")), response_headers
    except (ValueError, UnicodeError):
        raise AppError("GitHub 返回了无法解析的数据，请稍后重试。") from None


def _request_json(url: str, token: str) -> Any:
    """发起一次只读 GET 请求，只返回 JSON 数据。"""
    return _request_json_ex(url, token)[0]


def validate_token(token: str) -> str:
    """调用 GET /user 验证 Token，返回登录名。"""
    data = _request_json(API_ROOT + "/user", token)
    login = str(data.get("login") or "").strip() if isinstance(data, dict) else ""
    if not login:
        raise AppError("GitHub 返回的账号信息不完整，请稍后重试。")
    return login


def fetch_all_repos(token: str) -> List[Dict[str, Any]]:
    """分页读取当前 Token 对应用户名下的全部仓库（含可见的私有仓库）。"""
    repos: List[Dict[str, Any]] = []
    seen = set()
    for page in range(1, MAX_PAGES + 1):
        query = urllib.parse.urlencode(
            {
                "affiliation": "owner",
                "visibility": "all",
                "sort": "pushed",
                "direction": "desc",
                "per_page": PER_PAGE,
                "page": page,
            }
        )
        batch = _request_json("%s/user/repos?%s" % (API_ROOT, query), token)
        if not isinstance(batch, list):
            raise AppError("GitHub 返回的数据格式不符合预期，请稍后重试。")
        if not batch:
            break
        for repo in batch:
            if not isinstance(repo, dict):
                continue
            key = repo.get("id")
            if key is None:
                key = repo.get("full_name") or repo.get("name")
            if key in seen:
                continue
            seen.add(key)
            repos.append(repo)
        if len(batch) < PER_PAGE:
            break
    return repos


def fetch_user_profile(token: str) -> Dict[str, str]:
    """读取当前 Token 对应用户的用户名、昵称与个人简介（bio）。"""
    data = _request_json(API_ROOT + "/user", token)
    if not isinstance(data, dict):
        raise AppError("GitHub 返回的用户信息格式不符合预期，请稍后重试。")
    return {
        "login": str(data.get("login") or "").strip(),
        "name": str(data.get("name") or "").strip(),
        "bio": " ".join(str(data.get("bio") or "").split()),
        "html_url": str(data.get("html_url") or "").strip(),
        "created_at": str(data.get("created_at") or "").strip(),
    }


def _repo_api_path(repo: Dict[str, Any]) -> str:
    full_name = str(repo.get("full_name") or "").strip().strip("/")
    if not full_name or "/" not in full_name:
        owner = repo.get("owner") if isinstance(repo.get("owner"), dict) else {}
        login = str(owner.get("login") or "").strip()
        name = str(repo.get("name") or "").strip()
        if not login or not name:
            raise AppError("仓库信息缺少名称，无法定位目录。")
        full_name = "%s/%s" % (login, name)
    return urllib.parse.quote(full_name, safe="/")


def _fetch_repo_tree(repo: Dict[str, Any], token: str, recursive: bool) -> Dict[str, Any]:
    branch = str(repo.get("default_branch") or "main").strip() or "main"
    url = "%s/repos/%s/git/trees/%s" % (
        API_ROOT,
        _repo_api_path(repo),
        urllib.parse.quote(branch, safe="/"),
    )
    if recursive:
        url += "?recursive=1"
    data = _request_json(url, token)
    if not isinstance(data, dict):
        raise AppError("GitHub 返回的目录数据格式不符合预期。")
    return data


def fetch_repo_root_entries(repo: Dict[str, Any], token: str) -> List[str]:
    """只读取默认分支根目录下的第一层条目（目录名后带 /），不向下递归。"""
    data = _fetch_repo_tree(repo, token, recursive=False)
    tree = data.get("tree")
    if not isinstance(tree, list):
        return []
    names: List[str] = []
    for item in tree:
        if not isinstance(item, dict):
            continue
        name = str(item.get("path") or "").strip()
        if not name:
            continue
        names.append(name + "/" if item.get("type") == "tree" else name)
    # 目录排前面，同类按名称排序，方便阅读
    names.sort(key=lambda s: (not s.endswith("/"), s.lower()))
    return names


def _link_last_page(link_header: str) -> int:
    """从 GitHub 分页响应头 Link 中解析 rel="last" 的页码，解析不到返回 0。"""
    for part in (link_header or "").split(","):
        if 'rel="last"' in part:
            match = re.search(r"[?&]page=(\d+)", part)
            if match:
                return int(match.group(1))
    return 0


def fetch_repo_releases(
    repo: Dict[str, Any], token: str, keep: int = RELEASE_KEEP
) -> Dict[str, Any]:
    """读取仓库发布版列表（只读）：返回 {"total": 仓库发布版总数, "items": [{"name","date"}...]}。

    只保留最新 keep 个用于展示；一次请求取 100 个，若发布版超过 100 个再补查最后一页来核准总数。
    """
    base = "%s/repos/%s/releases" % (API_ROOT, _repo_api_path(repo))
    batch, headers = _request_json_ex(base + "?per_page=100", token)
    if not isinstance(batch, list):
        raise AppError("GitHub 返回的发布版数据格式不符合预期。")
    # 有推送权限的 Token 会拿到未发布的草稿，草稿不算已发布版本；先剔除草稿再截取最新 keep 个
    published = [r for r in batch if isinstance(r, dict) and not r.get("draft")]
    total = len(published)
    link = headers.get("link", "")
    if len(batch) >= 100 and 'rel="next"' in link:
        last_page = _link_last_page(link)
        if last_page > 1:
            tail, _ = _request_json_ex("%s?per_page=100&page=%d" % (base, last_page), token)
            if isinstance(tail, list):
                tail_published = sum(1 for r in tail if isinstance(r, dict) and not r.get("draft"))
                total = (last_page - 1) * 100 + tail_published
                total = max(total, len(published))

    items: List[Dict[str, str]] = []
    for release in published[: max(1, keep)]:
        if not isinstance(release, dict):
            continue
        name = _clean_inline(release.get("name")) or _clean_inline(release.get("tag_name")) or "未命名"
        # 提交日期口径：发布版的发布时间（published_at），缺失时退回创建时间（created_at）
        published = _parse_github_time(release.get("published_at") or release.get("created_at"))
        date_text = published.astimezone().strftime("%Y-%m-%d") if published is not None else "未知"
        items.append({"name": name, "date": date_text})
    return {"total": max(total, len(items)), "items": items}


# ---------------------------------------------------------------------------
# Markdown 格式化
# ---------------------------------------------------------------------------

def _clean_inline(value: Any) -> str:
    """把字段压成单行，避免描述里的换行撑破约定格式。"""
    return " ".join(str(value or "").split())


def _parse_github_time(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _dir_note_or_list(repo: Dict[str, Any]) -> Tuple[Optional[List[str]], str]:
    """取出 worker 预取的目录结果：返回 (目录名列表, 备注文本)。"""
    value = repo.get("_root_entries")
    if isinstance(value, list):
        return [str(v) for v in value], ""
    if isinstance(value, str) and value.strip():
        return None, value.strip()
    return None, "未获取"


def _release_note(repo: Dict[str, Any]) -> Optional[str]:
    """取出 worker 预取的发布版结果，拼成一行「有发布版X个:名称 -- 日期」。

    返回 None 表示该项目不输出该行（没有发布版或未获取）。
    """
    info = repo.get("_releases")
    if not isinstance(info, dict):
        return None
    error = info.get("error")
    if isinstance(error, str) and error.strip():
        return "有发布版:获取失败：%s" % _clean_inline(error)
    items = info.get("items")
    if not isinstance(items, list):
        return None
    parts: List[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = _clean_inline(item.get("name")) or "未命名"
        date_text = _clean_inline(item.get("date")) or "未知"
        parts.append("%s -- %s" % (name, date_text))
    if not parts:
        return None
    total = info.get("total")
    if not isinstance(total, int) or isinstance(total, bool) or total < len(parts):
        total = len(parts)
    return "有发布版%d个:%s" % (total, "；".join(parts))


def format_repo(
    repo: Dict[str, Any], include_dirs: bool = False, include_releases: bool = False
) -> str:
    """纯文本条目：默认每个项目 4 行；勾选目录追加项目目录行，勾选发布版追加发布版行。"""
    return "\n".join(
        format_repo_lines(repo, include_dirs=include_dirs, include_releases=include_releases)
    )


def format_repo_lines(
    repo: Dict[str, Any], include_dirs: bool = False, include_releases: bool = False
) -> Tuple[str, ...]:
    name = _clean_inline(repo.get("name")) or "未命名"
    description = _clean_inline(repo.get("description")) or "无"

    topics = repo.get("topics")
    if isinstance(topics, list):
        tags = ",".join(tag for tag in (_clean_inline(item) for item in topics) if tag)
    else:
        tags = ""
    tags = tags or "无"

    license_info = repo.get("license")
    spdx = ""
    if isinstance(license_info, dict):
        spdx = _clean_inline(license_info.get("spdx_id"))
    if not spdx or spdx.upper() == "NOASSERTION":
        spdx = "未声明"

    stars = repo.get("stargazers_count")
    if isinstance(stars, int) and not isinstance(stars, bool) and stars >= 0:
        star_text = str(stars)
    else:
        star_text = "0"

    created = _parse_github_time(repo.get("created_at"))
    first = created.astimezone().strftime("%Y-%m-%d") if created is not None else "未知"

    pushed = _parse_github_time(
        repo.get("pushed_at") or repo.get("updated_at") or repo.get("created_at")
    )
    recent = pushed.astimezone().strftime("%Y-%m-%d") if pushed is not None else "未知"

    lines = [
        "项目名: %s" % name,
        "项目描述: %s" % description,
        "项目标签: %s" % tags,
        "项目star: %s 协议: %s 首次提交: %s 最近更改: %s" % (star_text, spdx, first, recent),
    ]
    if include_releases:
        release_line = _release_note(repo)
        if release_line:
            lines.append(release_line)
    if include_dirs:
        entries, note = _dir_note_or_list(repo)
        if entries is not None:
            lines.append("项目目录（一层）: %s" % ("、".join(entries) if entries else "空目录"))
        else:
            lines.append("项目目录（一层）: %s" % note)
    return tuple(lines)


def _escape_md(text: str) -> str:
    """转义会破坏 Markdown 行内结构的字符，保留中文与常见标点。"""
    for ch in ("\\", "`", "*", "_", "[", "]", "<", ">"):
        text = text.replace(ch, "\\" + ch)
    return text


def _repo_stars(repo: Dict[str, Any]) -> int:
    stars = repo.get("stargazers_count")
    if isinstance(stars, int) and not isinstance(stars, bool) and stars >= 0:
        return stars
    return 0


def _account_created_date(profile: Optional[Dict[str, str]]) -> str:
    info = profile or {}
    created = _parse_github_time(info.get("created_at"))
    return created.astimezone().strftime("%Y-%m-%d") if created is not None else ""


def _summary_line(repos: List[Dict[str, Any]]) -> str:
    total_stars = sum(_repo_stars(repo) for repo in repos)
    if repos:
        min_repo = min(repos, key=_repo_stars)
        max_repo = max(repos, key=_repo_stars)
        min_part = "%s(%d)" % (_clean_inline(min_repo.get("name")) or "未命名", _repo_stars(min_repo))
        max_part = "%s(%d)" % (_clean_inline(max_repo.get("name")) or "未命名", _repo_stars(max_repo))
    else:
        min_part = max_part = "无"
    return "总项目数:%d ;总star:%d;star最多/少:%s/%s" % (
        len(repos), total_stars, min_part, max_part
    )


def format_markdown(
    repos: List[Dict[str, Any]],
    include_dirs: bool = False,
    profile: Optional[Dict[str, str]] = None,
    include_releases: bool = False,
    include_summary: bool = False,
) -> str:
    """真正的 Markdown 文档：个人信息头部 + 一级标题 + 每个项目二级标题与无序列表。"""
    info = profile or {}
    login = _clean_inline(info.get("login")) or "未知"
    created_text = _account_created_date(info)
    login_text = "%s（账号创建时间：%s）" % (_escape_md(login), created_text) if created_text else _escape_md(login)
    bio = _clean_inline(info.get("bio")) or "无"
    lines = [
        "# GitHub 项目汇总",
        "",
        "- 用户名：%s" % login_text,
        "- GitHub 个人简介：%s" % _escape_md(bio),
        "- 导出时间：%s" % datetime.now().strftime("%Y-%m-%d %H:%M"),
        "- 项目数量：%d" % len(repos),
    ]
    for repo in repos:
        name = _clean_inline(repo.get("name")) or "未命名"
        description = _clean_inline(repo.get("description")) or "无"

        topics = repo.get("topics")
        if isinstance(topics, list):
            tag_items = [
                "`%s`" % _md_inline_code(_clean_inline(item))
                for item in topics
                if _clean_inline(item)
            ]
        else:
            tag_items = []
        tags_md = " ".join(tag_items) if tag_items else "无"

        license_info = repo.get("license")
        spdx = _clean_inline(license_info.get("spdx_id")) if isinstance(license_info, dict) else ""
        if not spdx or spdx.upper() == "NOASSERTION":
            spdx = "未声明"

        stars = repo.get("stargazers_count")
        star_text = str(stars) if isinstance(stars, int) and not isinstance(stars, bool) and stars >= 0 else "0"

        created = _parse_github_time(repo.get("created_at"))
        first = created.astimezone().strftime("%Y-%m-%d") if created is not None else "未知"

        pushed = _parse_github_time(
            repo.get("pushed_at") or repo.get("updated_at") or repo.get("created_at")
        )
        recent = pushed.astimezone().strftime("%Y-%m-%d") if pushed is not None else "未知"

        lines += [
            "",
            "---",
            "",
            "## %s" % _escape_md(name),
            "",
            "- **项目描述**：%s" % _escape_md(description),
            "- **项目标签**：%s" % tags_md,
            "- **项目 Star**：%s" % star_text,
            "- **协议**：%s" % _escape_md(spdx),
            "- **首次提交**：%s" % first,
            "- **最近更改**：%s" % recent,
        ]
        if include_releases:
            release_line = _release_note(repo)
            if release_line:
                # 另起一行单独成段（前后空一行），避免被 Markdown 并入相邻的列表项；目录行排在最后
                lines += ["", _escape_md(release_line)]
                if include_dirs:
                    lines.append("")
        if include_dirs:
            entries, note = _dir_note_or_list(repo)
            if entries is not None:
                lines.append("- **目录（仅一层）**：共 %d 项" % len(entries))
                for entry in entries:
                    lines.append("  - `%s`" % _md_inline_code(entry))
            else:
                lines.append("- **目录（仅一层）**：%s" % _escape_md(note))
    if include_summary:
        lines += ["", _summary_line(repos)]
    return "\n".join(lines) + "\n"


def format_plain_text(
    repos: List[Dict[str, Any]],
    include_dirs: bool = False,
    profile: Optional[Dict[str, str]] = None,
    include_releases: bool = False,
    include_summary: bool = False,
) -> str:
    """开头为用户名与个人简介，之后每个项目一个四行（或含目录/发布版）文本块。"""
    info = profile or {}
    login = _clean_inline(info.get("login")) or "未知"
    created_text = _account_created_date(info)
    login_text = "%s（账号创建时间：%s）" % (login, created_text) if created_text else login
    bio = _clean_inline(info.get("bio")) or "无"
    body = "\n\n".join(
        format_repo(repo, include_dirs=include_dirs, include_releases=include_releases)
        for repo in repos
    )
    header = "用户名: %s\n个人简介: %s" % (login_text, bio)
    text = header + ("\n\n" + body if body else "")
    if include_summary:
        text += "\n\n" + _summary_line(repos)
    return text + "\n"


def format_content(
    repos: List[Dict[str, Any]],
    fmt: str,
    include_dirs: bool = False,
    profile: Optional[Dict[str, str]] = None,
    include_releases: bool = False,
    include_summary: bool = False,
) -> str:
    if fmt == "md":
        return format_markdown(
            repos, include_dirs=include_dirs, profile=profile,
            include_releases=include_releases, include_summary=include_summary,
        )
    return format_plain_text(
        repos, include_dirs=include_dirs, profile=profile,
        include_releases=include_releases, include_summary=include_summary,
    )


def default_export_dir() -> Path:
    """另存为默认目录：优先主人指定目录，换电脑不存在时依次回退到桌面、脚本目录。"""
    candidates = [PREFERRED_EXPORT_DIR, Path.home() / "Desktop", Path(__file__).resolve().parent]
    for folder in candidates:
        try:
            if folder.is_dir():
                return folder
        except OSError:
            continue
    return Path.cwd()


def _md_inline_code(text: str) -> str:
    return text.replace("`", "")


# ---------------------------------------------------------------------------
# 泄露风险扫描（全程只读；报告与日志中的命中内容一律脱敏）
# ---------------------------------------------------------------------------

SCAN_SKIP_DIR_PARTS = {"node_modules", "__pycache__", ".venv", "venv", "site-packages"}
SCAN_BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tif", ".tiff", ".heic",
    ".mp3", ".mp4", ".wav", ".flac", ".avi", ".mov", ".mkv", ".webm", ".ogg",
    ".zip", ".tar", ".gz", ".tgz", ".7z", ".rar", ".bz2", ".xz",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".class", ".pyc", ".o", ".a", ".lib",
    ".woff", ".woff2", ".ttf", ".otf", ".eot", ".jar", ".war", ".apk", ".ipa",
    ".sqlite", ".db", ".sqlite3", ".wasm", ".psd", ".ai", ".blend", ".dat", ".map",
}
SCAN_LOCK_FILES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock",
    "pipfile.lock", "cargo.lock", "composer.lock", "gemfile.lock", "go.sum",
}
SCAN_PLACEHOLDER_WORDS = {
    "password", "passwd", "secret", "token", "apikey", "api_key", "changeme", "change_me",
    "example", "sample", "dummy", "test", "testing", "none", "null", "true", "false",
    "undefined", "your_token", "your_password", "your_api_key", "redacted", "placeholder",
}

# (规则名, 正则, 严重级别 high/info, 提取密钥值的分组下标)
_RAW_SECRET_RULES = [
    ("GitHub Token", r"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})", "high", 0),
    ("私钥内容", r"-----BEGIN (?:RSA |EC |OPENSSH |PGP |DSA |ENCRYPTED )?PRIVATE KEY-----", "high", 0),
    ("OpenAI / sk 密钥", r"(?<![A-Za-z0-9])sk-(?:ant-)?[A-Za-z0-9_-]{20,}", "high", 0),
    ("AWS Access Key", r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b", "high", 0),
    ("阿里云 AccessKey", r"\bLTAI[A-Za-z0-9]{12,}\b", "high", 0),
    ("Google API Key", r"\bAIza[0-9A-Za-z_-]{35}\b", "high", 0),
    ("Slack Token", r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b", "high", 0),
    ("Stripe 密钥", r"\b[rs]k_live_[0-9a-zA-Z]{16,}\b", "high", 0),
    ("JWT 令牌（可能为测试用途）", r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b", "info", 0),
    ("疑似硬编码密码/Token 赋值", r"(?i)(?<![A-Za-z0-9])(?:api[_-]?key|secret|token|password|passwd|access[_-]?key|auth[_-]?token)\b\s*[\"']?\s*[:=]\s*(?:[\"']([^\"'\s]{8,})[\"']|([^\s\"'#,;]{8,}))", "info", 1),
    ("疑似手机号（隐私）", r"(?<!\d)1[3-9]\d{9}(?!\d)", "info", 0),
    ("疑似身份证号（隐私）", r"(?<![0-9A-Za-z])[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?![0-9A-Za-z])", "info", 0),
]
SECRET_RULES = [
    (label, re.compile(pattern), severity, group)
    for label, pattern, severity, group in _RAW_SECRET_RULES
]


def mask_secret(value: str) -> str:
    """把命中的敏感串压成可辨认归属、但无法被滥用的脱敏文本。"""
    value = str(value or "")
    n = len(value)
    if n == 11 and value.isdigit():
        return value[:3] + "****" + value[-4:]
    if n == 18 and value[:17].isdigit():
        # 身份证中间 13 位（含出生日期）全部遮住
        return value[:3] + "*" * 13 + value[-2:]
    if n <= 6:
        return "*" * n
    if n < 16:
        return value[:2] + "*" * (n - 2)
    return value[:4] + "..." + value[-3:]


def _is_placeholder_value(value: str) -> bool:
    low = value.lower()
    if low in SCAN_PLACEHOLDER_WORDS or len(set(value)) <= 2:
        return True
    if any(marker in value for marker in ("${", "{{", "}}", "<your", "%s", "xxx", "XXX", "...", "***")):
        return True
    return low.startswith(("your_", "your-", "enter_", "replace_", "put_", "example"))


def find_git_dir_hits(paths: List[str]) -> List[Tuple[str, int]]:
    """找出文件树里所有 .git 目录/文件的位置，按 .git 前缀聚合避免刷屏。"""
    counts: Dict[str, int] = {}
    for path in paths:
        parts = path.split("/")
        if ".git" in parts:
            root = "/".join(parts[: parts.index(".git") + 1])
            counts[root] = counts.get(root, 0) + 1
    return sorted(counts.items())


def classify_sensitive_path(path: str) -> Optional[Tuple[str, str]]:
    """按文件名/路径判断敏感文件，返回 (级别 high/info, 说明)。"""
    name = path.rsplit("/", 1)[-1].lower()
    if name in (".env.example", ".env.sample", ".env.template", ".env.dist"):
        return None
    if name == ".env" or name.startswith(".env."):
        return ("high", "环境变量文件（.env）")
    if name == "token.txt":
        return ("high", "令牌文件 token.txt")
    if name in ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"):
        return ("high", "SSH 私钥文件")
    if name in (".netrc", ".npmrc", ".pypirc"):
        return ("high", "包管理/登录凭证配置（%s）" % name)
    if name.endswith((".pem", ".key", ".p12", ".pfx", ".keystore", ".jks")):
        return ("high", "密钥或证书文件（%s）" % name.rsplit(".", 1)[-1])
    if ("credential" in name or "secret" in name) and not any(
        tag in name for tag in ("example", "sample", "template", "mock", "test")
    ):
        return ("info", "敏感命名文件")
    return None


def is_content_candidate(entry: Dict[str, Any]) -> bool:
    """判断一个文件树条目是否值得拉取内容扫描（体积与扩展名过滤）。"""
    if entry.get("type") != "blob":
        return False
    path = str(entry.get("path") or "")
    if not path or not entry.get("sha"):
        return False
    parts = path.lower().split("/")
    if ".git" in parts or any(p in SCAN_SKIP_DIR_PARTS for p in parts[:-1]):
        return False
    try:
        size = int(entry.get("size") or 0)
    except (TypeError, ValueError):
        return False
    if size <= 0 or size > SCAN_MAX_FILE_BYTES:
        return False
    name = parts[-1]
    if name in SCAN_LOCK_FILES or name.endswith(".lock"):
        return False
    if name.endswith((".min.js", ".min.css")):
        return False
    dot = name.rfind(".")
    ext = name[dot:] if dot >= 0 else ""
    return ext not in SCAN_BINARY_EXTS


def select_scan_files(entries: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
    """按敏感程度挑选内容扫描文件，返回 (选中列表, 候选总数)。"""
    candidates = [e for e in entries if is_content_candidate(e)]

    def priority(entry: Dict[str, Any]) -> Tuple[int, str]:
        path = str(entry.get("path") or "").lower()
        name = path.rsplit("/", 1)[-1]
        ext = "." + name.rsplit(".", 1)[-1] if "." in name else ""
        if classify_sensitive_path(path) is not None or any(k in name for k in ("secret", "token", "password", "config")):
            rank = 0
        elif ext in (".json", ".yml", ".yaml", ".ini", ".cfg", ".conf", ".toml", ".properties", ".sh", ".pem", ".key"):
            rank = 1
        else:
            rank = 2
        return rank, path

    candidates.sort(key=priority)
    return candidates[:SCAN_MAX_FILES_PER_REPO], len(candidates)


def scan_text_for_secrets(text: str, path: str) -> List[Dict[str, Any]]:
    """对单个文本内容跑规则匹配，返回已脱敏的命中项。"""
    newline_positions = [m.start() for m in re.finditer("\n", text)]
    findings: List[Dict[str, Any]] = []
    for label, regex, severity, group_index in SECRET_RULES:
        seen_in_file = set()
        count = 0
        for match in regex.finditer(text):
            raw_value = match.group(group_index)
            if group_index != 0 and raw_value is None:
                raw_value = match.group(group_index + 1)
            if group_index != 0 and (not raw_value or _is_placeholder_value(raw_value)):
                continue
            preview = mask_secret(raw_value)
            key = (label, raw_value)
            if key in seen_in_file:
                continue
            seen_in_file.add(key)
            line_no = bisect.bisect_right(newline_positions, match.start()) + 1
            findings.append(
                {
                    "severity": severity,
                    "kind": label,
                    "path": path,
                    "line": line_no,
                    "preview": preview,
                }
            )
            count += 1
            if count >= SCAN_MAX_PER_RULE:
                break
    return findings


def _fetch_blob_text(repo: Dict[str, Any], sha: str, token: str) -> Optional[str]:
    url = "%s/repos/%s/git/blobs/%s" % (
        API_ROOT,
        _repo_api_path(repo),
        urllib.parse.quote(str(sha), safe=""),
    )
    data = _request_json(url, token)
    if not isinstance(data, dict):
        return None
    try:
        raw = base64.b64decode(str(data.get("content") or "").encode("ascii"), validate=False)
    except (ValueError, TypeError):
        return None
    if not raw or b"\x00" in raw[:8192]:
        return None
    return raw.decode("utf-8", "replace")


def scan_single_repo(
    repo: Dict[str, Any],
    token: str,
    progress_cb: Callable[[int, int, str], None],
    cancel_event: threading.Event,
) -> Dict[str, Any]:
    """检查单个仓库；AuthError / RateLimitError 向上抛出以便外层中止并汇总部分结果。"""
    full_name = str(repo.get("full_name") or repo.get("name") or "未知仓库")
    result: Dict[str, Any] = {
        "full_name": full_name,
        "html_url": str(repo.get("html_url") or ""),
        "is_private": bool(repo.get("private")),
        "status": "done",
        "error": "",
        "high": [],
        "info": [],
        "scanned_files": 0,
        "candidate_files": 0,
        "total_blobs": 0,
        "truncated_tree": False,
        "skipped_errors": 0,
        "skipped_by_limit": 0,
    }

    try:
        data = _fetch_repo_tree(repo, token, recursive=True)
    except (AuthError, RateLimitError):
        raise
    except AppError as exc:
        if exc.status == 409 or "empty" in str(exc).lower():
            result["status"] = "empty"
        else:
            result["status"] = "failed"
            result["error"] = str(exc)
        return result

    entries = data.get("tree") if isinstance(data.get("tree"), list) else []
    entries = [e for e in entries if isinstance(e, dict)]
    paths = [str(e.get("path") or "") for e in entries]
    result["total_blobs"] = sum(1 for e in entries if e.get("type") == "blob")
    result["truncated_tree"] = bool(data.get("truncated"))

    # 1. .git 目录残留（按前缀聚合）
    for git_root, count in find_git_dir_hits(paths):
        result["high"].append(
            {
                "kind": ".git 目录/文件残留",
                "path": git_root,
                "line": None,
                "preview": "该前缀下共 %d 个条目" % count,
            }
        )

    # 2. 敏感文件名（先记录文件名级发现，再扫文件内容）
    for e in entries:
        if e.get("type") != "blob":
            continue
        path = str(e.get("path") or "")
        hit = classify_sensitive_path(path)
        if hit is not None:
            severity, label = hit
            result[severity].append(
                {
                    "kind": label,
                    "path": path,
                    "line": None,
                    "preview": "敏感文件路径",
                }
            )

    # 3. 小体积文本文件内容扫描
    selected, candidate_total = select_scan_files(entries)
    result["candidate_files"] = candidate_total
    result["skipped_by_limit"] = max(0, candidate_total - len(selected))
    progress_cb(0, len(selected), "")

    for done, item in enumerate(selected):
        if cancel_event.is_set():
            result["status"] = "cancelled"
            break
        rel_path = str(item.get("path") or "")
        progress_cb(done, len(selected), rel_path)
        try:
            text = _fetch_blob_text(repo, str(item.get("sha")), token)
        except (AuthError, RateLimitError):
            raise
        except AppError:
            result["skipped_errors"] += 1
            continue
        if text is None:
            continue
        result["scanned_files"] += 1
        for hit in scan_text_for_secrets(text, rel_path):
            result[hit.pop("severity")].append(hit)

    return result


def build_scan_report(
    results: List[Dict[str, Any]],
    login: str,
    total_repos: int,
    started_at: float,
    cancelled: bool,
    abort_reason: str,
) -> str:
    """生成已脱敏的 Markdown 报告（报告本身不含完整密钥，可直接保存或转发核对）。"""
    high_total = sum(len(r["high"]) for r in results)
    info_total = sum(len(r["info"]) for r in results)
    has_incomplete = any(
        r["status"] in ("failed", "empty", "cancelled")
        or r["skipped_errors"]
        or r["truncated_tree"]
        or r.get("skipped_by_limit", 0)
        for r in results
    )
    if abort_reason:
        state_text = "中止（%s），以下为已完成部分的结果" % abort_reason
    elif cancelled:
        state_text = "已手动取消，以下为已完成部分的结果"
    elif has_incomplete:
        state_text = "扫描流程结束，但含未完整检查的仓库（见第三节）"
    else:
        state_text = "全部完成"

    elapsed = max(0, int(round(time.time() - started_at)))
    lines = [
        "# GitHub 仓库泄露风险检查报告",
        "",
        "- 检查账号：%s" % (login or "未知"),
        "- 生成时间：%s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "- 完成进度：%d / %d 个仓库（%s）" % (len(results), total_repos, state_text),
        "- 风险汇总：高危 %d 项 · 提示 %d 项" % (high_total, info_total),
        "- 检查用时：%d 分 %d 秒" % (elapsed // 60, elapsed % 60),
        "- 说明：本报告只读生成，命中的密钥/密码/号码均已脱敏；范围是各仓库默认分支当前文件树，不含历史提交记录。",
        "",
        "---",
        "",
        "## 一、发现风险的仓库",
        "",
    ]

    risky = [r for r in results if r["high"] or r["info"]]
    if not risky:
        lines.append("本次已检查的仓库中未发现高危或提示项。")
    for r in risky:
        vis = "私有" if r["is_private"] else "公开"
        lines += [
            "### %s（%s｜高危 %d / 提示 %d）" % (r["full_name"], vis, len(r["high"]), len(r["info"])),
            "",
            "- 链接：%s" % (r["html_url"] or "无"),
            "- 内容扫描：%d / %d 个候选文件（仓库共 %d 个文件%s）" % (
                r["scanned_files"],
                r["candidate_files"],
                r["total_blobs"],
                "，文件树被 GitHub 截断" if r["truncated_tree"] else "",
            ),
        ]
        for item in r["high"]:
            loc = "%s:%d" % (item["path"], item["line"]) if item.get("line") else item["path"]
            lines.append("- 【高危】%s｜位置：`%s`｜命中：`%s`" % (item["kind"], loc, item["preview"]))
        for item in r["info"]:
            loc = "%s:%d" % (item["path"], item["line"]) if item.get("line") else item["path"]
            lines.append("- 【提示】%s｜位置：`%s`｜命中：`%s`" % (item["kind"], loc, item["preview"]))
        if r["skipped_errors"]:
            lines.append("- 备注：有 %d 个文件拉取失败被跳过，本仓库内容覆盖不完整（其余已读文件已扫描）" % r["skipped_errors"])
        if r["truncated_tree"]:
            lines.append("- 备注：GitHub 文件树被截断，部分文件未纳入扫描，覆盖不完整。")
        if r.get("skipped_by_limit"):
            lines.append("- 备注：受单仓库内容抽检上限限制，有 %d 个候选文件未做内容扫描，覆盖不完整。" % r["skipped_by_limit"])
        if r["status"] == "cancelled":
            lines.append("- 备注：该仓库在内容扫描中途被取消，覆盖不完整。")
        lines.append("")

    clean = [
        r for r in results
        if r["status"] == "done" and not r["high"] and not r["info"]
        and not r["skipped_errors"] and not r["truncated_tree"]
        and not r.get("skipped_by_limit", 0)
    ]
    lines += ["---", "", "## 二、已完整检查且未发现风险的仓库（%d 个）" % len(clean), ""]
    for r in clean:
        lines.append("- %s（扫描内容文件 %d / %d 个）" % (r["full_name"], r["scanned_files"], r["candidate_files"]))
    if not clean:
        lines.append("无")
    lines.append("")

    incomplete = [
        r for r in results
        if r["status"] in ("failed", "empty", "cancelled")
        or r["skipped_errors"]
        or r["truncated_tree"]
        or r.get("skipped_by_limit", 0)
    ]
    if incomplete:
        lines += ["---", "", "## 三、空仓库或未完整检查的仓库（%d 个）" % len(incomplete), ""]
        for r in incomplete:
            if r["status"] == "empty":
                reason = "空仓库，无提交文件"
            elif r["status"] == "failed":
                reason = "检查失败：%s" % r["error"]
            else:
                parts = []
                if r["status"] == "cancelled":
                    parts.append("扫描中途取消（内容仅覆盖 %d/%d）" % (r["scanned_files"], r["candidate_files"]))
                if r["truncated_tree"]:
                    parts.append("GitHub 文件树被截断，部分文件未纳入扫描")
                if r.get("skipped_by_limit"):
                    parts.append("%d 个候选文件超出内容抽检上限未扫描内容（上限 %d 个/仓库）" % (r["skipped_by_limit"], SCAN_MAX_FILES_PER_REPO))
                if r["skipped_errors"]:
                    parts.append("%d 个候选文件读取失败被跳过（未读取这些文件内容）" % r["skipped_errors"])
                if r["high"] or r["info"]:
                    parts.append("本仓库另有风险命中，详见第一节")
                reason = "；".join(parts) or "覆盖不完整"
            lines.append("- %s：%s" % (r["full_name"], reason))
        lines.append("")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 图形界面
# ---------------------------------------------------------------------------

def _ui_font_family() -> str:
    if sys.platform == "win32":
        return "Microsoft YaHei UI"
    if sys.platform == "darwin":
        return "PingFang SC"
    return "Noto Sans CJK SC"


class RepoMarkdownApp:
    """窗口只有两个视图：首次填 Token 的视图，以及只有一个按钮的主视图。"""

    WINDOW_WIDTH = 560
    TOKEN_HEIGHT = 320
    MAIN_HEIGHT = 760
    # 格式预览的基础行（与 txt 导出结构一致）；勾选选项后在 star 行下方按输出顺序动态追加示例行
    PREVIEW_BASE_LINES = (
        "用户名: GitHub用户名（账号创建时间：YYYY-MM-DD）",
        "个人简介: GitHub bio（无则填无）",
        "",
        "项目名: 项目名称",
        "项目描述: 项目简介",
        "项目标签: 标签1,标签2,标签3",
        "项目star: 星标数 协议: 协议名 首次提交: YYYY-MM-DD 最近更改: YYYY-MM-DD",
    )
    # 示例刻意让总数（12）大于展示条数（3），说明 X 取真实总数、默认只列最新 3 个
    PREVIEW_RELEASE_EXAMPLE = (
        "有发布版12个:名称1 -- YYYY-MM-DD；名称2 -- YYYY-MM-DD；名称3 -- YYYY-MM-DD"
    )
    PREVIEW_DIR_EXAMPLE = "项目目录（一层）: src/、README.md"
    PREVIEW_SUMMARY_EXAMPLE = "总项目数:12 ;总star:345;star最多/少:最少项目名(1)/最多项目名(88)"

    def __init__(self, root: tk.Tk, token_file: Optional[Path] = None) -> None:
        self.root = root
        self.token_file = Path(token_file) if token_file is not None else TOKEN_FILE
        self.token = load_token(self.token_file)
        self.current_view = ""
        self._validating = False
        self._copying = False
        self._exporting = False
        self._scanning = False
        self._scan_cancel = threading.Event()
        self._scan_win: Optional[tk.Toplevel] = None
        self._scan_widgets: Dict[str, Any] = {}
        self._scan_report_md = ""
        self._scan_start_time = 0.0
        self._scan_clock_job: Optional[str] = None
        self._scan_stats = {"done": 0, "total": 0, "high": 0, "info": 0}
        self._pending_jobs = 0
        self._poll_job: Optional[str] = None
        self._queue: "queue.Queue[Tuple[str, Any]]" = queue.Queue()  # type: ignore[valid-type]
        self._font = _ui_font_family()

        self._setup_window()
        self._build_token_view()
        self._build_main_view()

        if self.token:
            self._show_main()
        else:
            self._show_token()

    # ----- 窗口与布局 ------------------------------------------------------

    def _setup_window(self) -> None:
        self.root.title(APP_TITLE)
        self.root.configure(bg=BG)
        self.root.resizable(False, False)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._apply_window_height(self.TOKEN_HEIGHT)

    def _apply_window_height(self, height: int) -> int:
        """两个视图高度不同：按屏幕可用高度收敛并居中，避免窗口底部掉出屏幕被任务栏遮住。"""
        width = self.WINDOW_WIDTH
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        height = min(height, max(460, screen_h - 100))
        x = max(0, (screen_w - width) // 2)
        y = max(0, min((screen_h - height) // 2 - 20, screen_h - height - 70))
        self.root.geometry("%dx%d+%d+%d" % (width, height, x, y))
        return height

    def _build_token_view(self) -> None:
        self.token_frame = tk.Frame(self.root, bg=BG)
        card = tk.Frame(
            self.token_frame,
            bg=CARD,
            highlightbackground=BORDER,
            highlightthickness=1,
        )
        card.pack(fill="both", expand=True, padx=24, pady=22)

        inner = tk.Frame(card, bg=CARD)
        inner.pack(fill="both", expand=True, padx=32, pady=24)

        tk.Label(
            inner,
            text="填入 GitHub Token",
            font=(self._font, 17, "bold"),
            bg=CARD,
            fg=TEXT,
            anchor="w",
        ).pack(fill="x")

        tk.Label(
            inner,
            text="Token 只保存在本机脚本目录的 token.txt 中，不会上传到其他位置。",
            font=(self._font, 9),
            bg=CARD,
            fg=MUTED,
            anchor="w",
            justify="left",
            wraplength=408,
        ).pack(fill="x", pady=(6, 14))

        self.token_entry = tk.Entry(
            inner,
            font=(self._font, 11),
            show="*",
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground="#D1D5DB",
            highlightcolor=PRIMARY,
            bg="#FFFFFF",
            fg=TEXT,
            insertbackground=TEXT,
            exportselection=False,
        )
        self.token_entry.pack(fill="x", ipady=8)
        self.token_entry.bind("<Return>", self._on_token_entry_return)

        self.token_msg_var = tk.StringVar(value="")
        self.token_msg_label = tk.Label(
            inner,
            textvariable=self.token_msg_var,
            font=(self._font, 9),
            bg=CARD,
            fg=DANGER,
            anchor="w",
            justify="left",
            wraplength=408,
        )
        self.token_msg_label.pack(fill="x", pady=(6, 4))

        self.save_btn = tk.Button(
            inner,
            text="保存并进入",
            command=self._on_save_clicked,
            font=(self._font, 11, "bold"),
            bg=PRIMARY,
            fg="#FFFFFF",
            activebackground=PRIMARY_ACTIVE,
            activeforeground="#FFFFFF",
            disabledforeground="#FFFFFF",
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            pady=9,
        )
        self.save_btn.pack(fill="x")

    def _build_main_view(self) -> None:
        self.main_frame = tk.Frame(self.root, bg=BG)
        # 底部进度区先 pack 固定占位：无论窗口被拉多小，进度条和进度提示始终完整可见
        bottom_bar = tk.Frame(self.main_frame, bg=BG)
        bottom_bar.pack(side="bottom", fill="x", padx=24, pady=(8, 14))
        self.main_progress = ttk.Progressbar(bottom_bar, mode="determinate", maximum=100, value=0)
        self.main_progress.pack(fill="x", pady=(0, 8))
        self.status_var = tk.StringVar(value="复制到剪贴板，或勾选 MD / txt 导出为文件")
        self.status_label = tk.Label(
            bottom_bar,
            textvariable=self.status_var,
            font=(self._font, 9, "bold"),
            bg=BG,
            fg=TEXT,
            justify="center",
            wraplength=490,
        )
        self.status_label.pack(fill="x")

        box = tk.Frame(self.main_frame, bg=BG)
        box.pack(expand=True)

        # 按钮上方固定展示输出格式说明
        format_card = tk.Frame(
            box,
            bg=CARD,
            highlightbackground=BORDER,
            highlightthickness=1,
        )
        format_card.pack(fill="x", pady=(0, 14))
        format_inner = tk.Frame(format_card, bg=CARD)
        format_inner.pack(fill="x", padx=22, pady=14)

        tk.Label(
            format_inner,
            text="输出格式",
            font=(self._font, 11, "bold"),
            bg=CARD,
            fg=TEXT,
            anchor="w",
        ).pack(fill="x")
        tk.Label(
            format_inner,
            text="开头固定附用户名（含账号创建时间）与 GitHub 个人简介；每个项目之间空一行，无内容填「无」。",
            font=(self._font, 9),
            bg=CARD,
            fg=MUTED,
            anchor="w",
            justify="left",
            wraplength=486,
        ).pack(fill="x", pady=(3, 8))

        # 格式预览：基础字段固定展示；勾选选项后在 star 行下面动态出现发布版/目录示例行
        self.preview_var = tk.StringVar(value=self._preview_text())
        tk.Label(
            format_inner,
            textvariable=self.preview_var,
            font=(self._font, 10),
            bg=CARD,
            fg="#374151",
            anchor="w",
            justify="left",
            wraplength=486,
        ).pack(fill="x")
        tk.Label(
            format_inner,
            text="上方预览为 txt 导出样式；一键复制与 MD 导出为 # 标题 + 列表。\n"
            "勾选「复制是否有发布版」追加发布版示例行：X 取仓库真实发布版总数（十几个就写十几个），默认只列最新 3 个；\n"
            "没有发布版的项目不输出该行。勾选「同时输出项目目录」追加目录示例行（固定只输出一层，层数不可指定）。",
            font=(self._font, 9),
            bg=CARD,
            fg=MUTED,
            anchor="w",
            justify="left",
            wraplength=486,
        ).pack(fill="x", pady=(8, 0))

        # 发布版勾选框：默认关闭，勾选后有发布版的项目额外另起一行，上方预览同步出现发布版示例行
        self.include_releases_var = tk.BooleanVar(value=False)
        self.release_check = tk.Checkbutton(
            box,
            text="复制是否有发布版（有发布版的项目另起一行输出）",
            variable=self.include_releases_var,
            command=self._refresh_preview,
            font=(self._font, 10),
            bg=BG,
            fg=TEXT,
            activebackground=BG,
            selectcolor="#FFFFFF",
            cursor="hand2",
        )
        self.release_check.pack(anchor="w", pady=(0, 6))

        # 目录勾选框：默认关闭，层数固定为 1，不提供层数输入；勾选后上方预览出现目录示例行
        self.include_dirs_var = tk.BooleanVar(value=False)
        self.dir_check = tk.Checkbutton(
            box,
            text="同时输出项目目录（固定只输出一层，不可指定层数）",
            variable=self.include_dirs_var,
            command=self._refresh_preview,
            font=(self._font, 10),
            bg=BG,
            fg=TEXT,
            activebackground=BG,
            selectcolor="#FFFFFF",
            cursor="hand2",
        )
        self.dir_check.pack(anchor="w", pady=(0, 6))

        # 结尾汇总勾选框（放在最后）：默认关闭，勾选后在全部项目末尾追加一行统计
        self.include_summary_var = tk.BooleanVar(value=False)
        self.summary_check = tk.Checkbutton(
            box,
            text="结尾加一条汇总（总项目数、总star、star最多/少项目）",
            variable=self.include_summary_var,
            command=self._refresh_preview,
            font=(self._font, 10),
            bg=BG,
            fg=TEXT,
            activebackground=BG,
            selectcolor="#FFFFFF",
            cursor="hand2",
        )
        self.summary_check.pack(anchor="w", pady=(0, 10))

        self.copy_btn = tk.Button(
            box,
            text="复制所有项目（Markdown）",
            command=self._on_copy_clicked,
            font=(self._font, 14, "bold"),
            bg=PRIMARY,
            fg="#FFFFFF",
            activebackground=PRIMARY_ACTIVE,
            activeforeground="#FFFFFF",
            disabledforeground="#FFFFFF",
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            width=24,
            pady=16,
        )
        self.copy_btn.pack()

        # 导出文件行：小按钮 + MD / txt 互斥勾选框
        export_row = tk.Frame(box, bg=BG)
        export_row.pack(pady=(18, 0))

        self.export_btn = tk.Button(
            export_row,
            text="导出为文件",
            command=self._on_export_clicked,
            font=(self._font, 10, "bold"),
            bg=PRIMARY,
            fg="#FFFFFF",
            activebackground=PRIMARY_ACTIVE,
            activeforeground="#FFFFFF",
            disabledforeground="#FFFFFF",
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            pady=5,
            padx=14,
        )
        self.export_btn.pack(side="left", padx=(0, 14))

        self.export_fmt_var = tk.StringVar(value="md")
        self.md_check = tk.Checkbutton(
            export_row,
            text="MD",
            variable=self.export_fmt_var,
            onvalue="md",
            offvalue="",
            command=lambda: self._on_fmt_toggled("md"),
            font=(self._font, 10),
            bg=BG,
            fg=TEXT,
            activebackground=BG,
            selectcolor="#FFFFFF",
            cursor="hand2",
        )
        self.md_check.pack(side="left", padx=(0, 8))

        self.txt_check = tk.Checkbutton(
            export_row,
            text="txt",
            variable=self.export_fmt_var,
            onvalue="txt",
            offvalue="",
            command=lambda: self._on_fmt_toggled("txt"),
            font=(self._font, 10),
            bg=BG,
            fg=TEXT,
            activebackground=BG,
            selectcolor="#FFFFFF",
            cursor="hand2",
        )
        self.txt_check.pack(side="left")

        self.scan_btn = tk.Button(
            box,
            text="检查泄露风险（.git / 隐私 / Token）",
            command=self._on_scan_clicked,
            font=(self._font, 10, "bold"),
            bg="#EEF2FF",
            fg="#1E40AF",
            activebackground="#E0E7FF",
            activeforeground="#1E40AF",
            disabledforeground="#93A3C4",
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground="#C7D2FE",
            cursor="hand2",
            pady=8,
            padx=18,
        )
        self.scan_btn.pack(pady=(16, 0))

    # ----- 视图切换与文字 --------------------------------------------------

    def _show_token(self) -> None:
        self.main_frame.pack_forget()
        self.root.minsize(0, 0)
        self.root.resizable(False, False)
        self.token_frame.pack(fill="both", expand=True)
        self._apply_window_height(self.TOKEN_HEIGHT)
        self.current_view = "token"
        self.token_entry.focus_set()

    def _show_main(self) -> None:
        self.token_frame.pack_forget()
        self.root.resizable(True, True)
        actual_h = self._apply_window_height(self.MAIN_HEIGHT)
        self.root.minsize(520, min(actual_h, 580))
        self.main_frame.pack(fill="both", expand=True)
        self.current_view = "main"

    def _set_token_message(self, text: str, color: str = DANGER) -> None:
        self.token_msg_label.configure(fg=color)
        self.token_msg_var.set(text)

    def _set_status(self, text: str, color: str = MUTED) -> None:
        self.status_label.configure(fg=color)
        self.status_var.set(text)

    def _set_save_busy(self, busy: bool) -> None:
        if busy:
            self.token_entry.configure(state="disabled")
            self.save_btn.configure(
                state="disabled",
                text="正在验证 Token…",
                bg=PRIMARY_DISABLED,
                cursor="arrow",
            )
        else:
            self.token_entry.configure(state="normal")
            self.save_btn.configure(
                state="normal",
                text="保存并进入",
                bg=PRIMARY,
                cursor="hand2",
            )

    def _preview_text(self) -> str:
        """格式预览文本：勾选选项后，在项目 star 行下方按输出顺序追加对应示例行（发布版在前、目录在最后）。"""
        lines = list(self.PREVIEW_BASE_LINES)
        releases_var = getattr(self, "include_releases_var", None)
        if releases_var is not None and bool(releases_var.get()):
            lines.append(self.PREVIEW_RELEASE_EXAMPLE)
        dirs_var = getattr(self, "include_dirs_var", None)
        if dirs_var is not None and bool(dirs_var.get()):
            lines.append(self.PREVIEW_DIR_EXAMPLE)
        summary_var = getattr(self, "include_summary_var", None)
        if summary_var is not None and bool(summary_var.get()):
            lines.append("")
            lines.append(self.PREVIEW_SUMMARY_EXAMPLE)
        return "\n".join(lines)

    def _refresh_preview(self) -> None:
        preview_var = getattr(self, "preview_var", None)
        if preview_var is not None:
            preview_var.set(self._preview_text())

    def _set_copy_busy(self, busy: bool) -> None:
        if busy:
            self.copy_btn.configure(
                state="disabled",
                text="正在获取项目…",
                bg=PRIMARY_DISABLED,
                cursor="arrow",
            )
        else:
            self.copy_btn.configure(
                state="normal",
                text="复制所有项目（Markdown）",
                bg=PRIMARY,
                cursor="hand2",
            )
        state = "disabled" if busy else "normal"
        cursor = "arrow" if busy else "hand2"
        self.dir_check.configure(state=state, cursor=cursor)
        self.release_check.configure(state=state, cursor=cursor)
        self.summary_check.configure(state=state, cursor=cursor)
        self._set_main_progress_busy(busy)

    def _set_export_busy(self, busy: bool) -> None:
        state = "disabled" if busy else "normal"
        cursor = "arrow" if busy else "hand2"
        if busy:
            self.export_btn.configure(
                state=state, text="正在导出…", bg=PRIMARY_DISABLED, cursor=cursor
            )
        else:
            self.export_btn.configure(
                state=state, text="导出为文件", bg=PRIMARY, cursor=cursor
            )
        self.md_check.configure(state=state, cursor=cursor)
        self.txt_check.configure(state=state, cursor=cursor)
        self.dir_check.configure(state=state, cursor=cursor)
        self.release_check.configure(state=state, cursor=cursor)
        self.summary_check.configure(state=state, cursor=cursor)
        self._set_main_progress_busy(busy)

    def _set_main_progress_busy(self, busy: bool) -> None:
        bar = self.main_progress
        bar.stop()
        if busy:
            bar.configure(mode="indeterminate", maximum=100, value=0)
            bar.start(100)
        else:
            bar.configure(mode="determinate", maximum=100, value=0)

    # ----- 后台任务与结果回收（避免在子线程里直接操作 Tk） ------------------

    def _start_worker(self, target: Callable[[], None]) -> None:
        self._pending_jobs += 1

        def runner() -> None:
            try:
                target()
            finally:
                # 只有 __worker_done__ 才扣减任务计数，普通进度消息不会提前结束轮询
                self._queue.put(("__worker_done__", None))

        threading.Thread(target=runner, daemon=True).start()
        if self._poll_job is None:
            self._poll_job = self.root.after(50, self._poll_queue)

    def _poll_queue(self) -> None:
        self._poll_job = None
        while True:
            try:
                kind, payload = self._queue.get_nowait()
            except queue.Empty:
                break
            if kind == "__worker_done__":
                self._pending_jobs -= 1
                continue
            self._dispatch(kind, payload)
        if self._pending_jobs > 0:
            self._poll_job = self.root.after(50, self._poll_queue)

    def _dispatch(self, kind: str, payload: Any) -> None:
        if kind == "validated":
            self._on_validated(payload[0], payload[1])
        elif kind == "validate_error":
            self._on_validate_error(payload[0], payload[1])
        elif kind == "copied":
            self._on_copied(payload[0], payload[1])
        elif kind == "copy_error":
            self._on_copy_error(payload[0], payload[1])
        elif kind == "exported":
            self._on_exported(payload[0], payload[1], payload[2])
        elif kind == "export_error":
            self._on_export_error(payload[0], payload[1], payload[2])
        elif kind == "status_text":
            self._set_status(str(payload), TEXT)
        elif kind == "main_progress":
            done_n, total_n = payload
            bar = self.main_progress
            bar.stop()
            if str(bar.cget("mode")) != "determinate":
                bar.configure(mode="determinate")
            bar.configure(maximum=max(1, total_n), value=done_n)
        elif kind == "scan_status":
            self._on_scan_status(payload)
        elif kind == "scan_log":
            self._on_scan_log(payload)
        elif kind == "scan_done":
            self._on_scan_done(payload)
        elif kind == "scan_fatal":
            self._on_scan_fatal(payload[0], payload[1])

    def _validate_worker(self, token: str) -> None:
        try:
            login = validate_token(token)
        except AuthError as exc:
            self._queue.put(("validate_error", ("auth", str(exc))))
        except AppError as exc:
            self._queue.put(("validate_error", ("other", str(exc))))
        except Exception:
            self._queue.put(("validate_error", ("other", "发生未知错误，请稍后重试。")))
        else:
            self._queue.put(("validated", (token, login)))

    def _fill_root_dirs(self, token: str, repos: List[Dict[str, Any]]) -> None:
        """逐个仓库拉取一层根目录；单仓库目录获取失败不拖垮整体复制/导出。"""
        total = len(repos)
        for idx, repo in enumerate(repos, 1):
            name = str(repo.get("name") or "")
            self._queue.put(("status_text", "正在获取一层目录（%d/%d）：%s" % (idx, total, name)))
            self._queue.put(("main_progress", (idx, total)))
            try:
                repo["_root_entries"] = fetch_repo_root_entries(repo, token)
            except AuthError:
                raise
            except AppError as exc:
                if exc.status == 409 or "empty" in str(exc).lower():
                    repo["_root_entries"] = "空仓库"
                else:
                    repo["_root_entries"] = "获取失败：%s" % str(exc)
        self._queue.put(("status_text", "目录获取完成，正在整理内容…"))

    def _fill_releases(self, token: str, repos: List[Dict[str, Any]]) -> None:
        """逐个仓库读取发布版；单仓失败只标注该项目，限流时停止后续请求，不拖垮整体复制/导出。"""
        total = len(repos)
        for idx, repo in enumerate(repos, 1):
            name = str(repo.get("name") or "")
            self._queue.put(("status_text", "正在获取发布版（%d/%d）：%s" % (idx, total, name)))
            self._queue.put(("main_progress", (idx, total)))
            try:
                repo["_releases"] = fetch_repo_releases(repo, token)
            except AuthError:
                raise
            except RateLimitError as exc:
                # 已限流：当前仓库记录真实原因，剩余仓库不再请求，统一标注未检查
                repo["_releases"] = {"error": str(exc)}
                for rest in repos[idx:]:
                    rest["_releases"] = {"error": "已触发接口限流，未检查"}
                break
            except AppError as exc:
                repo["_releases"] = {"error": str(exc)}
        self._queue.put(("status_text", "发布版获取完成，正在整理内容…"))

    def _copy_worker(
        self,
        token: str,
        include_dirs: bool = False,
        include_releases: bool = False,
        include_summary: bool = False,
    ) -> None:
        try:
            repos = fetch_all_repos(token)
            profile = fetch_user_profile(token)
            if include_dirs:
                self._fill_root_dirs(token, repos)
            if include_releases:
                self._fill_releases(token, repos)
            content = format_content(
                repos,
                "md",
                include_dirs=include_dirs,
                profile=profile,
                include_releases=include_releases,
                include_summary=include_summary,
            )
        except AuthError as exc:
            self._queue.put(("copy_error", ("auth", str(exc))))
        except AppError as exc:
            self._queue.put(("copy_error", ("other", str(exc))))
        except Exception:
            self._queue.put(("copy_error", ("other", "获取项目时发生未知错误，请稍后重试。")))
        else:
            self._queue.put(("copied", (content, len(repos))))

    def _export_worker(
        self,
        token: str,
        target: Path,
        fmt: str,
        include_dirs: bool = False,
        include_releases: bool = False,
        include_summary: bool = False,
    ) -> None:
        try:
            repos = fetch_all_repos(token)
            profile = fetch_user_profile(token)
            if include_dirs:
                self._fill_root_dirs(token, repos)
            if include_releases:
                self._fill_releases(token, repos)
            content = format_content(
                repos,
                fmt,
                include_dirs=include_dirs,
                profile=profile,
                include_releases=include_releases,
                include_summary=include_summary,
            )
            # txt 用 utf-8-sig 兼容 Windows 记事本；md 用标准 utf-8（均兼容换行）
            encoding = "utf-8-sig" if fmt == "txt" else "utf-8"
            with target.open("w", encoding=encoding, newline="\n") as fh:
                fh.write(content)
        except AuthError as exc:
            self._queue.put(("export_error", ("auth", str(exc), str(target))))
        except OSError as exc:
            reason = exc.strerror or str(exc)
            self._queue.put(("export_error", ("other", "写入文件失败：%s" % reason, str(target))))
        except AppError as exc:
            self._queue.put(("export_error", ("other", str(exc), str(target))))
        except Exception:
            self._queue.put(("export_error", ("other", "导出时发生未知错误，请稍后重试。", str(target))))
        else:
            self._queue.put(("exported", (str(target), fmt, len(repos))))

    # ----- 事件处理：Token --------------------------------------------------

    def _on_token_entry_return(self, _event: Any = None) -> None:
        if not self._validating:
            self._on_save_clicked()

    def _on_save_clicked(self) -> None:
        if self._validating:
            return
        token = normalize_token(self.token_entry.get())
        if not token:
            self._set_token_message("请先填入 GitHub Token。")
            self.token_entry.focus_set()
            return
        if any(ch.isspace() for ch in token):
            self._set_token_message("Token 中不能包含空格或换行，请确认只复制了 Token 本身。")
            self.token_entry.focus_set()
            return

        self.token_entry.delete(0, "end")
        self.token_entry.insert(0, token)
        self._validating = True
        self._set_save_busy(True)
        self._set_token_message("正在连接 GitHub 验证 Token…", MUTED)
        self._start_worker(lambda: self._validate_worker(token))

    def _on_validated(self, token: str, login: str) -> None:
        self._validating = False
        self._set_save_busy(False)
        self.token_entry.delete(0, "end")
        try:
            save_token(self.token_file, token)
        except OSError as exc:
            reason = exc.strerror or "写入失败"
            self._set_token_message(
                "Token 验证成功，但无法写入 token.txt（%s）。请检查脚本所在文件夹的写入权限。" % reason
            )
            self.token_entry.insert(0, token)
            self.token_entry.focus_set()
            return
        self.token = token
        self._set_token_message("")
        self._show_main()
        self._set_status("已连接 GitHub：%s，点击按钮复制全部项目" % login, MUTED)

    def _on_validate_error(self, kind: str, message: str) -> None:
        self._validating = False
        self._set_save_busy(False)
        if kind != "auth":
            message = message.rstrip("。") + "，Token 尚未保存。"
        self._set_token_message(message)
        self.token_entry.focus_set()
        self.token_entry.icursor("end")

    # ----- 事件处理：复制 ---------------------------------------------------

    def _on_copy_clicked(self) -> None:
        if self._copying or not self.token:
            return
        self._copying = True
        self._set_copy_busy(True)
        self._set_status("正在从 GitHub 获取全部项目，请稍候…", MUTED)
        token = self.token
        include_dirs = bool(self.include_dirs_var.get())
        include_releases = bool(self.include_releases_var.get())
        include_summary = bool(self.include_summary_var.get())
        self._start_worker(
            lambda: self._copy_worker(token, include_dirs, include_releases, include_summary)
        )

    def _on_copied(self, markdown: str, count: int) -> None:
        self._copying = False
        self._set_copy_busy(False)
        if count <= 0 or not markdown:
            self._set_status("没有获取到任何项目，剪贴板未改动。", MUTED)
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(markdown)
            self.root.update_idletasks()
        except tk.TclError:
            self._set_status("已获取项目，但写入剪贴板失败，请再点一次按钮重试。", DANGER)
            return
        self._set_status("已复制 %d 个项目到剪贴板" % count, SUCCESS)

    # ----- 事件处理：导出文件 -----------------------------------------------

    def _on_fmt_toggled(self, source: str) -> None:
        """互斥勾选：点哪个就选中哪个、取消另一个；不允许两个都不勾。"""
        self.export_fmt_var.set(source)

    def _on_export_clicked(self) -> None:
        if self._exporting or not self.token:
            return
        fmt = self.export_fmt_var.get()
        if fmt not in ("md", "txt"):
            fmt = "md"
        ext = ".md" if fmt == "md" else ".txt"
        filetypes = [("Markdown 文件", "*.md"), ("所有文件", "*.*")] if fmt == "md" else [("文本文件", "*.txt"), ("所有文件", "*.*")]

        # 先在主线程弹出 Windows 原生另存为窗口（避免在子线程弹窗导致句柄/焦点问题）
        chosen = filedialog.asksaveasfilename(
            parent=self.root,
            title="选择导出位置与文件名",
            initialdir=str(default_export_dir()),
            initialfile="GitHub项目_%s%s" % (datetime.now().strftime("%Y%m%d_%H%M%S"), ext),
            defaultextension=ext,
            filetypes=filetypes,
        )
        if not chosen:
            self._set_status("已取消导出，未生成文件。", MUTED)
            return

        target = Path(chosen)
        # 用户手动删掉了扩展名时按所选格式补齐
        if target.suffix.lower() not in (".md", ".txt"):
            target = target.with_name(target.name + ext)
            fmt = target.suffix.lower().lstrip(".")
        else:
            # 用户自己把后缀改成了 .md / .txt，按最终扩展名导出对应格式
            fmt = target.suffix.lower().lstrip(".")
            self.export_fmt_var.set(fmt)

        self._exporting = True
        self._set_export_busy(True)
        self._set_status("正在获取项目并导出到：%s" % str(target), MUTED)
        token = self.token
        include_dirs = bool(self.include_dirs_var.get())
        include_releases = bool(self.include_releases_var.get())
        include_summary = bool(self.include_summary_var.get())
        self._start_worker(
            lambda: self._export_worker(
                token, target, fmt, include_dirs, include_releases, include_summary
            )
        )

    def _on_exported(self, path: str, fmt: str, count: int) -> None:
        self._exporting = False
        self._set_export_busy(False)
        self._set_status("已导出 %d 个项目（.%s）：%s" % (count, fmt, path), SUCCESS)

    def _on_export_error(self, kind: str, message: str, path: str) -> None:
        self._exporting = False
        self._set_export_busy(False)
        if kind == "auth":
            self.token = ""
            remove_token(self.token_file)
            self._set_status("", MUTED)
            self._show_token()
            self._set_token_message("Token 已失效或已被撤销，请重新填写。")
            return
        self._set_status("%s（目标：%s）" % (message, path), DANGER)

    def _on_copy_error(self, kind: str, message: str) -> None:
        self._copying = False
        self._set_copy_busy(False)
        if kind == "auth":
            # Token 已失效：清掉旧文件并回到填写界面，避免下次启动仍拿着坏 Token。
            self.token = ""
            remove_token(self.token_file)
            self._set_status("", MUTED)
            self._show_token()
            self._set_token_message("Token 已失效或已被撤销，请重新填写。")
            return
        self._set_status(message, DANGER)

    # ----- 泄露风险检查：入口弹窗与 Token 选择 -------------------------------

    def _on_scan_clicked(self) -> None:
        if self._scanning:
            self._set_status("上一次泄露检查尚未结束，请稍候。", MUTED)
            return

        dlg = tk.Toplevel(self.root)
        dlg.title("检查泄露风险 - 选择 Token")
        dlg.configure(bg=BG)
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.grab_set()

        card = tk.Frame(dlg, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
        card.pack(fill="both", expand=True, padx=20, pady=20)
        inner = tk.Frame(card, bg=CARD)
        inner.pack(fill="x", padx=22, pady=20)

        tk.Label(
            inner,
            text="逐个检查所有仓库是否泄露隐私或 Token",
            font=(self._font, 13, "bold"),
            bg=CARD,
            fg=TEXT,
            anchor="w",
        ).pack(fill="x")
        tk.Label(
            inner,
            text="检查 .git 残留、敏感文件、常见 Token/密钥和手机号/身份证等。全程只读，报告自动脱敏。",
            font=(self._font, 9),
            bg=CARD,
            fg=MUTED,
            anchor="w",
            justify="left",
            wraplength=400,
        ).pack(fill="x", pady=(6, 12))

        mode_var = tk.StringVar(value="saved" if self.token else "new")
        tail = self.token[-4:] if len(self.token) >= 4 else "****"
        saved_rb = tk.Radiobutton(
            inner,
            text="沿用已保存的 Token（尾号 %s）" % tail if self.token else "当前没有已保存的 Token",
            variable=mode_var,
            value="saved",
            font=(self._font, 10),
            bg=CARD,
            fg=TEXT,
            activebackground=CARD,
            anchor="w",
            cursor="hand2",
            state="normal" if self.token else "disabled",
        )
        saved_rb.pack(fill="x")
        tk.Radiobutton(
            inner,
            text="输入新的 Token（仅本次检查使用，不覆盖已保存 Token）",
            variable=mode_var,
            value="new",
            font=(self._font, 10),
            bg=CARD,
            fg=TEXT,
            activebackground=CARD,
            anchor="w",
            cursor="hand2",
        ).pack(fill="x", pady=(2, 6))

        token_entry = tk.Entry(
            inner,
            font=(self._font, 10),
            show="*",
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground="#D1D5DB",
            highlightcolor=PRIMARY,
            bg="#FFFFFF",
            fg=TEXT,
        )
        token_entry.pack(fill="x", ipady=7)

        def sync_entry_state() -> None:
            token_entry.configure(state="disabled" if mode_var.get() == "saved" else "normal")

        saved_rb.configure(command=sync_entry_state)
        for child in inner.winfo_children():
            if isinstance(child, tk.Radiobutton):
                child.configure(command=sync_entry_state)
        token_entry.bind("<Button-1>", lambda _e: (mode_var.set("new"), sync_entry_state(), token_entry.configure(state="normal")))
        sync_entry_state()

        err_var = tk.StringVar(value="")
        tk.Label(
            inner,
            textvariable=err_var,
            font=(self._font, 9),
            bg=CARD,
            fg=DANGER,
            anchor="w",
            wraplength=400,
            justify="left",
        ).pack(fill="x", pady=(6, 4))

        def start() -> None:
            if mode_var.get() == "saved" and self.token:
                chosen = self.token
            else:
                chosen = normalize_token(token_entry.get())
                if not chosen:
                    err_var.set("请输入 Token，或改选「沿用已保存的 Token」。")
                    token_entry.focus_set()
                    return
                if any(ch.isspace() for ch in chosen):
                    err_var.set("Token 中不能包含空格或换行。")
                    return
            dlg.destroy()
            self._start_scan(chosen)

        tk.Button(
            inner,
            text="开始检查",
            command=start,
            font=(self._font, 10, "bold"),
            bg=PRIMARY,
            fg="#FFFFFF",
            activebackground=PRIMARY_ACTIVE,
            activeforeground="#FFFFFF",
            relief="flat",
            bd=0,
            cursor="hand2",
            pady=8,
        ).pack(fill="x")
        token_entry.bind("<Return>", lambda _e: start())

        dlg.update_idletasks()
        px = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - dlg.winfo_reqwidth()) // 2)
        py = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - dlg.winfo_reqheight()) // 2)
        dlg.geometry("+%d+%d" % (px, py))
        if self.token:
            saved_rb.focus_set()
        else:
            token_entry.focus_set()

    # ----- 泄露风险检查：进度窗口（全部在主线程更新） ------------------------

    def _scan_win_alive(self) -> bool:
        win = self._scan_win
        if win is None:
            return False
        try:
            return bool(win.winfo_exists())
        except tk.TclError:
            return False

    def _build_scan_progress_window(self) -> None:
        win = tk.Toplevel(self.root)
        self._scan_win = win
        win.title("泄露风险检查进度（全程只读 · 报告已脱敏）")
        win.configure(bg=BG)
        win.geometry("780x620")
        win.minsize(680, 520)
        win.protocol("WM_DELETE_WINDOW", self._on_scan_win_close)

        outer = tk.Frame(win, bg=BG)
        outer.pack(fill="both", expand=True, padx=20, pady=16)

        overall_var = tk.StringVar(value="总进度：正在验证 Token 并拉取仓库列表…")
        tk.Label(outer, textvariable=overall_var, font=(self._font, 11, "bold"), bg=BG, fg=TEXT, anchor="w").pack(fill="x")

        bar = ttk.Progressbar(outer, mode="indeterminate", length=700)
        bar.pack(fill="x", pady=(8, 4))
        bar.start(90)

        current_var = tk.StringVar(value="当前任务：连接 GitHub 初始化中…")
        tk.Label(outer, textvariable=current_var, font=(self._font, 9), bg=BG, fg=TEXT, anchor="w", justify="left", wraplength=720).pack(fill="x", pady=(2, 4))

        stats_var = tk.StringVar(value="")
        tk.Label(outer, textvariable=stats_var, font=(self._font, 9), bg=BG, fg=MUTED, anchor="w").pack(fill="x", pady=(0, 8))

        log_box = ScrolledText(
            outer,
            font=(self._font, 9),
            wrap="word",
            state="disabled",
            bg="#FFFFFF",
            fg=TEXT,
            relief="flat",
            highlightthickness=1,
            highlightbackground=BORDER,
        )
        log_box.pack(fill="both", expand=True)
        log_box.tag_configure("high", foreground=DANGER)
        log_box.tag_configure("info", foreground=WARN)
        log_box.tag_configure("ok", foreground=SUCCESS)
        log_box.tag_configure("muted", foreground=MUTED)
        log_box.tag_configure("bold", font=(self._font, 9, "bold"), foreground=TEXT)

        btn_row = tk.Frame(outer, bg=BG)
        btn_row.pack(fill="x", pady=(12, 0))

        cancel_btn = tk.Button(
            btn_row,
            text="取消检查",
            command=self._on_scan_cancel_clicked,
            font=(self._font, 10, "bold"),
            bg="#FEE2E2",
            fg=DANGER,
            activebackground="#FECACA",
            relief="flat",
            bd=0,
            cursor="hand2",
            pady=7,
            padx=16,
        )
        cancel_btn.pack(side="left")

        copy_btn = tk.Button(
            btn_row,
            text="复制报告（已脱敏）",
            command=self._copy_scan_report,
            font=(self._font, 10),
            bg=CARD,
            fg=TEXT,
            state="disabled",
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDER,
            cursor="hand2",
            pady=7,
            padx=14,
        )
        copy_btn.pack(side="right", padx=(8, 0))

        save_btn = tk.Button(
            btn_row,
            text="保存报告为 MD",
            command=self._save_scan_report,
            font=(self._font, 10),
            bg=CARD,
            fg=TEXT,
            state="disabled",
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDER,
            cursor="hand2",
            pady=7,
            padx=14,
        )
        save_btn.pack(side="right", padx=(8, 0))

        close_btn = tk.Button(
            btn_row,
            text="关闭窗口",
            command=self._on_scan_win_close,
            font=(self._font, 10),
            bg=CARD,
            fg=MUTED,
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=BORDER,
            cursor="hand2",
            pady=7,
            padx=14,
        )
        close_btn.pack(side="right")

        self._scan_widgets = {
            "overall_var": overall_var,
            "bar": bar,
            "current_var": current_var,
            "stats_var": stats_var,
            "log_box": log_box,
            "cancel_btn": cancel_btn,
            "copy_btn": copy_btn,
            "save_btn": save_btn,
            "bar_determinate": False,
        }
        self._append_scan_log_text("开始初始化检查，只使用 GitHub 只读接口…", "muted")
        self._render_scan_stats()

    def _append_scan_log_text(self, text: str, tag: str = "muted") -> None:
        if not self._scan_win_alive():
            return
        log_box: ScrolledText = self._scan_widgets["log_box"]
        try:
            log_box.configure(state="normal")
            log_box.insert("end", text + "\n", tag)
            log_box.see("end")
            log_box.configure(state="disabled")
        except tk.TclError:
            pass

    def _render_scan_stats(self) -> None:
        if not self._scan_win_alive():
            return
        s = self._scan_stats
        done, total = s["done"], s["total"]
        pct = (done * 100.0 / total) if total > 0 else 0.0
        if total > 0:
            w = self._scan_widgets
            w["overall_var"].set("总进度：已完成 %d / %d 个仓库（%.1f%%）" % (done, total, pct))
            if not w["bar_determinate"]:
                w["bar"].stop()
                w["bar"].configure(mode="determinate", maximum=total)
                w["bar_determinate"] = True
            w["bar"].configure(value=done)
        elapsed = max(0, int(time.time() - self._scan_start_time))
        w = self._scan_widgets
        w["stats_var"].set(
            "累计发现：高危 %d 项 · 提示 %d 项 ｜ 已用时 %02d:%02d ｜ 提示：点「取消检查」会立即在报告里汇总已完成部分"
            % (s["high"], s["info"], elapsed // 60, elapsed % 60)
        )

    def _tick_scan_clock(self) -> None:
        self._scan_clock_job = None
        if not self._scanning:
            return
        self._render_scan_stats()
        self._scan_clock_job = self.root.after(1000, self._tick_scan_clock)

    def _start_scan(self, token: str) -> None:
        self._scanning = True
        self._scan_cancel.clear()
        self._scan_report_md = ""
        self._scan_start_time = time.time()
        self._scan_stats = {"done": 0, "total": 0, "high": 0, "info": 0}
        self.scan_btn.configure(state="disabled", cursor="arrow")
        self._set_status("泄露风险检查进行中，可在进度窗口查看实时进度…", MUTED)
        self._build_scan_progress_window()
        self._scan_clock_job = self.root.after(1000, self._tick_scan_clock)
        self._start_worker(lambda: self._scan_worker(token))

    def _scan_worker(self, token: str) -> None:
        started_at = self._scan_start_time
        results: List[Dict[str, Any]] = []
        total_repos = 0
        abort_reason = ""
        login = ""

        def post_log(text: str, tag: str) -> None:
            high_n = sum(len(r["high"]) for r in results)
            info_n = sum(len(r["info"]) for r in results)
            self._queue.put(
                (
                    "scan_log",
                    {
                        "text": text,
                        "tag": tag,
                        "done_repos": len(results),
                        "high": high_n,
                        "info": info_n,
                        "total": total_repos,
                    },
                )
            )

        try:
            login = validate_token(token)
            post_log("Token 验证通过（账号：%s），正在获取全部仓库列表…" % login, "muted")
            repos = fetch_all_repos(token)
            total_repos = len(repos)
            if total_repos == 0:
                report = build_scan_report(results, login, 0, started_at, False, "")
                self._queue.put(("scan_done", (report, 0, 0, 0, 0, False, "")))
                return
            post_log("共获取到 %d 个仓库，开始一个一个检查（进度实时刷新）…" % total_repos, "bold")

            for idx, repo in enumerate(repos, 1):
                if self._scan_cancel.is_set():
                    break
                full_name = str(repo.get("full_name") or repo.get("name") or "未知仓库")
                self._queue.put(
                    (
                        "scan_status",
                        {
                            "done_repos": idx - 1,
                            "repo_total": total_repos,
                            "repo_index": idx,
                            "repo_name": full_name,
                            "stage": "正在拉取完整文件树（查找 .git 残留与敏感文件名）…",
                        },
                    )
                )

                def progress_cb(done_files: int, files_total: int, rel_path: str, _i: int = idx, _n: str = full_name) -> None:
                    self._queue.put(
                        (
                            "scan_status",
                            {
                                "done_repos": _i - 1,
                                "repo_total": total_repos,
                                "repo_index": _i,
                                "repo_name": _n,
                                "stage": "正在扫描文件内容：%d / %d 个候选文件\n当前文件：%s"
                                % (done_files, files_total, rel_path or "准备中"),
                            },
                        )
                    )

                try:
                    result = scan_single_repo(repo, token, progress_cb, self._scan_cancel)
                except (AuthError, RateLimitError) as exc:
                    abort_reason = str(exc)
                    post_log("检查中止：" + abort_reason + "（下面报告已汇总此前完成的仓库）", "high")
                    break

                results.append(result)
                h, i = len(result["high"]), len(result["info"])
                if result["status"] == "empty":
                    post_log("[%d/%d] [空仓库] %s：无提交文件" % (idx, total_repos, full_name), "muted")
                elif result["status"] == "failed":
                    post_log("[%d/%d] [检查失败] %s：%s" % (idx, total_repos, full_name, result["error"]), "high")
                elif result["status"] == "cancelled":
                    post_log("[%d/%d] [部分完成] %s：扫描中途取消（高危 %d / 提示 %d）" % (idx, total_repos, full_name, h, i), "info")
                elif h or i:
                    tag = "high" if h else "info"
                    post_log(
                        "[%d/%d] [发现风险] %s：高危 %d 项、提示 %d 项（内容扫描 %d/%d 个文件）"
                        % (idx, total_repos, full_name, h, i, result["scanned_files"], result["candidate_files"]),
                        tag,
                    )
                elif result.get("skipped_errors") or result.get("truncated_tree") or result.get("skipped_by_limit"):
                    notes = []
                    if result.get("truncated_tree"):
                        notes.append("GitHub 文件树被截断")
                    if result.get("skipped_by_limit"):
                        notes.append("%d 个候选文件超出抽检上限未扫描内容" % result["skipped_by_limit"])
                    if result.get("skipped_errors"):
                        notes.append("%d 个候选文件读取失败被跳过" % result["skipped_errors"])
                    post_log(
                        "[%d/%d] [未完整检查] %s：%s，不能视为安全（内容扫描 %d/%d 个文件）"
                        % (idx, total_repos, full_name, "、".join(notes), result["scanned_files"], result["candidate_files"]),
                        "info",
                    )
                else:
                    post_log(
                        "[%d/%d] [安全] %s：未发现风险（内容扫描 %d/%d 个文件）"
                        % (idx, total_repos, full_name, result["scanned_files"], result["candidate_files"]),
                        "ok",
                    )

            cancelled = self._scan_cancel.is_set()
            report = build_scan_report(results, login, total_repos, started_at, cancelled, abort_reason)
            high_total = sum(len(r["high"]) for r in results)
            info_total = sum(len(r["info"]) for r in results)
            self._queue.put(("scan_done", (report, high_total, info_total, len(results), total_repos, cancelled, abort_reason)))
        except AuthError as exc:
            hint = str(exc)
            self._queue.put(("scan_fatal", ("Token 验证未通过：%s（若是已保存的 Token，可在检查弹窗改填新 Token 使用；新 Token 不会覆盖原保存文件）" % hint, True)))
        except RateLimitError as exc:
            self._queue.put(("scan_fatal", ("触发 GitHub 接口限流：%s" % str(exc), False)))
        except AppError as exc:
            self._queue.put(("scan_fatal", (str(exc), False)))
        except Exception as exc:
            self._queue.put(("scan_fatal", ("检查时发生未知错误：%s" % (str(exc) or type(exc).__name__), False)))

    def _on_scan_status(self, payload: Dict[str, Any]) -> None:
        self._scan_stats["done"] = payload["done_repos"]
        self._scan_stats["total"] = payload["repo_total"]
        if self._scan_win_alive():
            w = self._scan_widgets
            w["current_var"].set(
                "当前仓库 [%d/%d]：%s\n当前进度：%s"
                % (payload["repo_index"], payload["repo_total"], payload["repo_name"], payload["stage"])
            )
            self._render_scan_stats()

    def _on_scan_log(self, payload: Dict[str, Any]) -> None:
        self._scan_stats.update(
            {
                "done": payload["done_repos"],
                "high": payload["high"],
                "info": payload["info"],
                "total": payload["total"] or self._scan_stats["total"],
            }
        )
        if self._scan_win_alive():
            self._append_scan_log_text(payload["text"], payload.get("tag", "muted"))
            self._render_scan_stats()

    def _on_scan_done(self, payload: Any) -> None:
        report_md, high_n, info_n, done, total, cancelled, abort_reason = payload
        self._scanning = False
        self._scan_report_md = report_md
        if self._scan_clock_job is not None:
            try:
                self.root.after_cancel(self._scan_clock_job)
            except tk.TclError:
                pass
            self._scan_clock_job = None
        self._scan_stats.update({"done": done, "total": total, "high": high_n, "info": info_n})
        self.scan_btn.configure(state="normal", cursor="hand2")

        color = SUCCESS if high_n == 0 and not abort_reason else (WARN if high_n == 0 else DANGER)
        self._set_status(
            "泄露检查结束：完成 %d/%d 个仓库，高危 %d 项、提示 %d 项（脱敏报告已生成）。"
            % (done, total, high_n, info_n),
            color,
        )

        if self._scan_win_alive():
            self._render_scan_stats()
            w = self._scan_widgets
            try:
                w["bar"].stop()
                w["bar"].configure(mode="determinate", maximum=max(1, total), value=total if not (cancelled or abort_reason) else done)
                if total == 0:
                    w["overall_var"].set("总进度：0 个仓库，无需检查（已结束）")
                elif cancelled or abort_reason:
                    w["overall_var"].set("总进度：已结束（完成 %d / %d 个仓库）" % (done, total))
                else:
                    w["overall_var"].set("总进度：全部完成 %d / %d 个仓库（100.0%%）" % (done, total))
                w["current_var"].set("检查已结束，完整脱敏报告已生成，可点击下方按钮复制或保存。")
                w["cancel_btn"].configure(text="检查已结束", state="disabled", cursor="arrow")
                w["copy_btn"].configure(state="normal")
                w["save_btn"].configure(state="normal")
            except tk.TclError:
                pass
            self._append_scan_log_text("—— 检查结束：高危 %d 项，提示 %d 项，报告已自动脱敏 ——" % (high_n, info_n), "bold")

    def _on_scan_fatal(self, message: str, from_saved_auth_error: bool) -> None:
        self._scanning = False
        if self._scan_clock_job is not None:
            try:
                self.root.after_cancel(self._scan_clock_job)
            except tk.TclError:
                pass
            self._scan_clock_job = None
        self.scan_btn.configure(state="normal", cursor="hand2")
        self._set_status("泄露检查未能继续：" + message, DANGER)
        if self._scan_win_alive():
            self._append_scan_log_text("检查未能继续：" + message, "high")
            try:
                w = self._scan_widgets
                w["overall_var"].set("检查中止（尚未完成）")
                w["bar"].stop()
                w["current_var"].set(message)
                w["cancel_btn"].configure(text="关闭窗口", state="normal", cursor="hand2")
            except tk.TclError:
                pass

    def _on_scan_cancel_clicked(self) -> None:
        if not self._scanning:
            self._destroy_scan_window()
            return
        self._scan_cancel.set()
        if self._scan_win_alive():
            try:
                self._scan_widgets["cancel_btn"].configure(text="正在取消…", state="disabled")
                self._append_scan_log_text("已收到取消指令，将在当前网络请求结束后停止并生成已完成部分的报告…", "info")
            except tk.TclError:
                pass

    def _on_scan_win_close(self) -> None:
        if self._scanning:
            if not messagebox.askyesno(
                "检查仍在进行",
                "检查还在进行中，关闭窗口会取消剩余检查（后台收尾完成后即可再次发起）。确定关闭吗？",
                parent=self._scan_win,
            ):
                return
            self._scan_cancel.set()
        self._destroy_scan_window()

    def _destroy_scan_window(self) -> None:
        win = self._scan_win
        self._scan_win = None
        self._scan_widgets = {}
        if win is not None:
            try:
                win.destroy()
            except tk.TclError:
                pass

    def _copy_scan_report(self) -> None:
        if not self._scan_report_md:
            return
        parent = self._scan_win if self._scan_win_alive() else self.root
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(self._scan_report_md)
            self.root.update_idletasks()
            messagebox.showinfo("已复制", "已脱敏的检查报告已复制到剪贴板。", parent=parent)
        except tk.TclError:
            messagebox.showwarning("复制失败", "写入剪贴板失败，请改用「保存报告为 MD」。", parent=parent)

    def _save_scan_report(self) -> None:
        if not self._scan_report_md:
            return
        parent = self._scan_win if self._scan_win_alive() else self.root
        chosen = filedialog.asksaveasfilename(
            parent=parent,
            title="保存泄露检查报告",
            initialdir=str(default_export_dir()),
            initialfile="泄露检查报告_%s.md" % datetime.now().strftime("%Y%m%d_%H%M%S"),
            defaultextension=".md",
            filetypes=[("Markdown 文件", "*.md"), ("所有文件", "*.*")],
        )
        if not chosen:
            return
        try:
            with open(str(chosen), "w", encoding="utf-8", newline="\n") as fh:
                fh.write(self._scan_report_md)
        except OSError as exc:
            messagebox.showerror("保存失败", "写入文件失败：%s" % (exc.strerror or str(exc)), parent=parent)
            return
        messagebox.showinfo("保存成功", "报告已保存到：\n%s" % chosen, parent=parent)

    def _on_close(self) -> None:
        self._scan_cancel.set()
        try:
            self.root.destroy()
        except tk.TclError:
            pass


def main() -> None:
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        # 极少数没有图形环境的环境；pythonw 下 sys.stderr 为 None，需要先判断。
        if sys.stderr is not None:
            sys.stderr.write("无法创建窗口：%s\n" % exc)
        raise SystemExit(1)
    RepoMarkdownApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
