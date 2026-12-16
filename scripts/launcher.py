#!/usr/bin/env python3
"""Kitty which-key 风格可视化启动器（左侧菜单 + 右侧项目切换）。"""

import curses
import fcntl
import json
import os
import select
import shlex
import signal
import subprocess
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


LOCK_PATH = Path.home() / ".cache" / "kitty_launcher.lock"
GIT_CACHE_PATH = Path.home() / ".cache" / "kitty_launcher_git_cache.json"
DATA_PATH = Path(__file__).resolve().parent.parent / "config" / "launcher_config.json"
WORK_CONFIG_PATH = Path.home() / "bin" / "work.json"


def get_kitty_bin() -> str:
    """优先使用当前运行的 Kitty 二进制，避免多版本冲突。"""
    install_dir = os.environ.get("KITTY_INSTALLATION_DIR")
    if install_dir:
        candidate = Path(install_dir).parent / "bin" / "kitty"
        if candidate.is_file():
            return str(candidate)
    return "kitty"


def display_width(text: str) -> int:
    """计算字符串在终端中的显示宽度（兼容中文与宽字符）。"""
    width = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        eaw = unicodedata.east_asian_width(ch)
        width += 2 if eaw in ("F", "W") else 1
    return width


def truncate_to_width(text: str, max_width: int) -> str:
    """按终端显示宽度截断字符串。"""
    if max_width <= 0:
        return ""
    if display_width(text) <= max_width:
        return text
    result = []
    current = 0
    limit = max(0, max_width - 1)
    for ch in text:
        w = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1)
        if current + w > limit:
            break
        result.append(ch)
        current += w
    return "".join(result) + "…"


def wrap_to_width(text: str, max_width: int) -> list[str]:
    """按终端显示宽度自动折行。"""
    if max_width <= 1:
        return [text[:1]] if text else [""]
    lines: list[str] = []
    buf: list[str] = []
    cur_w = 0
    for ch in text:
        w = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1)
        if cur_w + w > max_width and buf:
            lines.append("".join(buf))
            buf = [ch]
            cur_w = w
        else:
            buf.append(ch)
            cur_w += w
    if buf or not lines:
        lines.append("".join(buf))
    return lines


