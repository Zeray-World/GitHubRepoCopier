# -*- coding: utf-8 -*-
"""把自己的 GitHub 项目整理成文本 / Markdown，支持复制到剪贴板或导出为文件。

流程：
1. 首次运行填入 GitHub Token，验证通过后只保存在本目录的 token.txt；
2. 主界面可一键复制到剪贴板，也可勾选 MD / txt 后导出为文件（弹出另存为窗口选路径）。

只使用 Python 标准库，只访问 GitHub 的只读接口：
- GET /user（验证 Token）
- GET /user/repos（读取当前账号名下的仓库）
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import tkinter as tk
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from tkinter import filedialog
from typing import Any, Callable, Dict, List, Optional, Tuple

APP_TITLE = "GitHub 项目 → Markdown"
API_ROOT = "https://api.github.com"
TOKEN_FILE = Path(__file__).resolve().parent / "token.txt"
# 另存为窗口默认打开的目录；换机器不存在该目录时会自动回退到桌面或脚本目录。
PREFERRED_EXPORT_DIR = Path(r"C:\Users\Administrator\Desktop\工作区(测试别动)\复制项目为Markdown")
REQUEST_TIMEOUT = 25
PER_PAGE = 100
MAX_PAGES = 100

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


class AppError(Exception):
    """可以直接展示给用户的错误。"""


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


def _request_json(url: str, token: str) -> Any:
    """发起一次只读 GET 请求，并把底层异常转换成中文提示。"""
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
    except urllib.error.HTTPError as exc:
        body = b""
        try:
            body = exc.read()
        except Exception:
            pass
        message = _api_error_message(body)
        headers = exc.headers or {}
        if exc.code == 401:
            raise AuthError("Token 无效、已过期或已被撤销。") from None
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
                raise RateLimitError("已触发 GitHub 接口限流，请稍后再试%s。" % reset_hint) from None
            detail = "：%s" % message if message else "，请检查 Token 权限。"
            raise AppError("GitHub 拒绝访问（403）%s" % detail) from None
        detail = "：%s" % message if message else "。"
        raise AppError("GitHub 接口返回错误（%s）%s" % (exc.code, detail)) from None
    except urllib.error.URLError:
        raise AppError("网络连接失败，请检查网络后重试。") from None
    except (TimeoutError, OSError):
        raise AppError("网络请求超时，请检查网络后重试。") from None

    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError):
        raise AppError("GitHub 返回了无法解析的数据，请稍后重试。") from None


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


def format_repo(repo: Dict[str, Any]) -> str:
    """纯文本条目（用于 txt 导出与剪贴板）：每个项目 4 行。"""
    return "\n".join(format_repo_lines(repo))


def format_repo_lines(repo: Dict[str, Any]) -> Tuple[str, str, str, str]:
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

    pushed = _parse_github_time(
        repo.get("pushed_at") or repo.get("updated_at") or repo.get("created_at")
    )
    recent = pushed.astimezone().strftime("%Y-%m-%d") if pushed is not None else "未知"

    return (
        "项目名: %s" % name,
        "项目描述: %s" % description,
        "项目标签: %s" % tags,
        "项目star: %s 协议: %s 最近更改: %s" % (star_text, spdx, recent),
    )


def _escape_md(text: str) -> str:
    """转义会破坏 Markdown 行内结构的字符，保留中文与常见标点。"""
    for ch in ("\\", "`", "*", "_", "[", "]", "<", ">"):
        text = text.replace(ch, "\\" + ch)
    return text


def format_markdown(repos: List[Dict[str, Any]]) -> str:
    """真正的 Markdown 文档：一级标题 + 每个项目二级标题与无序列表。"""
    lines = [
        "# GitHub 项目汇总",
        "",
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
            "- **最近更改**：%s" % recent,
        ]
    return "\n".join(lines) + "\n"


def format_plain_text(repos: List[Dict[str, Any]]) -> str:
    """每个项目一个四行文本块，块与块之间空一行。"""
    return "\n\n".join(format_repo(repo) for repo in repos)


def format_content(repos: List[Dict[str, Any]], fmt: str) -> str:
    return format_markdown(repos) if fmt == "md" else format_plain_text(repos)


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

    WINDOW_WIDTH = 540
    TOKEN_HEIGHT = 320
    MAIN_HEIGHT = 520

    def __init__(self, root: tk.Tk, token_file: Optional[Path] = None) -> None:
        self.root = root
        self.token_file = Path(token_file) if token_file is not None else TOKEN_FILE
        self.token = load_token(self.token_file)
        self.current_view = ""
        self._validating = False
        self._copying = False
        self._exporting = False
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

    def _apply_window_height(self, height: int) -> None:
        """两个视图高度不同：Token 视图较矮，带格式说明的主视图较高。"""
        width = self.WINDOW_WIDTH
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        x = max(0, (screen_w - width) // 2)
        y = max(0, (screen_h - height) // 2 - 20)
        self.root.geometry("%dx%d+%d+%d" % (width, height, x, y))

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
        box = tk.Frame(self.main_frame, bg=BG)
        box.pack(expand=True)

        # 按钮上方固定展示输出格式说明；主视图仍然只有下面这一个按钮。
        format_card = tk.Frame(
            box,
            bg=CARD,
            highlightbackground=BORDER,
            highlightthickness=1,
        )
        format_card.pack(fill="x", pady=(0, 18))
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
            text="每个项目 4 行，项目之间空一行；无内容填「无」，无协议填「未声明」。",
            font=(self._font, 9),
            bg=CARD,
            fg=MUTED,
            anchor="w",
            justify="left",
            wraplength=444,
        ).pack(fill="x", pady=(3, 8))

        preview = (
            "项目名: 项目名称\n"
            "项目描述: 项目简介\n"
            "项目标签: 标签1,标签2,标签3\n"
            "项目star: 星标数 协议: 协议名 最近更改: YYYY-MM-DD"
        )
        tk.Label(
            format_inner,
            text=preview,
            font=(self._font, 10),
            bg=CARD,
            fg="#374151",
            anchor="w",
            justify="left",
        ).pack(fill="x")
        tk.Label(
            format_inner,
            text="上方预览为 txt / 剪贴板纯文本块；勾选 MD 导出的文件为 # 标题 + 列表排版。\n最近更改为最近一次推送日期（本机时区）。",
            font=(self._font, 9),
            bg=CARD,
            fg=MUTED,
            anchor="w",
            justify="left",
            wraplength=444,
        ).pack(fill="x", pady=(8, 0))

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

        self.status_var = tk.StringVar(value="复制到剪贴板，或勾选 MD / txt 导出为文件")
        self.status_label = tk.Label(
            box,
            textvariable=self.status_var,
            font=(self._font, 9),
            bg=BG,
            fg=MUTED,
            justify="center",
            wraplength=440,
        )
        self.status_label.pack(pady=(14, 0))

    # ----- 视图切换与文字 --------------------------------------------------

    def _show_token(self) -> None:
        self.main_frame.pack_forget()
        self.token_frame.pack(fill="both", expand=True)
        self._apply_window_height(self.TOKEN_HEIGHT)
        self.current_view = "token"
        self.token_entry.focus_set()

    def _show_main(self) -> None:
        self.token_frame.pack_forget()
        self.main_frame.pack(fill="both", expand=True)
        self._apply_window_height(self.MAIN_HEIGHT)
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

    # ----- 后台任务与结果回收（避免在子线程里直接操作 Tk） ------------------

    def _start_worker(self, target: Callable[[], None]) -> None:
        self._pending_jobs += 1
        threading.Thread(target=target, daemon=True).start()
        if self._poll_job is None:
            self._poll_job = self.root.after(50, self._poll_queue)

    def _poll_queue(self) -> None:
        self._poll_job = None
        while True:
            try:
                kind, payload = self._queue.get_nowait()
            except queue.Empty:
                break
            self._pending_jobs -= 1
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

    def _copy_worker(self, token: str) -> None:
        try:
            repos = fetch_all_repos(token)
            content = format_content(repos, "md")
        except AuthError as exc:
            self._queue.put(("copy_error", ("auth", str(exc))))
        except AppError as exc:
            self._queue.put(("copy_error", ("other", str(exc))))
        except Exception:
            self._queue.put(("copy_error", ("other", "获取项目时发生未知错误，请稍后重试。")))
        else:
            self._queue.put(("copied", (content, len(repos))))

    def _export_worker(self, token: str, target: Path, fmt: str) -> None:
        try:
            repos = fetch_all_repos(token)
            content = format_content(repos, fmt)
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
        self._start_worker(lambda: self._copy_worker(token))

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
        self._start_worker(lambda: self._export_worker(token, target, fmt))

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

    def _on_close(self) -> None:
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
