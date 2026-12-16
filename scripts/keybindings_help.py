#!/usr/bin/env python3
"""Kitty 快捷键与常用命令帮助面板（配置外置至 config/keybindings_config.json）。"""

from __future__ import annotations

import curses
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import unicodedata
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

GroupList = List[Tuple[str, List[Tuple[str, str]]]]
PageEntry = Tuple[str, GroupList, Set[str]]


def load_help_data(data_path: Path) -> Tuple[GroupList, List[PageEntry]]:
    """从 JSON 文件加载 Kitty 默认分组与扩展页签数据（含进程匹配规则）。"""
    if not data_path.is_file():
        return [], []
    try:
        raw = json.loads(data_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return [], []

    kitty_groups: GroupList = []
    for grp in raw.get("kitty_default_groups", []):
        name = str(grp.get("name", ""))
        entries = [(str(k), str(v)) for k, v in grp.get("entries", [])]
        if name and entries:
            kitty_groups.append((name, entries))

    extra_pages: List[PageEntry] = []
    for page in raw.get("extra_pages", []):
        page_name = str(page.get("name", ""))
        match_procs = {str(p).strip().lower() for p in page.get("match_processes", []) if str(p).strip()}
        groups: GroupList = []
        for grp in page.get("groups", []):
            gname = str(grp.get("name", ""))
            entries = [(str(k), str(v)) for k, v in grp.get("entries", [])]
            if gname and entries:
                groups.append((gname, entries))
        if page_name and groups:
            extra_pages.append((page_name, groups, match_procs))

    return kitty_groups, extra_pages


def detect_underlying_process() -> Optional[str]:
    """通过 kitty @ ls 探测被当前 overlay 覆盖的底层窗口前台进程名。"""
    try:
        res = subprocess.run(
            ["kitty", "@", "ls"],
            capture_output=True,
            text=True,
            timeout=0.25,
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return None
        os_windows = json.loads(res.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return None

    self_id_str = os.environ.get("KITTY_WINDOW_ID", "").strip()
    self_id = int(self_id_str) if self_id_str.isdigit() else None

    focused_os = next((w for w in os_windows if w.get("is_focused")), None)
    if not focused_os and os_windows:
        focused_os = os_windows[0]
    if not focused_os:
        return None

    tabs = focused_os.get("tabs", [])
    focused_tab = next((t for t in tabs if t.get("is_focused")), None)
    if not focused_tab and tabs:
        focused_tab = tabs[0]
    if not focused_tab:
        return None

    windows = focused_tab.get("windows", [])
    win_by_id = {w.get("id"): w for w in windows if w.get("id") is not None}

    target_win = None
    history = focused_tab.get("active_window_history", [])
    if isinstance(history, list) and history:
        for wid in history:
            if wid != self_id and wid in win_by_id:
                target_win = win_by_id[wid]
                break

    if target_win is None:
        for w in windows:
            if w.get("id") != self_id:
                target_win = w
                break

    if not target_win:
        return None

    fg_procs = target_win.get("foreground_processes", [])
    for proc in fg_procs:
        cmdline = proc.get("cmdline") or []
        if cmdline:
            base = os.path.basename(str(cmdline[0])).lstrip("-").lower()
            if base:
                return base
    return None


def char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def display_width(text: str) -> int:
    return sum(char_width(ch) for ch in text)


def truncate_text(text: str, max_width: int) -> str:
    if max_width <= 0:
        return ""
    if display_width(text) <= max_width:
        return text
    if max_width <= 1:
        return "…"
    out: List[str] = []
    width = 0
    for ch in text:
        cw = char_width(ch)
        if width + cw > max_width - 1:
            break
        out.append(ch)
        width += cw
    return "".join(out) + "…"


def wrap_text(text: str, max_width: int) -> List[str]:
    """按显示宽度自动折行，优先在空格处断行以保持语法完整。"""
    if max_width <= 1:
        return [text[:1]] if text else [""]
    if display_width(text) <= max_width:
        return [text]

    lines: List[str] = []
    remaining = text
    while remaining:
        if display_width(remaining) <= max_width:
            lines.append(remaining)
            break
        width = 0
        cut_idx = 0
        last_space_idx = -1
        for i, ch in enumerate(remaining):
            cw = char_width(ch)
            if width + cw > max_width:
                break
            width += cw
            cut_idx = i + 1
            if ch == " ":
                last_space_idx = i
        if last_space_idx > 0:
            lines.append(remaining[:last_space_idx].rstrip())
            remaining = remaining[last_space_idx + 1 :].lstrip()
        else:
            split_at = max(1, cut_idx)
            lines.append(remaining[:split_at])
            remaining = remaining[split_at:]
    return lines or [""]


def pad_right(text: str, target_width: int) -> str:
    diff = target_width - display_width(text)
    return text + (" " * diff if diff > 0 else "")


def safe_addstr(stdscr: curses.window, y: int, x: int, text: str, attr: int = 0) -> None:
    try:
        stdscr.addstr(y, x, text, attr)
    except curses.error:
        pass


def safe_insstr(stdscr: curses.window, y: int, x: int, text: str, attr: int = 0) -> None:
    try:
        stdscr.insstr(y, x, text, attr)
    except curses.error:
        pass


def addstr_with_slash_highlight(
    stdscr: curses.window,
    y: int,
    x: int,
    text: str,
    base_attr: int,
    slash_attr: int,
) -> None:
    """绘制文本，并对独立的并列分隔符 '/'（含行首/行尾跨行情况）着色高亮。"""
    tokens = re.split(r"((?:^| )/(?: |$))", text)
    cur_x = x
    for tok in tokens:
        if not tok:
            continue
        if tok in ("/", " /", "/ ", " / "):
            for ch in tok:
                if ch == "/":
                    safe_addstr(stdscr, y, cur_x, "/", slash_attr)
                else:
                    safe_addstr(stdscr, y, cur_x, ch, base_attr)
                cur_x += 1
        else:
            safe_addstr(stdscr, y, cur_x, tok, base_attr)
            cur_x += display_width(tok)


def parse_custom_maps(conf_path: Path) -> List[Tuple[str, str]]:
    if not conf_path.is_file():
        return []
    items: List[Tuple[str, str]] = []
    kitty_mod = "ctrl+shift"
    try:
        raw_lines = conf_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

    value_flags = {"--mode", "--when-focus-on", "--allow-fallback"}
    for line in raw_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("kitty_mod"):
            parts = stripped.split(None, 1)
            if len(parts) == 2:
                kitty_mod = parts[1].strip()
            continue
        if not stripped.startswith("map "):
            continue
        rest = stripped[4:].strip()
        while rest.startswith("--"):
            tokens = rest.split(None, 1)
            if len(tokens) < 2:
                rest = ""
                break
            flag, rest = tokens[0], tokens[1].strip()
            if "=" not in flag and flag in value_flags:
                val_tokens = rest.split(None, 1)
                if len(val_tokens) < 2:
                    rest = ""
                    break
                rest = val_tokens[1].strip()
        if not rest:
            continue
        parts = rest.split(None, 1)
        if len(parts) < 2:
            continue
        key_expr, action = parts[0], parts[1]
        key_readable = re.sub(r"\bkitty_mod\b", kitty_mod, key_expr)
        items.append((key_readable, action))
    return items


def build_render_lines(
    groups: GroupList, inner_width: int, total_width: int
) -> List[Tuple[str, str, str]]:
    """生成 (行类型, 左列/整行文本, 右列文本) 列表。
    - 窗口总宽度 < 80：列表排版（上下排布，说明与快捷键均左对齐）。
    - 窗口总宽度 >= 80：表格排版（右侧最多占 50%，其余空间分配给左侧）。
    """
    lines: List[Tuple[str, str, str]] = []
    use_list_mode = total_width < 80

    max_desc_len = 0
    for _, entries in groups:
        for _, desc_text in entries:
            max_desc_len = max(max_desc_len, display_width(desc_text))

    desc_col_width = min(max_desc_len, inner_width // 2)
    key_col_width = max(18, inner_width - desc_col_width - 3)

    for idx, (group_name, entries) in enumerate(groups):
        if idx > 0:
            lines.append(("blank", "", ""))
        header = f" {group_name} "
        rule_len = max(0, inner_width - display_width(header) - 2)
        lines.append(("header", header, "─" * rule_len))
        for entry_idx, (key_text, desc_text) in enumerate(entries):
            parity = entry_idx % 2
            if use_list_mode:
                for kw in wrap_text(key_text, inner_width):
                    lines.append((f"key_{parity}", kw, ""))
                for dw in wrap_text(desc_text, inner_width):
                    lines.append((f"item_{parity}", dw, ""))
            else:
                left_wrapped = wrap_text(key_text, key_col_width)
                right_wrapped = wrap_text(desc_text, desc_col_width)
                row_count = max(len(left_wrapped), len(right_wrapped))
                for r in range(row_count):
                    l_text = left_wrapped[r] if r < len(left_wrapped) else ""
                    r_text = right_wrapped[r] if r < len(right_wrapped) else ""
                    lines.append((f"pair_{parity}", pad_right(l_text, key_col_width), r_text))
    return lines


def run_ui(stdscr: curses.window, conf_path: Path, data_path: Path) -> None:
    if hasattr(curses, "set_escdelay"):
        curses.set_escdelay(25)
    curses.curs_set(0)
    curses.use_default_colors()
    curses.mouseinterval(0)
    curses.mousemask(
        curses.BUTTON1_PRESSED
        | curses.BUTTON4_PRESSED
        | getattr(curses, "BUTTON5_PRESSED", 0x200000)
    )
    stdscr.keypad(True)
    stdscr.timeout(100)

    resized = False

    def handle_sigwinch(_signum: int, _frame: object) -> None:
        nonlocal resized
        resized = True

    signal.signal(signal.SIGWINCH, handle_sigwinch)

    if curses.has_colors():
        if curses.COLORS >= 256:
            bg = 235      # Monokai 主背景 (#262626)
            bg_alt = 236  # 交替行微亮背景 (#303030)
            curses.init_pair(1, 240, bg)      # 边框与分组横线
            curses.init_pair(2, 73, bg)       # 主背景分隔符 / 与分组标题
            curses.init_pair(3, 251, bg)      # 主背景正文（亮灰白）
            curses.init_pair(4, bg, 73)       # 激活页签
            curses.init_pair(5, 251, bg_alt)  # 交替行正文（亮灰白 + 微亮灰底）
            curses.init_pair(6, 73, bg_alt)   # 交替行分隔符 /
            curses.init_pair(7, 246, bg)      # 未激活页签与底栏提示
            curses.init_pair(8, 251, bg)      # 默认背景填充
            curses.init_pair(9, 240, bg_alt)  # 交替行中间竖线 │
            stdscr.bkgd(" ", curses.color_pair(8))
        else:
            curses.init_pair(1, curses.COLOR_WHITE, -1)
            curses.init_pair(2, curses.COLOR_CYAN, -1)
            curses.init_pair(3, curses.COLOR_WHITE, -1)
            curses.init_pair(4, curses.COLOR_BLACK, curses.COLOR_CYAN)
            curses.init_pair(5, curses.COLOR_WHITE, -1)
            curses.init_pair(6, curses.COLOR_CYAN, -1)
            curses.init_pair(7, curses.COLOR_WHITE, -1)
            curses.init_pair(8, curses.COLOR_WHITE, -1)
            curses.init_pair(9, curses.COLOR_WHITE, -1)

    default_kitty_groups, extra_pages = load_help_data(data_path)
    custom_maps = parse_custom_maps(conf_path)
    kitty_groups: GroupList = []
    if custom_maps:
        kitty_groups.append(("当前自定义配置（kitty.conf）", custom_maps))
    kitty_groups.extend(default_kitty_groups)

    pages: List[PageEntry] = [("Kitty", kitty_groups, set())] + extra_pages
    current_page = 0
    fg_proc = detect_underlying_process()
    if fg_proc:
        for idx, (_, _, match_procs) in enumerate(pages):
            if fg_proc in match_procs:
                current_page = idx
                break
    scroll_offsets: Dict[int, int] = {i: 0 for i in range(len(pages))}
    last_size: Tuple[int, int] = stdscr.getmaxyx()
    needs_redraw = True
    max_scroll = 0
    content_height = 1
    tab_hitboxes: List[Tuple[int, int, int]] = []

    while True:
        try:
            term_size = os.get_terminal_size()
            real_size = (term_size.lines, term_size.columns)
        except OSError:
            real_size = stdscr.getmaxyx()

        if real_size != last_size:
            resized = False
            last_size = real_size
            try:
                curses.resizeterm(real_size[0], real_size[1])
            except curses.error:
                pass
            stdscr.clear()
            needs_redraw = True
        elif resized:
            resized = False
            needs_redraw = True

        if needs_redraw:
            needs_redraw = False
            height, width = stdscr.getmaxyx()
            stdscr.erase()

            if height < 8 or width < 24:
                msg = truncate_text("窗口过小，请调大尺寸", max(1, width - 1))
                safe_addstr(stdscr, 0, 0, msg)
                stdscr.refresh()
            else:
                border_attr = curses.color_pair(1) if curses.has_colors() else curses.A_NORMAL
                border_alt_attr = curses.color_pair(9) if curses.has_colors() else curses.A_NORMAL
                row_attr_a = curses.color_pair(3) if curses.has_colors() else curses.A_NORMAL
                row_attr_b = curses.color_pair(5) if curses.has_colors() else curses.A_NORMAL
                slash_attr_a = (
                    (curses.color_pair(2) | curses.A_BOLD)
                    if curses.has_colors()
                    else curses.A_BOLD
                )
                slash_attr_b = (
                    (curses.color_pair(6) | curses.A_BOLD)
                    if curses.has_colors()
                    else curses.A_BOLD
                )
                header_attr = (
                    (curses.color_pair(2) | curses.A_BOLD)
                    if curses.has_colors()
                    else curses.A_BOLD
                )
                active_tab_attr = (
                    (curses.color_pair(4) | curses.A_BOLD)
                    if curses.has_colors()
                    else curses.A_REVERSE
                )
                inactive_tab_attr = curses.color_pair(7) if curses.has_colors() else curses.A_DIM
                hint_attr = curses.color_pair(7) if curses.has_colors() else curses.A_DIM

                inner_width = width - 4
                content_start_y = 3
                content_height = height - 6
                sep_y = height - 3
                bar_y = height - 2
                bot_y = height - 1

                _, active_groups, _ = pages[current_page]
                render_lines = build_render_lines(active_groups, inner_width, width)
                max_scroll = max(0, len(render_lines) - content_height)
                scroll_offset = max(0, min(scroll_offsets[current_page], max_scroll))
                scroll_offsets[current_page] = scroll_offset

                # 0. 顶部边框
                title = " 快捷键与语法帮助 "
                top_fill = max(0, width - 2 - display_width(title) - 1)
                top_line = f"╭─{title}{'─' * top_fill}╮"
                safe_addstr(stdscr, 0, 0, truncate_text(top_line, width), border_attr)

                # 1. 页签栏
                safe_addstr(stdscr, 1, 0, "│", border_attr)
                safe_addstr(stdscr, 1, width - 1, "│", border_attr)
                tab_hitboxes = []
                cursor_x = 2
                for idx, (page_name, _, _) in enumerate(pages):
                    label = f" {idx + 1}:{page_name} "
                    lw = display_width(label)
                    if cursor_x + lw > width - 2:
                        break
                    attr = active_tab_attr if idx == current_page else inactive_tab_attr
                    safe_addstr(stdscr, 1, cursor_x, label, attr)
                    tab_hitboxes.append((cursor_x, cursor_x + lw - 1, idx))
                    cursor_x += lw + 1

                # 2. 页签分隔线
                safe_addstr(stdscr, 2, 0, "├" + "─" * (width - 2) + "┤", border_attr)

                # 3 .. height-4. 内容区
                for row in range(content_height):
                    y = content_start_y + row
                    safe_addstr(stdscr, y, 0, "│", border_attr)
                    safe_addstr(stdscr, y, width - 1, "│", border_attr)
                    line_idx = scroll_offset + row
                    if line_idx < len(render_lines):
                        kind, left_text, right_text = render_lines[line_idx]
                        if kind == "header":
                            safe_addstr(stdscr, y, 2, "──", border_attr)
                            title_x = 4
                            safe_addstr(
                                stdscr,
                                y,
                                title_x,
                                truncate_text(left_text, max(0, inner_width - 2)),
                                header_attr,
                            )
                            rule_x = title_x + display_width(left_text)
                            if rule_x < 2 + inner_width and right_text:
                                safe_addstr(
                                    stdscr,
                                    y,
                                    rule_x,
                                    truncate_text(right_text, 2 + inner_width - rule_x),
                                    border_attr,
                                )
                        elif kind in ("key_0", "key_1", "item_0", "item_1"):
                            is_alt = kind.endswith("_1")
                            r_attr = row_attr_b if is_alt else row_attr_a
                            s_attr = slash_attr_b if is_alt else slash_attr_a
                            if is_alt:
                                safe_addstr(stdscr, y, 1, " " * (width - 2), r_attr)
                            addstr_with_slash_highlight(stdscr, y, 2, left_text, r_attr, s_attr)
                        elif kind in ("pair_0", "pair_1"):
                            is_alt = kind.endswith("_1")
                            r_attr = row_attr_b if is_alt else row_attr_a
                            s_attr = slash_attr_b if is_alt else slash_attr_a
                            b_attr = border_alt_attr if is_alt else border_attr
                            if is_alt:
                                safe_addstr(stdscr, y, 1, " " * (width - 2), r_attr)
                            addstr_with_slash_highlight(stdscr, y, 2, left_text, r_attr, s_attr)
                            sep_x = 2 + display_width(left_text)
                            safe_addstr(stdscr, y, sep_x, " │ ", b_attr)
                            if right_text:
                                addstr_with_slash_highlight(
                                    stdscr, y, sep_x + 3, right_text, r_attr, s_attr
                                )

                # height-3. 底部分隔线
                safe_addstr(stdscr, sep_y, 0, "├" + "─" * (width - 2) + "┤", border_attr)

                # height-2. 底部简洁快捷键栏
                safe_addstr(stdscr, bar_y, 0, "│", border_attr)
                safe_addstr(stdscr, bar_y, width - 1, "│", border_attr)
                progress = (
                    "100%"
                    if max_scroll == 0
                    else f"{int(round((scroll_offset / max_scroll) * 100))}%"
                )
                left_hint = "↑/↓/滚轮 5行 | Ctrl-d/u 半屏 | Tab/1-9 切页 | g/G 首尾 | q 退出"
                right_width = display_width(progress)
                avail_left = max(0, inner_width - right_width - 2)
                left_clipped = truncate_text(left_hint, avail_left)
                gap = max(1, inner_width - display_width(left_clipped) - right_width)
                status_text = f"{left_clipped}{' ' * gap}{progress}"
                safe_addstr(stdscr, bar_y, 2, truncate_text(status_text, inner_width), hint_attr)

                # height-1. 底部边框
                safe_addstr(stdscr, bot_y, 0, "╰" + "─" * (width - 2), border_attr)
                safe_insstr(stdscr, bot_y, width - 1, "╯", border_attr)

                stdscr.refresh()

        ch = stdscr.getch()
        if ch == -1:
            continue

        step_lines = 5
        half_page = max(1, content_height // 2)
        scroll_offset = scroll_offsets[current_page]

        if ch == curses.KEY_RESIZE:
            continue
        elif ch in (ord("q"), ord("Q"), 27):
            break
        elif ch in (curses.KEY_DOWN, ord("j")):
            scroll_offsets[current_page] = min(max_scroll, scroll_offset + step_lines)
            needs_redraw = True
        elif ch in (curses.KEY_UP, ord("k")):
            scroll_offsets[current_page] = max(0, scroll_offset - step_lines)
            needs_redraw = True
        elif ch in (4, curses.KEY_NPAGE):  # Ctrl-d / PageDown
            scroll_offsets[current_page] = min(max_scroll, scroll_offset + half_page)
            needs_redraw = True
        elif ch in (21, curses.KEY_PPAGE):  # Ctrl-u / PageUp
            scroll_offsets[current_page] = max(0, scroll_offset - half_page)
            needs_redraw = True
        elif ch in (ord("g"), curses.KEY_HOME):
            scroll_offsets[current_page] = 0
            needs_redraw = True
        elif ch in (ord("G"), curses.KEY_END):
            scroll_offsets[current_page] = max_scroll
            needs_redraw = True
        elif ch == 9:  # Tab
            current_page = (current_page + 1) % len(pages)
            needs_redraw = True
        elif ch == curses.KEY_BTAB:  # Shift+Tab
            current_page = (current_page - 1) % len(pages)
            needs_redraw = True
        elif ord("1") <= ch <= ord("9"):
            target = ch - ord("1")
            if target < len(pages):
                current_page = target
                needs_redraw = True
        elif ch == curses.KEY_MOUSE:
            try:
                _, mx, my, _, bstate = curses.getmouse()
            except curses.error:
                continue
            if bstate & curses.BUTTON4_PRESSED:
                scroll_offsets[current_page] = max(0, scroll_offset - step_lines)
                needs_redraw = True
            elif bstate & getattr(curses, "BUTTON5_PRESSED", 0x200000):
                scroll_offsets[current_page] = min(max_scroll, scroll_offset + step_lines)
                needs_redraw = True
            elif bstate & (curses.BUTTON1_CLICKED | curses.BUTTON1_PRESSED):
                if my == 1:
                    for x1, x2, page_idx in tab_hitboxes:
                        if x1 <= mx <= x2:
                            current_page = page_idx
                            needs_redraw = True
                            break


def main() -> int:
    os.environ.setdefault("ESCDELAY", "25")
    lock_path = Path(os.path.expanduser("~/.cache/kitty_keybindings_help.lock"))
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.close()
        return 0

    try:
        conf_arg = sys.argv[1] if len(sys.argv) > 1 else "~/.config/kitty/kitty.conf"
        conf_path = Path(os.path.expanduser(conf_arg))
        default_data = Path(__file__).resolve().parent.parent / "config" / "keybindings_config.json"
        data_arg = sys.argv[2] if len(sys.argv) > 2 else str(default_data)
        data_path = Path(os.path.expanduser(data_arg))
        curses.wrapper(run_ui, conf_path, data_path)
    finally:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        lock_file.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