def detect_underlying_window() -> tuple[str | None, str, bool]:
    """通过 kitty @ ls 获取底层聚焦窗口的 ID、工作目录与提示符状态。"""
    fallback_cwd = os.getcwd()
    kitty_win_id = os.environ.get("KITTY_WINDOW_ID")
    try:
        proc = subprocess.run(
            [get_kitty_bin(), "@", "ls"],
            capture_output=True,
            text=True,
            timeout=0.25,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return None, fallback_cwd, False
        os_windows = json.loads(proc.stdout)
    except Exception:
        return None, fallback_cwd, False

    focused_os = next((w for w in os_windows if w.get("is_focused") or w.get("is_active")), None)
    if not focused_os:
        return None, fallback_cwd, False
    focused_tab = next((t for t in focused_os.get("tabs", []) if t.get("is_focused") or t.get("is_active")), None)
    if not focused_tab:
        return None, fallback_cwd, False

    windows = focused_tab.get("windows", [])
    win_by_id = {str(w.get("id")): w for w in windows}
    history = [str(wid) for wid in focused_tab.get("active_window_history", [])]

    target_win = None
    if kitty_win_id and kitty_win_id in history:
        idx = history.index(kitty_win_id)
        for cand_id in history[idx + 1:]:
            if cand_id in win_by_id:
                target_win = win_by_id[cand_id]
                break
    if not target_win:
        for w in windows:
            if str(w.get("id")) != kitty_win_id:
                target_win = w
                break

    if target_win:
        target_id = str(target_win.get("id"))
        at_prompt = bool(target_win.get("at_prompt", False))
        cwd = target_win.get("cwd")
        if cwd and os.path.isdir(cwd):
            return target_id, cwd, at_prompt
        return target_id, fallback_cwd, at_prompt
    return None, fallback_cwd, False


def is_self_focused() -> bool:
    """检查当前启动器窗口是否仍处于活跃且聚焦状态。"""
    kitty_win_id = os.environ.get("KITTY_WINDOW_ID")
    if not kitty_win_id:
        return True
    try:
        proc = subprocess.run(
            [get_kitty_bin(), "@", "ls"],
            capture_output=True,
            text=True,
            timeout=0.2,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout:
            return True
        os_windows = json.loads(proc.stdout)
    except Exception:
        return True

    for os_win in os_windows:
        for tab in os_win.get("tabs", []):
            for win in tab.get("windows", []):
                if str(win.get("id")) == kitty_win_id:
                    return bool(win.get("is_active")) and bool(win.get("is_focused"))
    return True


def load_menu_data() -> dict:
    """加载启动器 JSON 配置。"""
    with open(DATA_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def load_work_projects() -> list[tuple[str, str]]:
    """读取 ~/bin/work.json 扫描项目目录，返回 [(展示名, 完整路径), ...]。"""
    if not WORK_CONFIG_PATH.is_file():
        return []
    try:
        with open(WORK_CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        return []

    if not isinstance(cfg, dict):
        return []

    roots = [os.path.normpath(os.path.expanduser(p)) for p in cfg.get("roots", []) if isinstance(p, str)]
    expand_set = {os.path.normpath(os.path.expanduser(p)) for p in cfg.get("expand", []) if isinstance(p, str)}
    exclude_set = {os.path.normpath(os.path.expanduser(p)) for p in cfg.get("exclude", []) if isinstance(p, str)}
    ignore_hidden = bool(cfg.get("ignore_hidden", True))

    def list_subdirs(parent: str) -> list[str]:
        try:
            entries = sorted(os.scandir(parent), key=lambda e: e.name.lower())
        except OSError:
            return []
        dirs = []
        for entry in entries:
            if ignore_hidden and entry.name.startswith("."):
                continue
            try:
                if not entry.is_dir(follow_symlinks=True):
                    continue
            except OSError:
                continue
            full_path = os.path.normpath(entry.path)
            if full_path in exclude_set:
                continue
            dirs.append(full_path)
        return dirs

    results: list[tuple[str, str]] = []
    seen: set[str] = set()
    for root in roots:
        if not os.path.isdir(root):
            continue
        root_prefix = root.rstrip(os.sep) + os.sep
        for sub in list_subdirs(root):
            targets = list_subdirs(sub) if sub in expand_set else [sub]
            for path in targets:
                if path not in seen:
                    seen.add(path)
                    rel = path[len(root_prefix):] if path.startswith(root_prefix) else path
                    results.append((rel, path))
    return results


def resolve_cmd(cmd: list[str]) -> list[str]:
    """展开命令中的 ~ 路径。"""
    return [os.path.expanduser(arg) if arg.startswith("~") else arg for arg in cmd]


def execute_action(action: dict, target_win_id: str | None, underlying_cwd: str, at_prompt: bool) -> None:
    """在底层终端或指定窗口类型中执行选中的启动器动作。"""
    kitty_bin = get_kitty_bin()

    if action.get("type") == "work_project":
        project_path = action.get("path", "")
        if not project_path:
            return
        if target_win_id and at_prompt:
            subprocess.run(
                [kitty_bin, "@", "focus-window", "--match", f"id:{target_win_id}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=1,
                check=False,
            )
            subprocess.run(
                [kitty_bin, "@", "send-text", "--match", f"id:{target_win_id}", f"cd {shlex.quote(project_path)}\r"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
                check=False,
            )
        else:
            subprocess.run(
                [kitty_bin, "@", "launch", "--type=tab", f"--cwd={project_path}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
                check=False,
            )
        return

    launch_type = action.get("launch_type", "overlay")
    raw_cmd = action.get("cmd", [])
    cmd = resolve_cmd(raw_cmd)

    raw_cwd = action.get("cwd", "inherit")
    if raw_cwd == "inherit":
        cwd = underlying_cwd
    else:
        expanded = os.path.expanduser(raw_cwd)
        cwd = expanded if os.path.isdir(expanded) else underlying_cwd

    if launch_type == "shell" and cmd:
        send_cmd = [kitty_bin, "@", "send-text"]
        if target_win_id:
            send_cmd.extend(["--match", f"id:{target_win_id}"])
        send_cmd.append(" ".join(cmd) + "\r")
        subprocess.run(send_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2, check=False)
        return

    if target_win_id and launch_type in ("overlay", "overlay-main", "float", "window"):
        subprocess.run(
            [kitty_bin, "@", "focus-window", "--match", f"id:{target_win_id}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=1,
            check=False,
        )

    kitty_cmd = [kitty_bin, "@", "launch"]
    if launch_type == "float":
        float_spec = action.get("float_spec", "anchor=center size=75%x75% opacity=0.95")
        kitty_cmd.extend(["--type=float-window", "--float-spec", float_spec])
    else:
        kitty_cmd.append(f"--type={launch_type}")

    if action.get("allow_remote_control"):
        kitty_cmd.append("--allow-remote-control")

    kitty_cmd.append(f"--cwd={cwd}")
    if cmd:
        kitty_cmd.extend(cmd)

    subprocess.run(
        kitty_cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=2,
        check=False,
    )


class GitStatusManager:
    """异步 Git 状态检测管理器（元数据指纹 + 动态 TTL 缓存 + 流式提前终止 + 退出清理）。"""

    FAST_TTL = 30.0
    SLOW_TTL = 180.0
    SLOW_THRESHOLD = 0.5

    def __init__(self, timeout: float = 3.0, max_workers: int = 4) -> None:
        self.timeout = max(0.5, float(timeout))
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="git-status")
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._cache: dict[str, dict] = self._load_cache()
        self._results: dict[str, str] = {
            p: str(entry.get("status", ""))
            for p, entry in self._cache.items()
            if isinstance(entry, dict)
        }
        self._submitted: set[str] = set()
        self._active_procs: set[subprocess.Popen] = set()
        self._dirty = False
        self._cache_modified = False
        self._git_available = True

    @staticmethod
    def _load_cache() -> dict[str, dict]:
        if not GIT_CACHE_PATH.is_file():
            return {}
        try:
            with open(GIT_CACHE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_cache(self) -> None:
        if not self._cache_modified:
            return
        try:
            GIT_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = GIT_CACHE_PATH.with_suffix(".json.tmp")
            with self._lock:
                snapshot = dict(self._cache)
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, ensure_ascii=False)
            os.replace(tmp_path, GIT_CACHE_PATH)
        except Exception:
            pass

    @staticmethod
    def _git_meta_fingerprint(path: str) -> list[float]:
        git_dir = os.path.join(path, ".git")
        if not os.path.exists(git_dir):
            return []
        if os.path.isfile(git_dir):
            try:
                return [os.stat(git_dir).st_mtime]
            except OSError:
                return [0.0]
        mtimes: list[float] = []
        for rel in ("index", "HEAD", os.path.join("logs", "HEAD")):
            try:
                mtimes.append(os.stat(os.path.join(git_dir, rel)).st_mtime)
            except OSError:
                mtimes.append(0.0)
        return mtimes

    def _is_cache_fresh(self, path: str, now: float) -> bool:
        entry = self._cache.get(path)
        if not isinstance(entry, dict):
            return False
        fp = self._git_meta_fingerprint(path)
        if entry.get("git_mtime") != fp:
            return False
        duration = float(entry.get("duration", 0.0))
        status = entry.get("status", "")
        ttl = self.SLOW_TTL if (duration >= self.SLOW_THRESHOLD or status == "timeout") else self.FAST_TTL
        return (now - float(entry.get("checked_at", 0.0))) < ttl

    def get(self, path: str) -> str:
        with self._lock:
            return self._results.get(path, "")

    def consume_dirty(self) -> bool:
        with self._lock:
            val = self._dirty
            self._dirty = False
            return val

    def request(self, paths: list[str]) -> None:
        if self._stop_event.is_set() or not self._git_available:
            return
        with self._lock:
            to_submit = [p for p in paths if p not in self._submitted]
            for p in to_submit:
                self._submitted.add(p)
        for p in to_submit:
            if self._stop_event.is_set():
                break
            try:
                self._executor.submit(self._worker, p)
            except RuntimeError:
                break

    def force_refresh(self, paths: list[str]) -> None:
        """强制刷新指定路径的 Git 状态（忽略缓存）。"""
        if self._stop_event.is_set() or not self._git_available:
            return
        with self._lock:
            for p in paths:
                self._submitted.discard(p)
                self._cache.pop(p, None)
                self._results[p] = ""
            self._dirty = True
            self._cache_modified = True
        self.request(paths)

    def _terminate_proc(self, proc: subprocess.Popen) -> None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass

    def _worker(self, path: str) -> None:
        if self._stop_event.is_set() or not self._git_available:
            return
        now = time.time()
        with self._lock:
            cached = self._cache.get(path)
        if isinstance(cached, dict):
            fp = self._git_meta_fingerprint(path)
            if cached.get("git_mtime") == fp:
                duration = float(cached.get("duration", 0.0))
                status = cached.get("status", "")
                ttl = self.SLOW_TTL if (duration >= self.SLOW_THRESHOLD or status == "timeout") else self.FAST_TTL
                if (now - float(cached.get("checked_at", 0.0))) < ttl:
                    return
        t0 = time.monotonic()
        status = self._check_repo(path)
        duration = time.monotonic() - t0
        if self._stop_event.is_set():
            return
        fp = self._git_meta_fingerprint(path)
        with self._lock:
            self._results[path] = status
            self._cache[path] = {
                "status": status,
                "checked_at": time.time(),
                "duration": round(duration, 3),
                "git_mtime": fp,
            }
            self._dirty = True
            self._cache_modified = True

    def _check_repo(self, path: str) -> str:
        if not os.path.exists(os.path.join(path, ".git")):
            return ""
        env = os.environ.copy()
        env["LC_ALL"] = "C"
        try:
            proc = subprocess.Popen(
                [
                    "git", "-C", path, "--no-optional-locks",
                    "status", "--porcelain=v2", "--branch", "--ignore-submodules=all",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                env=env,
                start_new_session=True,
            )
        except FileNotFoundError:
            self._git_available = False
            return ""
        except Exception:
            return ""

        with self._lock:
            if self._stop_event.is_set():
                self._terminate_proc(proc)
                return ""
            self._active_procs.add(proc)

        has_untracked = False
        is_ahead = False
        deadline = time.monotonic() + self.timeout
        try:
            assert proc.stdout is not None
            while True:
                if self._stop_event.is_set():
                    self._terminate_proc(proc)
                    return ""
                rem = deadline - time.monotonic()
                if rem <= 0:
                    self._terminate_proc(proc)
                    return "timeout"
                wait_slice = min(rem, 0.15)
                ready, _, _ = select.select([proc.stdout], [], [], wait_slice)
                if not ready:
                    continue
                line = proc.stdout.readline()
                if not line:
                    break
                if line.startswith(("1 ", "2 ", "u ")):
                    self._terminate_proc(proc)
                    return "modified"
                if line.startswith("? "):
                    has_untracked = True
                elif line.startswith("# branch.ab "):
                    parts = line.strip().split()
                    if len(parts) >= 3 and parts[2].startswith("+"):
                        try:
                            if int(parts[2][1:]) > 0:
                                is_ahead = True
                        except ValueError:
                            pass
            proc.wait(timeout=0.5)
            if proc.returncode != 0:
                return ""
            if has_untracked:
                return "untracked"
            if is_ahead:
                return "ahead"
            return "clean"
        except Exception:
            self._terminate_proc(proc)
            return ""
        finally:
            try:
                if proc.stdout:
                    proc.stdout.close()
            except Exception:
                pass
            with self._lock:
                self._active_procs.discard(proc)

    def shutdown(self) -> None:
        self._stop_event.set()
        with self._lock:
            procs = list(self._active_procs)
        for proc in procs:
            self._terminate_proc(proc)
        self._executor.shutdown(wait=False, cancel_futures=True)
        self._save_cache()


def safe_addstr(stdscr, y: int, x: int, text: str, attr: int = 0) -> None:
    """安全绘制字符串，防止越界异常。"""
    max_y, max_x = stdscr.getmaxyx()
    if y < 0 or y >= max_y or x < 0 or x >= max_x:
        return
    avail = max_x - x
    if avail <= 0:
        return
    clipped = truncate_to_width(text, avail)
    try:
        stdscr.addstr(y, x, clipped, attr)
    except curses.error:
        pass


def init_colors() -> dict[str, int]:
    """初始化与帮助面板一致的 Monokai 256 色方案。"""
    curses.start_color()
    curses.use_default_colors()
    bg = 235
    bg_sel = 237

    curses.init_pair(1, 251, bg)      # 普通文字（亮灰白）
    curses.init_pair(2, 240, bg)      # 非活跃边框（暗灰）
    curses.init_pair(3, 73, bg)       # 活跃边框 / 分组 / 标题 / 图标（柔和青绿）
    curses.init_pair(4, 215, bg)      # 快捷键（暖橙金）
    curses.init_pair(5, 244, bg)      # 箭头 / 次要提示（中灰）
    curses.init_pair(6, 251, bg_sel)  # 选中行普通文字
    curses.init_pair(7, 215, bg_sel)  # 选中行快捷键
    curses.init_pair(8, 73, bg_sel)   # 选中行分组/图标
    curses.init_pair(9, 244, bg_sel)  # 选中行箭头
    curses.init_pair(10, 114, bg)     # Git 修改（绿）
    curses.init_pair(11, 114, bg_sel) # 选中行 Git 修改（绿）
    curses.init_pair(12, 203, bg)     # Git 超时（红）
    curses.init_pair(13, 203, bg_sel) # 选中行 Git 超时（红）

    return {
        "text": curses.color_pair(1),
        "border": curses.color_pair(2),
        "accent": curses.color_pair(3),
        "key": curses.color_pair(4) | curses.A_BOLD,
        "muted": curses.color_pair(5),
        "sel_text": curses.color_pair(6) | curses.A_BOLD,
        "sel_key": curses.color_pair(7) | curses.A_BOLD,
        "sel_accent": curses.color_pair(8) | curses.A_BOLD,
        "sel_muted": curses.color_pair(9),
        "git_mod": curses.color_pair(10) | curses.A_BOLD,
        "sel_git_mod": curses.color_pair(11) | curses.A_BOLD,
        "git_err": curses.color_pair(12) | curses.A_BOLD,
        "sel_git_err": curses.color_pair(13) | curses.A_BOLD,
        "bg": curses.color_pair(1),
    }


def draw_box_frame(
    stdscr,
    y: int,
    x: int,
    h: int,
    w: int,
    title: str,
    footer: str,
    border_attr: int,
    title_attr: int,
    footer_attr: int,
) -> None:
    """绘制带顶部标题与底部提示的圆角边框。"""
    if h < 2 or w < 4:
        return
    inner_w = w - 2

    # 顶边框
    top_title = f" {truncate_to_width(title, max(2, inner_w - 4))} "
    top_title_w = display_width(top_title)
    right_bar_len = max(0, inner_w - 1 - top_title_w)
    safe_addstr(stdscr, y, x, "╭─", border_attr)
    safe_addstr(stdscr, y, x + 2, top_title, title_attr)
    safe_addstr(stdscr, y, x + 2 + top_title_w, "─" * right_bar_len + "╮", border_attr)

    # 左右竖框
    for row in range(y + 1, y + h - 1):
        safe_addstr(stdscr, row, x, "│", border_attr)
        safe_addstr(stdscr, row, x + w - 1, "│", border_attr)

    # 底边框（最右下角使用 insstr 避免触发终端滚屏）
    bottom_y = y + h - 1
    max_y, max_x = stdscr.getmaxyx()
    if footer:
        hint_text = f" {truncate_to_width(footer, max(2, inner_w - 2))} "
        hint_w = display_width(hint_text)
        left_bar = max(0, inner_w - hint_w - 1)
        safe_addstr(stdscr, bottom_y, x, "╰" + "─" * left_bar, border_attr)
        safe_addstr(stdscr, bottom_y, x + 1 + left_bar, hint_text, footer_attr)
        end_x = x + 1 + left_bar + hint_w
        safe_addstr(stdscr, bottom_y, end_x, "─", border_attr)
        corner_x = end_x + 1
    else:
        safe_addstr(stdscr, bottom_y, x, "╰" + "─" * inner_w, border_attr)
        corner_x = x + w - 1

    if 0 <= bottom_y < max_y and 0 <= corner_x < max_x:
        try:
            if bottom_y == max_y - 1 and corner_x == max_x - 1:
                stdscr.insstr(bottom_y, corner_x, "╯", border_attr)
            else:
                stdscr.addstr(bottom_y, corner_x, "╯", border_attr)
        except curses.error:
            pass


def run_ui(stdscr, menu_data: dict, projects: list[tuple[str, str]], git_mgr: GitStatusManager) -> dict | None:
    """运行双栏启动器界面，返回选中的 action 或 None。"""
    curses.curs_set(0)
    curses.set_escdelay(25)
    curses.mousemask(curses.BUTTON1_PRESSED | curses.BUTTON4_PRESSED | curses.BUTTON5_PRESSED)
    curses.mouseinterval(0)
    stdscr.keypad(True)
    stdscr.idlok(False)
    stdscr.idcok(False)
    stdscr.timeout(100)

    focus_lost = threading.Event()
    stop_focus = threading.Event()

    def _focus_watcher() -> None:
        if stop_focus.wait(0.3):
            return
        while not stop_focus.is_set():
            if not is_self_focused():
                focus_lost.set()
                return
            stop_focus.wait(0.2)

    watcher_thread = threading.Thread(target=_focus_watcher, daemon=True, name="focus-watcher")
    watcher_thread.start()
    try:
        return _run_ui_loop(stdscr, menu_data, projects, git_mgr, focus_lost)
    finally:
        stop_focus.set()


def _run_ui_loop(
    stdscr,
    menu_data: dict,
    projects: list[tuple[str, str]],
    git_mgr: GitStatusManager,
    focus_lost: threading.Event,
) -> dict | None:
    """启动器主渲染与事件循环（左栏菜单 + 右栏项目切换）。"""
    colors = init_colors()
    stdscr.bkgd(" ", colors["bg"])

    root_title = menu_data.get("title", "Launcher")
    nav_stack: list[tuple[str, list[dict], int, int]] = [
        (root_title, menu_data.get("items", []), 0, 0)
    ]

    active_pane = "left"  # "left" | "right"
    proj_selected = 0
    proj_scroll = 0
    search_mode = False
    search_query = ""

    last_size = os.get_terminal_size()
    needs_redraw = True
    left_hitboxes: list[tuple[int, int, int, int]] = []   # (y, x1, x2, item_index)
    right_hitboxes: list[tuple[int, int, int, int]] = []  # (y, x1, x2, filtered_index)
    last_visible_paths: list[str] = []
    left_box_rect = (0, 0, 0, 0)
    right_box_rect = (0, 0, 0, 0)

    while True:
        if focus_lost.is_set():
            return None

        if git_mgr.consume_dirty():
            needs_redraw = True

        real_size = os.get_terminal_size()
        if real_size != last_size:
            last_size = real_size
            curses.resizeterm(real_size.lines, real_size.columns)
            stdscr.clear()
            needs_redraw = True

        title, items, selected_idx, scroll_offset = nav_stack[-1]
        selected_idx = max(0, min(selected_idx, len(items) - 1)) if items else 0

        q_lower = search_query.lower()
        filtered_projects = (
            [(rel, path) for rel, path in projects if q_lower in path.lower()]
            if q_lower
            else projects
        )
        proj_selected = max(0, min(proj_selected, len(filtered_projects) - 1)) if filtered_projects else 0

        if needs_redraw:
            stdscr.erase()
            height, width = stdscr.getmaxyx()
            left_hitboxes.clear()
            right_hitboxes.clear()

            # 1. 计算左栏紧凑宽度（不换行，尽量压缩留空间给右侧）
            breadcrumb = " > ".join(entry[0] for entry in nav_stack)
            left_footer = "Tab→" if width >= 54 else ""
            max_key_w = max((display_width(it.get("key", "")) for it in items), default=1)
            max_item_w = max(
                (
                    max_key_w + 3 + display_width(it.get("icon", "")) + 1 + display_width(it.get("label", ""))
                    for it in items
                ),
                default=14,
            )
            left_inner_w = max(max_item_w + 2, display_width(breadcrumb) + 4, 18)
            show_right = width >= left_inner_w + 22
            if show_right:
                left_w = left_inner_w + 2
                right_x = left_w + 1
                right_w = width - right_x
            else:
                left_w = min(left_inner_w + 2, max(16, width))
                right_x = left_w
                right_w = 0

            box_h = max(3, height)
            inner_h = max(1, box_h - 2)
            left_box_rect = (0, 0, box_h, left_w)

            # 左栏滚动调整
            if selected_idx < scroll_offset:
                scroll_offset = selected_idx
            elif selected_idx >= scroll_offset + inner_h:
                scroll_offset = selected_idx - inner_h + 1
            nav_stack[-1] = (title, items, selected_idx, scroll_offset)

            # 绘制左栏边框
            left_border = colors["accent"] if active_pane == "left" else colors["border"]
            draw_box_frame(
                stdscr, 0, 0, box_h, left_w,
                breadcrumb, left_footer,
                left_border, colors["accent"] | curses.A_BOLD, colors["muted"],
            )

            # 绘制左栏条目（单行不换行）
            left_inner_w = left_w - 2
            visible_left = min(len(items) - scroll_offset, inner_h)
            for row_i in range(max(0, visible_left)):
                item_idx = scroll_offset + row_i
                item = items[item_idx]
                y = 1 + row_i
                is_sel = (active_pane == "left" and item_idx == selected_idx)
                is_group = item.get("type") == "group"

                key_str = item.get("key", "")
                icon_str = item.get("icon", "▸")
                label_str = item.get("label", "")

                row_bg = colors["sel_text"] if is_sel else colors["text"]
                safe_addstr(stdscr, y, 1, " " * left_inner_w, row_bg)

                key_pad = max_key_w - display_width(key_str)
                cur_x = 2 + key_pad
                safe_addstr(stdscr, y, cur_x, key_str, colors["sel_key"] if is_sel else colors["key"])
                cur_x = 2 + max_key_w

                safe_addstr(stdscr, y, cur_x, " → ", colors["sel_muted"] if is_sel else colors["muted"])
                cur_x += 3

                safe_addstr(stdscr, y, cur_x, icon_str, colors["sel_accent"] if is_sel else colors["accent"])
                cur_x += display_width(icon_str) + 1

                avail_label = max(1, (left_w - 2) - cur_x)
                label_attr = (
                    (colors["sel_accent"] if is_group else colors["sel_text"])
                    if is_sel
                    else (colors["accent"] if is_group else colors["text"])
                )
                safe_addstr(stdscr, y, cur_x, truncate_to_width(label_str, avail_label), label_attr)
                left_hitboxes.append((y, 1, left_w - 2, item_idx))

            # 2. 绘制右栏（Projects，占用全部剩余宽度，支持自动换行与搜索）
            if show_right and right_w >= 16:
                right_box_rect = (0, right_x, box_h, right_w)
                right_inner_w = right_w - 2
                right_title = f"Projects ({len(filtered_projects)})"
                if search_mode:
                    right_title = f"Projects ({len(filtered_projects)})  /{search_query}_"
                elif search_query:
                    right_title = f"Projects ({len(filtered_projects)})  /{search_query}"

                right_footer = (
                    "Enter open  Esc cancel"
                    if search_mode
                    else "Tab switch  / filter  r refresh"
                )
                right_border = colors["accent"] if active_pane == "right" else colors["border"]
                draw_box_frame(
                    stdscr, 0, right_x, box_h, right_w,
                    right_title, right_footer,
                    right_border, colors["accent"] | curses.A_BOLD, colors["muted"],
                )

                if not filtered_projects:
                    msg = "无匹配项目" if search_query else "未配置 ~/bin/work.json 或无项目"
                    safe_addstr(stdscr, 1, right_x + 2, msg, colors["muted"])
                else:
                    # 为每个项目计算折行后的行列表（预留 2 列选中指示 + 2 列 Git 图标 + 1 列间距）
                    text_w = max(4, right_inner_w - 7)
                    wrapped_items: list[list[str]] = [
                        wrap_to_width(rel, text_w) for rel, _ in filtered_projects
                    ]

                    # 确保选中项在可视范围内
                    if proj_selected < proj_scroll:
                        proj_scroll = proj_selected
                    else:
                        while proj_scroll < proj_selected:
                            needed = sum(len(wrapped_items[i]) for i in range(proj_scroll, proj_selected + 1))
                            if needed <= inner_h:
                                break
                            proj_scroll += 1

                    visible_paths: list[str] = []
                    cur_y = 1
                    idx = proj_scroll
                    while idx < len(filtered_projects) and cur_y < box_h - 1:
                        rel, full_path = filtered_projects[idx]
                        visible_paths.append(full_path)
                        lines = wrapped_items[idx]
                        is_sel = (active_pane == "right" and idx == proj_selected)
                        row_bg = colors["sel_text"] if is_sel else colors["text"]
                        prefix_attr = colors["sel_accent"] if is_sel else colors["accent"]
                        text_attr = colors["sel_text"] if is_sel else colors["text"]

                        g_status = git_mgr.get(full_path)
                        if g_status == "modified":
                            g_icon, g_attr = "+ ", colors["sel_git_mod"] if is_sel else colors["git_mod"]
                        elif g_status == "untracked":
                            g_icon, g_attr = "??", colors["sel_muted"] if is_sel else colors["muted"]
                        elif g_status == "ahead":
                            g_icon, g_attr = "↑ ", colors["sel_accent"] if is_sel else colors["accent"]
                        elif g_status == "clean":
                            g_icon, g_attr = "○ ", colors["sel_muted"] if is_sel else colors["muted"]
                        elif g_status == "timeout":
                            g_icon, g_attr = "✗ ", colors["sel_git_err"] if is_sel else colors["git_err"]
                        else:
                            g_icon, g_attr = "  ", text_attr

                        for line_i, line_text in enumerate(lines):
                            if cur_y >= box_h - 1:
                                break
                            safe_addstr(stdscr, cur_y, right_x + 1, " " * right_inner_w, row_bg)
                            if line_i == 0:
                                prefix = "▸ " if is_sel else "  "
                                safe_addstr(stdscr, cur_y, right_x + 2, prefix, prefix_attr)
                                safe_addstr(stdscr, cur_y, right_x + 4, g_icon, g_attr)
                            safe_addstr(stdscr, cur_y, right_x + 7, line_text, text_attr)
                            right_hitboxes.append((cur_y, right_x + 1, right_x + right_w - 2, idx))
                            cur_y += 1
                        idx += 1

                    # 仅对当前可见区按需异步发起 Git 状态检测
                    last_visible_paths = visible_paths
                    if visible_paths:
                        git_mgr.request(visible_paths)
            else:
                right_box_rect = (0, 0, 0, 0)

            # 使用 Kitty Synchronized Output 协议原子提交整帧，消除画面撕裂
            os.write(sys.stdout.fileno(), b"\x1b[?2026h")
            try:
                stdscr.refresh()
            finally:
                os.write(sys.stdout.fileno(), b"\x1b[?2026l")
            needs_redraw = False

        ch = stdscr.getch()
        if ch == -1 or ch == curses.KEY_RESIZE:
            continue

        # 右栏搜索输入模式
        if active_pane == "right" and search_mode:
            if ch == 27:  # Esc 退出搜索模式
                search_mode = False
                needs_redraw = True
                continue
            if ch in (10, 13, curses.KEY_ENTER):
                if filtered_projects:
                    return {"type": "work_project", "path": filtered_projects[proj_selected][1]}
                search_mode = False
                needs_redraw = True
                continue
            if ch in (curses.KEY_BACKSPACE, 127, 8):
                search_query = search_query[:-1]
                proj_selected = 0
                proj_scroll = 0
                needs_redraw = True
                continue
            if ch == curses.KEY_UP and filtered_projects:
                proj_selected = (proj_selected - 1) % len(filtered_projects)
                needs_redraw = True
                continue
            if ch == curses.KEY_DOWN and filtered_projects:
                proj_selected = (proj_selected + 1) % len(filtered_projects)
                needs_redraw = True
                continue
            if 32 <= ch <= 126:
                search_query += chr(ch)
                proj_selected = 0
                proj_scroll = 0
                needs_redraw = True
                continue
            continue

        # 退出（q / Esc）
        if ch in (27, ord("q")):
            return None

        # Tab / Shift+Tab 切换左右栏
        if ch in (9, curses.KEY_BTAB):
            if right_box_rect[3] > 0:
                active_pane = "right" if active_pane == "left" else "left"
                needs_redraw = True
            continue

        # 鼠标事件（支持直接点击左/右栏条目与滚轮）
        if ch == curses.KEY_MOUSE:
            try:
                _, mx, my, _, bstate = curses.getmouse()
            except curses.error:
                continue

            in_right = (
                right_box_rect[3] > 0
                and right_box_rect[1] <= mx < right_box_rect[1] + right_box_rect[3]
            )
            if bstate & curses.BUTTON4_PRESSED:
                if in_right and filtered_projects:
                    active_pane = "right"
                    proj_selected = max(0, proj_selected - 1)
                    needs_redraw = True
                elif items:
                    active_pane = "left"
                    nav_stack[-1] = (title, items, max(0, selected_idx - 1), scroll_offset)
                    needs_redraw = True
                continue
            if bstate & curses.BUTTON5_PRESSED:
                if in_right and filtered_projects:
                    active_pane = "right"
                    proj_selected = min(len(filtered_projects) - 1, proj_selected + 1)
                    needs_redraw = True
                elif items:
                    active_pane = "left"
                    nav_stack[-1] = (title, items, min(len(items) - 1, selected_idx + 1), scroll_offset)
                    needs_redraw = True
                continue
            if bstate & curses.BUTTON1_PRESSED:
                handled = False
                for hy, hx1, hx2, hidx in left_hitboxes:
                    if my == hy and hx1 <= mx <= hx2:
                        active_pane = "left"
                        chosen = items[hidx]
                        if chosen.get("type") == "group":
                            nav_stack.append((chosen.get("label", "+group"), chosen.get("items", []), 0, 0))
                            needs_redraw = True
                        else:
                            return chosen
                        handled = True
                        break
                if not handled:
                    for hy, hx1, hx2, hidx in right_hitboxes:
                        if my == hy and hx1 <= mx <= hx2:
                            active_pane = "right"
                            return {"type": "work_project", "path": filtered_projects[hidx][1]}
                if not handled and in_right:
                    active_pane = "right"
                    needs_redraw = True
                elif not handled and left_box_rect[1] <= mx < left_box_rect[1] + left_box_rect[3]:
                    active_pane = "left"
                    needs_redraw = True
            continue

        # 右栏快捷键处理
        if active_pane == "right":
            if ch == ord("/"):
                search_mode = True
                needs_redraw = True
                continue
            if ch == ord("r") and last_visible_paths:
                git_mgr.force_refresh(last_visible_paths)
                needs_redraw = True
                continue
            if ch in (curses.KEY_UP, ord("k")) and filtered_projects:
                proj_selected = (proj_selected - 1) % len(filtered_projects)
                needs_redraw = True
                continue
            if ch in (curses.KEY_DOWN, ord("j")) and filtered_projects:
                proj_selected = (proj_selected + 1) % len(filtered_projects)
                needs_redraw = True
                continue
            if ch == ord("g") and filtered_projects:
                proj_selected = 0
                proj_scroll = 0
                needs_redraw = True
                continue
            if ch == ord("G") and filtered_projects:
                proj_selected = len(filtered_projects) - 1
                needs_redraw = True
                continue
            if ch in (curses.KEY_LEFT, ord("h")):
                active_pane = "left"
                needs_redraw = True
                continue
            if ch in (10, 13, curses.KEY_ENTER) and filtered_projects:
                return {"type": "work_project", "path": filtered_projects[proj_selected][1]}
            continue

        # 左栏快捷键处理
        if ch in (curses.KEY_BACKSPACE, 127, 8, curses.KEY_LEFT, ord("h")):
            if len(nav_stack) > 1:
                nav_stack.pop()
                needs_redraw = True
            continue

        if ch in (curses.KEY_UP, ord("k")):
            if items:
                nav_stack[-1] = (title, items, (selected_idx - 1) % len(items), scroll_offset)
                needs_redraw = True
            continue
        if ch in (curses.KEY_DOWN, ord("j")):
            if items:
                nav_stack[-1] = (title, items, (selected_idx + 1) % len(items), scroll_offset)
                needs_redraw = True
            continue
        if ch == ord("g"):
            if items:
                nav_stack[-1] = (title, items, 0, 0)
                needs_redraw = True
            continue
        if ch == ord("G"):
            if items:
                nav_stack[-1] = (title, items, len(items) - 1, scroll_offset)
                needs_redraw = True
            continue

        if ch in (curses.KEY_RIGHT, ord("l")):
            if items:
                chosen = items[selected_idx]
                if chosen.get("type") == "group":
                    nav_stack.append((chosen.get("label", "+group"), chosen.get("items", []), 0, 0))
                    needs_redraw = True
            continue

        if ch in (10, 13, curses.KEY_ENTER):
            if items:
                chosen = items[selected_idx]
                if chosen.get("type") == "group":
                    nav_stack.append((chosen.get("label", "+group"), chosen.get("items", []), 0, 0))
                    needs_redraw = True
                else:
                    return chosen
            continue

        # 单键直达匹配
        if 32 <= ch <= 126:
            pressed = chr(ch)
            matched = next((it for it in items if it.get("key") == pressed), None)
            if matched:
                if matched.get("type") == "group":
                    nav_stack.append((matched.get("label", "+group"), matched.get("items", []), 0, 0))
                    needs_redraw = True
                else:
                    return matched


def main() -> int:
    os.environ.setdefault("ESCDELAY", "25")

    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock_file = open(LOCK_PATH, "a+", encoding="utf-8")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.close()
        return 0

    git_mgr = None
    try:
        menu_data = load_menu_data()
        projects = load_work_projects()
        timeout = float(menu_data.get("git_status_timeout", 3.0))
        git_mgr = GitStatusManager(timeout=timeout, max_workers=4)
        target_win_id, underlying_cwd, at_prompt = detect_underlying_window()
        selected_action = curses.wrapper(run_ui, menu_data, projects, git_mgr)
    except KeyboardInterrupt:
        selected_action = None
    except Exception as exc:
        sys.stderr.write(f"[ERROR] 启动器运行失败: {exc}\n")
        if git_mgr:
            git_mgr.shutdown()
        lock_file.close()
        return 1
    finally:
        if git_mgr:
            git_mgr.shutdown()

    if selected_action:
        execute_action(selected_action, target_win_id, underlying_cwd, at_prompt)

    try:
        lock_file.close()
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
