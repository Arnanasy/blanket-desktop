"""右侧屏幕边缘呼出的快捷中枢抽屉：
1. 桌面快捷开关（☕ 屏幕常亮防休眠、🌙 一键息屏、☀/☾ 深浅主题、🧰 联动 DeskKit 本地工具箱）
2. 🍅 极简倒计时 / 番茄钟（直接融入桌面大时钟显示）
3. ⚡ 最新文件速取（自动列出「下载 / 桌面」最新产生的 5 个文件，左键打开、右键定位）
4. 📝 随手便签 / 待办（左键勾选划掉、右键删除、回车秒加）
5. 可折叠的自定义分组与主设置入口
"""
import os
from pathlib import Path
import queue
import re
import threading
import time
import tkinter as tk
from tkinter import colorchooser, filedialog, messagebox, simpledialog, ttk

from display_geometry import bounds
from i18n import get_lang, t
from preferences import APP_DIR
from quick_hub import (MAX_NOTES, MAX_NOTE_LEN, KeepAwake, clean_note_text,
                       copy_file_to_clipboard, copy_path_to_clipboard, launch_deskkit,
                       reveal_in_explorer, sanitize_notes, scan_opened_recent_files,
                       scan_recent_files, turn_off_monitors)
from win32 import (user32, GetWindowLongPtr, SetWindowLongPtr, add_exstyle, is_own_window,
                   toplevel_hwnd, GWL_EXSTYLE, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW)

BAR_BG = '#0F172A'
CARD_BG = '#1E293B'
ITEM_BG = '#263349'
ACTIVE_BG = '#334155'
GREEN_ACTIVE = '#15803D'
MUTED_FG = '#94A3B8'
TEXT_FG = '#F1F5F9'

_HEX_RE = re.compile(r'#[0-9a-fA-F]{6}')
BAR_STYLE_DEFAULTS = dict(
    font_size=9,
    opacity=96,
    bg='#0F172A',
    card_bg='#1E293B',
    item_bg='#263349',
    fg='#F1F5F9',
    muted_fg='#94A3B8',
    accent='#38BDF8',
)
BAR_STYLE_PRESETS = {
    '深海暗夜': dict(bg='#0F172A', card_bg='#1E293B', item_bg='#263349', fg='#F1F5F9', muted_fg='#94A3B8', accent='#38BDF8'),
    '磨砂纯白': dict(bg='#F1F5F9', card_bg='#FFFFFF', item_bg='#E2E8F0', fg='#0F172A', muted_fg='#64748B', accent='#2563EB'),
    '极简炭黑': dict(bg='#111111', card_bg='#1C1C1E', item_bg='#2C2C2E', fg='#F5F5F7', muted_fg='#98989D', accent='#0A84FF'),
}


def sanitize_bar_style(raw):
    style = BAR_STYLE_DEFAULTS.copy()
    if isinstance(raw, dict):
        fs = raw.get('font_size')
        if isinstance(fs, int) and not isinstance(fs, bool):
            style['font_size'] = max(8, min(14, fs))
        op = raw.get('opacity')
        if isinstance(op, int) and not isinstance(op, bool):
            style['opacity'] = max(45, min(100, op))
        for k in ('bg', 'card_bg', 'item_bg', 'fg', 'muted_fg', 'accent'):
            val = raw.get(k)
            if isinstance(val, str) and _HEX_RE.fullmatch(val):
                style[k] = val
    return style

OPEN_DELAY = 0.18          # 鼠标贴右边缘多久后弹出（配合双阈值防回弹，轻靠即出）
CLOSE_DELAY = 0.95         # 鼠标离开多久后收起
RECENT_SCAN_TTL = 2.5      # 最新文件扫描最小间隔（秒）
MAX_RECENT = 8
DEFAULT_GROUPS = ('常用工具', '临时文件')

BAR_SECTIONS = (
    ('quick', '快捷开关'),
    ('countdown', '🍅 番茄钟'),
    ('files', '⚡ 文件速取'),
    ('notes', '📝 随手便签'),
    ('groups', '📁 自定义分组'),
)
BAR_SECTION_KEYS = tuple(k for k, _ in BAR_SECTIONS)


def section_title(key):
    return t(f'bar_sec_{key}')


def _group_display_name(name):
    if name == '常用工具':
        return t('bar_group_tools')
    if name == '临时文件':
        return t('bar_group_temp')
    return name
DEFAULT_BAR_VISIBLE = {k: True for k in BAR_SECTION_KEYS}
DEFAULT_BAR_COLLAPSED = {'quick': False, 'countdown': False, 'files': False, 'notes': False, 'groups': True}


def sanitize_bar_sections(raw):
    """清洗模块显隐配置，异常字段回退默认显示。"""
    res = DEFAULT_BAR_VISIBLE.copy()
    if isinstance(raw, dict):
        for k in BAR_SECTION_KEYS:
            if k in raw and isinstance(raw[k], bool):
                res[k] = raw[k]
    return res


def sanitize_bar_collapsed(raw):
    """清洗各模块折叠状态配置。"""
    res = DEFAULT_BAR_COLLAPSED.copy()
    if isinstance(raw, dict):
        for k in BAR_SECTION_KEYS:
            if k in raw and isinstance(raw[k], bool):
                res[k] = raw[k]
    return res


def _clip(text, limit=22):
    s = str(text or '')
    return s if len(s) <= limit else s[:limit - 1] + '…'


class LauncherBar:
    def __init__(self, widgets, cfg):
        self.widgets = widgets
        self.app = widgets.app
        groups = cfg.get('groups', {})
        if not isinstance(groups, dict):
            groups = {}
        self.groups = {k: [p for p in v if isinstance(p, str)]
                       for k, v in groups.items() if isinstance(k, str) and isinstance(v, list)}
        for name in DEFAULT_GROUPS:
            self.groups.setdefault(name, [])

        recent = cfg.get('recent', [])
        self.recent = [v for v in recent if isinstance(v, str)][:MAX_RECENT] if isinstance(recent, list) else []
        self.notes = sanitize_notes(cfg.get('notes', []))
        self.deskkit_path = str(cfg.get('deskkit_path', '') or '').strip()
        self.style = sanitize_bar_style(cfg.get('bar_style'))
        self.style_dialog = None
        self._style_vars = {}
        self._last_alpha = None

        self.enabled = tk.BooleanVar(value=bool(cfg.get('bar', True)))
        self.expanded = set()
        self.section_visible = sanitize_bar_sections(cfg.get('bar_sections'))
        self.collapsed = sanitize_bar_collapsed(cfg.get('bar_collapsed'))
        self._section_vars = {}
        self.busy = False            # 模态对话框打开期间为 True：不收起、不响应桌面点击
        self._note_focused = False   # 正在便签输入框打字时保持抽屉展开，绝不吞字
        self._note_focus_at = 0.0    # 点击激活便签输入框的时刻（提供前台切换宽限期）
        self._note_last_input = 0.0  # 最近一次在便签输入框敲字或上屏的时刻
        self._note_draft = tk.StringVar(master=widgets.root, value='')
        self._note_draft.trace_add('write', lambda *_: setattr(self, '_note_last_input', time.monotonic()))

        self.awake = KeepAwake()
        self.files_tab = cfg.get('files_tab') if cfg.get('files_tab') in ('fresh', 'recent') else 'fresh'
        self.fresh_files = []
        self.opened_files = []
        self._last_file_scans = {'fresh': 0.0, 'recent': 0.0}
        self._file_scan_done = {'fresh': False, 'recent': False}
        self._file_scan_inflight = set()
        self._file_scan_queue = queue.SimpleQueue()
        self._file_poll_job = None
        self._closed = False
        self._file_tab_btns = {}

        self.last_inside = time.monotonic()
        self.edge_since = None
        self.edge_y = 0
        self.edge_monitor = None
        self.theme_item = None
        self.awake_btn = None
        self.monitor_pin_btn = None
        self.countdown_label = None
        self.countdown_fold_btn = None
        self.files_box = None
        self.note_input = None
        self._tip_win = None
        self._tip_job = None
        self.scroll_canvas = None
        self.scrollbar = None
        self.body = None
        self._sleep_timer = None
        self.foot = None
        self._body_win_id = None
        self._scrollable = False

        self.win = tk.Toplevel(widgets.root)
        self.win.withdraw()
        self.win.overrideredirect(True)
        self.win.configure(bg=BAR_BG, highlightbackground='#334155', highlightthickness=1)
        self.win.attributes('-topmost', True)
        self.win.bind('<Escape>', lambda _e: self._dismiss())
        self.hwnd = toplevel_hwnd(self.win)
        # 默认不抢前台窗口焦点（点开关不打断游戏/软件）；点击便签输入框时才临时激活输入焦点
        add_exstyle(self.hwnd, WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
        self.render()

    @property
    def groups_section_open(self):
        return not self.collapsed.get('groups', True)

    @groups_section_open.setter
    def groups_section_open(self, value):
        self.collapsed['groups'] = not bool(value)

    def _set_noactivate(self, noactivate):
        if not self.hwnd:
            return
        cur = GetWindowLongPtr(self.hwnd, GWL_EXSTYLE)
        target = (cur | WS_EX_NOACTIVATE) if noactivate else (cur & ~WS_EX_NOACTIVATE)
        if target != cur:
            SetWindowLongPtr(self.hwnd, GWL_EXSTYLE, target)

    def close(self):
        """程序退出时释放屏幕常亮状态并停止文件后台回调。"""
        self._closed = True
        self._hide_tip()
        if self._file_poll_job is not None:
            try:
                self.win.after_cancel(self._file_poll_job)
            except tk.TclError:
                pass
            self._file_poll_job = None
        self.awake.release()

    def _dismiss(self):
        self._note_focused = False
        self._hide_tip()
        self._set_noactivate(True)
        self.win.withdraw()

    def _hide_tip(self):
        if self._tip_job is not None:
            try:
                self.win.after_cancel(self._tip_job)
            except tk.TclError:
                pass
            self._tip_job = None
        if self._tip_win is not None:
            try:
                if self._tip_win.winfo_exists():
                    self._tip_win.destroy()
            except tk.TclError:
                pass
            self._tip_win = None

    def _show_tip(self, widget, text):
        self._hide_tip()
        if self._closed or not text or not widget.winfo_exists() or not self.win.winfo_viewable():
            return
        tip = self._tip_win = tk.Toplevel(self.win)
        tip.withdraw()
        tip.overrideredirect(True)
        tip.attributes('-topmost', True)
        tip.configure(bg=self._c('item_bg'), highlightbackground=self._c('accent'), highlightthickness=1)
        tk.Label(
            tip, text=text, bg=self._c('item_bg'), fg=self._c('fg'),
            font=self._f(-1), padx=8, pady=3,
        ).pack()
        tip.update_idletasks()
        wx = widget.winfo_rootx()
        wy = widget.winfo_rooty() + widget.winfo_height() + 4
        wl, wt, wr, wb = bounds(wx, wy, work=True)
        tw, th = tip.winfo_reqwidth(), tip.winfo_reqheight()
        tx = max(wl + 4, min(wx, wr - tw - 4))
        ty = wy if wy + th <= wb - 4 else max(wt + 4, widget.winfo_rooty() - th - 4)
        tip.geometry(f'+{tx}+{ty}')
        hwnd = toplevel_hwnd(tip)
        add_exstyle(hwnd, WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
        tip.deiconify()

    def _bind_tip(self, widget, text):
        def on_enter(_e):
            self._hide_tip()
            if not self._closed:
                self._tip_job = self.win.after(420, lambda: self._show_tip(widget, text))
        widget.bind('<Enter>', on_enter, add='+')
        widget.bind('<Leave>', lambda _e: self._hide_tip(), add='+')
        widget.bind('<ButtonPress>', lambda _e: self._hide_tip(), add='+')

    # ------------------------------------------------------------ 视觉小组件构建
    def _c(self, key):
        return self.style[key]

    def _f(self, delta=0, bold=False, overstrike=False):
        sz = max(7, self.style['font_size'] + delta)
        parts = ['Microsoft YaHei UI', sz]
        styles = []
        if bold:
            styles.append('bold')
        if overstrike:
            styles.append('overstrike')
        if styles:
            parts.append(' '.join(styles))
        return tuple(parts)

    def _card(self, title=None, action_text=None, action_cmd=None):
        cbg = self._c('card_bg')
        parent = self.body if self.body is not None else self.win
        frame = tk.Frame(parent, bg=cbg, padx=9, pady=6)
        frame.pack(fill='x', padx=8, pady=(5, 0))
        if title:
            hdr = tk.Frame(frame, bg=cbg)
            hdr.pack(fill='x', pady=(0, 4))
            tk.Label(hdr, text=title, bg=cbg, fg=self._c('muted_fg'),
                     font=self._f(-1, bold=True), anchor='w').pack(side='left', fill='x', expand=True)
            if action_text and action_cmd:
                tk.Button(
                    hdr, text=action_text, command=action_cmd,
                    bg=cbg, fg=self._c('accent'), activebackground=self._c('item_bg'),
                    activeforeground=self._c('fg'), font=self._f(-1), relief='flat',
                    borderwidth=0, padx=4, pady=0, cursor='hand2',
                ).pack(side='right')
        return frame

    def toggle_section(self, key):
        """折叠或展开指定功能模块，并持久化记忆状态。"""
        if key not in BAR_SECTION_KEYS:
            return
        self.collapsed[key] = not self.collapsed.get(key, False)
        self.widgets.queue_save()
        self.render()
        self._refresh_if_visible()

    def _section_card(self, key, title, action_text=None, action_cmd=None, hint_text=None):
        """构建带折叠开关（▾/▸）的极简卡片；若已折叠仅展示单行标题并返回 (frame, None, fold_btn)。"""
        cbg = self._c('card_bg')
        ibg = self._c('item_bg')
        fg = self._c('fg')
        mfg = self._c('muted_fg')
        acc = self._c('accent')
        collapsed = bool(self.collapsed.get(key, False))
        parent = self.body if self.body is not None else self.win
        frame = tk.Frame(parent, bg=cbg, padx=9, pady=5 if collapsed else 6)
        frame.pack(fill='x', padx=8, pady=(5, 0))

        hdr = tk.Frame(frame, bg=cbg)
        hdr.pack(fill='x', pady=(0, 0 if collapsed else 4))
        fold_btn = tk.Button(
            hdr, text=('▸ ' if collapsed else '▾ ') + title,
            command=lambda k=key: self.toggle_section(k),
            bg=cbg, fg=acc if not collapsed else mfg,
            activebackground=ibg, activeforeground=fg,
            font=self._f(-1, bold=True), relief='flat', borderwidth=0,
            anchor='w', padx=0, pady=0, cursor='hand2',
        )
        fold_btn.pack(side='left', fill='x', expand=True)
        if action_text and action_cmd:
            tk.Button(
                hdr, text=action_text, command=action_cmd,
                bg=cbg, fg=acc, activebackground=ibg, activeforeground=fg,
                font=self._f(-1), relief='flat', borderwidth=0, padx=4, pady=0, cursor='hand2',
            ).pack(side='right')
        elif hint_text and not collapsed:
            tk.Label(
                hdr, text=hint_text, bg=cbg, fg=mfg,
                font=self._f(-2), anchor='e',
            ).pack(side='right')
        if collapsed:
            return frame, None, fold_btn
        body = tk.Frame(frame, bg=cbg)
        body.pack(fill='x')
        return frame, body, fold_btn

    def _on_mousewheel(self, event):
        if self._scrollable and self.scroll_canvas is not None and event.delta:
            self.scroll_canvas.yview_scroll(-1 if event.delta > 0 else 1, 'units')
            return 'break'

    def _bind_scroll_tree(self, widget):
        try:
            widget.bind('<MouseWheel>', self._on_mousewheel, add='+')
            for child in widget.winfo_children():
                self._bind_scroll_tree(child)
        except tk.TclError:
            pass

    def _pill_btn(self, parent, text, command, bg=None, fg=None, pady=4, padx=5):
        bg = self._c('item_bg') if bg is None else bg
        fg = self._c('fg') if fg is None else fg
        return tk.Button(
            parent, text=text, command=command, bg=bg, fg=fg,
            activebackground=self._c('accent'), activeforeground='white',
            font=self._f(0), relief='flat', borderwidth=0,
            cursor='hand2', pady=pady, padx=padx,
        )

    def render(self):
        bg = self._c('bg')
        cbg = self._c('card_bg')
        ibg = self._c('item_bg')
        fg = self._c('fg')
        mfg = self._c('muted_fg')
        acc = self._c('accent')

        self.win.configure(bg=bg, highlightbackground=ibg)
        alpha = self.style['opacity'] / 100.0
        if alpha != self._last_alpha:
            self._last_alpha = alpha
            self.win.attributes('-alpha', alpha)

        for child in self.win.winfo_children():
            child.destroy()

        # 底部紧凑控制入口固定吸底，保证字号调大或便签较多时永远不会被挤出窗口外
        foot = self.foot = tk.Frame(self.win, bg=bg, padx=8, pady=8)
        foot.pack(side='bottom', fill='x')
        foot.columnconfigure((0, 1, 2), weight=1, uniform='fbtn')
        self._pill_btn(foot, t('bar_foot_main'), self.app.open_settings).grid(row=0, column=0, sticky='ew', padx=(0, 2))
        self._pill_btn(foot, t('bar_foot_widgets'), self.widgets.settings).grid(row=0, column=1, sticky='ew', padx=2)
        self._pill_btn(foot, t('bar_foot_style'), self.open_style_settings).grid(row=0, column=2, sticky='ew', padx=(2, 0))

        # 中部自适应滚动区（未超高时不显示滚动条，超高时支持滚轮与窄滚动条浏览）
        scroll_wrap = tk.Frame(self.win, bg=bg)
        scroll_wrap.pack(side='top', fill='both', expand=True)
        self.scrollbar = tk.Scrollbar(
            scroll_wrap, orient='vertical', width=8,
            bg=ibg, troughcolor=bg, activebackground=acc, highlightthickness=0, bd=0,
        )
        self.scroll_canvas = tk.Canvas(
            scroll_wrap, bg=bg, highlightthickness=0, bd=0,
            yscrollcommand=self.scrollbar.set, yscrollincrement=24,
        )
        self.scrollbar.configure(command=self.scroll_canvas.yview)
        self.scroll_canvas.pack(side='left', fill='both', expand=True)
        self.body = tk.Frame(self.scroll_canvas, bg=bg)
        self._body_win_id = self.scroll_canvas.create_window((0, 0), window=self.body, anchor='nw')

        self.awake_btn = None
        self.theme_item = None
        self.monitor_pin_btn = None
        self.countdown_label = None
        self.countdown_fold_btn = None
        self.files_box = None
        self.note_input = None
        self._file_tab_btns = {}

        # 1. 极简快捷开关（2 行紧凑布局，支持折叠与隐藏）
        if self.section_visible.get('quick', True):
            _qc, q_body, _qb = self._section_card('quick', section_title('quick'))
            if q_body is not None:
                grid = tk.Frame(q_body, bg=cbg)
                grid.pack(fill='x')
                grid.columnconfigure((0, 1, 2, 3), weight=1, uniform='qbtn')

                awake_on = self.awake.active
                self.awake_btn = self._pill_btn(
                    grid,
                    t('bar_awake_on') if awake_on else t('bar_awake_off'),
                    self._toggle_awake,
                    bg=GREEN_ACTIVE if awake_on else ibg,
                    fg='white' if awake_on else fg,
                    pady=4, padx=2,
                )
                self.awake_btn.grid(row=0, column=0, sticky='ew', padx=(0, 2), pady=(0, 4))
                self._bind_tip(self.awake_btn, t('bar_awake_tip'))

                off_btn = self._pill_btn(grid, t('bar_off'), self._sleep_screen, pady=4, padx=2)
                off_btn.grid(row=0, column=1, sticky='ew', padx=2, pady=(0, 4))
                self._bind_tip(off_btn, t('bar_off_tip'))

                self.theme_item = self._pill_btn(grid, '', self.app.toggle_theme, pady=4, padx=2)
                self.theme_item.grid(row=0, column=2, sticky='ew', padx=2, pady=(0, 4))
                self.set_theme_label(self.widgets.theme_button.dark)
                self._bind_tip(self.theme_item, t('bar_theme_tip'))

                dk_btn = self._pill_btn(grid, t('bar_tools'), self._open_deskkit, fg=acc, pady=4, padx=2)
                dk_btn.grid(row=0, column=3, sticky='ew', padx=(2, 0), pady=(0, 4))
                dk_btn.bind('<Button-3>', lambda _e: self._pick_deskkit_path())
                self._bind_tip(dk_btn, t('bar_tools_tip'))

                mon_pinned = self._is_monitor_pinned()
                self.monitor_pin_btn = self._pill_btn(
                    grid,
                    t('bar_mon_pinned') if mon_pinned else t('bar_mon_unpinned'),
                    self._toggle_monitor_pin,
                    bg=GREEN_ACTIVE if mon_pinned else ibg,
                    fg='white' if mon_pinned else fg,
                    pady=3, padx=4,
                )
                self.monitor_pin_btn.grid(row=1, column=0, columnspan=4, sticky='ew')
                self.monitor_pin_btn.bind('<Button-3>', lambda _e: self._open_monitor_settings())
                self._bind_tip(self.monitor_pin_btn, t('bar_mon_tip'))

        # 2. 独立可拖动番茄钟 / 倒计时（折叠时标题栏仍实时同步倒计时）
        cd_widget = getattr(self.widgets, 'countdown', None)
        if self.section_visible.get('countdown', True):
            cd_active = bool(cd_widget is not None and cd_widget.active)
            cd_txt = (self.widgets.current_countdown_text() or t('bar_cd_running')) if cd_active else ''
            cd_sec_title = section_title('countdown')
            cd_title = f'{cd_sec_title} · {cd_txt}' if (cd_active and self.collapsed.get('countdown', False)) else cd_sec_title
            _cc, cd_body, self.countdown_fold_btn = self._section_card(
                'countdown', cd_title,
                action_text=t('bar_cd_settings') if cd_widget is not None else None,
                action_cmd=(cd_widget.open_settings if cd_widget is not None else None),
            )
            if cd_body is not None:
                if cd_active:
                    row = tk.Frame(cd_body, bg=cbg)
                    row.pack(fill='x')
                    self.countdown_label = tk.Label(
                        row, text=cd_txt, bg=cbg, fg=acc,
                        font=self._f(0, bold=True), anchor='w',
                    )
                    self.countdown_label.pack(side='left', fill='x', expand=True)
                    self._pill_btn(row, t('bar_cd_cancel'), self._cancel_timer, bg='#7F1D1D', fg='white', pady=3).pack(side='right')
                else:
                    t_row = tk.Frame(cd_body, bg=cbg)
                    t_row.pack(fill='x')
                    t_row.columnconfigure((0, 1, 2, 3), weight=1, uniform='tbtn')
                    for idx, (lbl_key, mins, tag_key) in enumerate([
                        ('bar_cd_15', 15, 'cd_default_label'),
                        ('bar_cd_25', 25, 'cd_focus_label'),
                        ('bar_cd_45', 45, 'cd_focus_label'),
                        ('bar_cd_custom', 0, 'cd_default_label'),
                    ]):
                        cmd = self._custom_timer if mins == 0 else (lambda m=mins, tg=t(tag_key): self._start_timer(m, tg))
                        b = self._pill_btn(t_row, t(lbl_key), cmd, pady=3, padx=2)
                        b.grid(row=0, column=idx, sticky='ew', padx=2)

        # 3. 文件速取双标签（下载/桌面最新 5 个文件 ↔ Windows 全局最近打开 5 个文件）
        if self.section_visible.get('files', True):
            tab_name = t('bar_files_tab_recent_short') if self.files_tab == 'recent' else t('bar_files_tab_fresh_short')
            f_sec_title = section_title('files')
            f_title = f'{f_sec_title} · {tab_name}' if self.collapsed.get('files', False) else f_sec_title
            _fc, f_body, _fb = self._section_card('files', f_title, hint_text=t('bar_files_hint'))
            if f_body is not None:
                tab_row = tk.Frame(f_body, bg=cbg)
                tab_row.pack(fill='x', pady=(0, 3))
                tab_row.columnconfigure((0, 1), weight=1, uniform='ftab')
                for col_idx, (tab_key, tab_text) in enumerate((
                    ('fresh', t('bar_files_tab_fresh')),
                    ('recent', t('bar_files_tab_recent')),
                )):
                    tb = tk.Button(
                        tab_row, text=tab_text, command=lambda k=tab_key: self.switch_files_tab(k),
                        relief='flat', borderwidth=0, padx=6, pady=3, cursor='hand2',
                        activebackground=ibg, activeforeground=fg,
                    )
                    tb.grid(row=0, column=col_idx, sticky='nsew', padx=(0, 2) if col_idx == 0 else (2, 0))
                    self._file_tab_btns[tab_key] = tb
                self._update_file_tab_styles()
                self.files_box = tk.Frame(f_body, bg=cbg)
                self.files_box.pack(fill='x')
                self._populate_files_box()

        # 4. 随手便签 / 待办（支持折叠、1 行极简自适应输入框、自动换行完整显示长内容）
        if self.section_visible.get('notes', True):
            n_cnt = len(self.notes)
            n_sec_title = section_title('notes')
            n_title = f'{n_sec_title} ({n_cnt})' if (self.collapsed.get('notes', False) and n_cnt) else n_sec_title
            _nc, note_body, _nb = self._section_card('notes', n_title, hint_text=t('bar_notes_hint'))
            if note_body is not None:
                note_wrap = max(210, round(240 * max(1.0, getattr(self.widgets, 'ui_scale', 1.0))))
                for idx, note in enumerate(self.notes):
                    done = note.get('done', False)
                    prefix = '☑ ' if done else '☐ '
                    fg_col = mfg if done else fg
                    nb = tk.Button(
                        note_body, text=prefix + note['text'],
                        command=lambda i=idx: self._toggle_note(i),
                        bg=cbg, fg=fg_col, activebackground=ibg, activeforeground=fg,
                        font=self._f(0, overstrike=done), relief='flat', borderwidth=0,
                        anchor='w', justify='left', wraplength=note_wrap, padx=4, pady=2, cursor='hand2',
                    )
                    nb.pack(fill='x')
                    nb.bind('<Button-3>', lambda _e, i=idx: self._delete_note(i))

                if len(self.notes) < MAX_NOTES:
                    in_row = tk.Frame(note_body, bg=cbg)
                    in_row.pack(fill='x', pady=(4, 0))
                    entry = tk.Text(
                        in_row, height=1, width=18, wrap='char', undo=False, maxundo=0,
                        bg=bg, fg=fg, insertbackground=fg, relief='flat', borderwidth=0,
                        highlightthickness=0, padx=6, pady=4, font=self._f(0),
                    )
                    self.note_input = entry
                    draft = self._note_draft.get()
                    if draft:
                        entry.insert('1.0', clean_note_text(draft))
                        self._adjust_note_input_height(entry)
                    entry.pack(side='left', fill='x', expand=True, padx=(0, 4))
                    entry.bind('<Button-1>', lambda _e, w=entry: self._focus_note_entry(w))
                    entry.bind('<Key>', lambda _e: setattr(self, '_note_last_input', time.monotonic()))
                    entry.bind('<KeyRelease>', lambda _e, w=entry: self._sync_note_input(w))
                    entry.bind('<<Paste>>', lambda _e, w=entry: self._on_note_paste(w))
                    entry.bind('<Control-a>', lambda _e, w=entry: self._select_all_note(w))
                    entry.bind('<Control-A>', lambda _e, w=entry: self._select_all_note(w))
                    entry.bind('<FocusIn>', lambda _e: self._on_note_focus_in())
                    entry.bind('<FocusOut>', lambda _e: setattr(self, '_note_focused', False))
                    entry.bind('<Return>', lambda _e: self._on_note_return())
                    self._pill_btn(in_row, t('bar_btn_add_note'), self._add_note, bg='#2563EB', fg='white', pady=3).pack(side='right', anchor='s')

        # 5. 可折叠的自定义分组（默认折叠仅占 1 行）
        if self.section_visible.get('groups', True):
            _gc, grp_body, _gb = self._section_card('groups', t('bar_groups_hdr'))
            if grp_body is not None:
                for name, paths in self.groups.items():
                    hdr = tk.Button(
                        grp_body, text=('  ▾ ' if name in self.expanded else '  ▸ ') + _group_display_name(name),
                        command=lambda n=name: self.fold(n),
                        bg=cbg, fg=fg, activebackground=ibg, activeforeground=fg,
                        font=self._f(0), relief='flat', anchor='w', pady=2, cursor='hand2',
                    )
                    hdr.pack(fill='x')
                    if name not in DEFAULT_GROUPS:
                        hdr.bind('<Button-3>', lambda _e, n=name: self.delete_group(n))
                    if name in self.expanded:
                        for path in paths:
                            icon = '📁 ' if os.path.isdir(path) else '📄 '
                            label_txt = Path(path).name if os.path.isdir(path) else Path(path).stem
                            b = tk.Button(
                                grp_body, text='    ' + icon + _clip(label_txt, 18),
                                command=lambda p=path: self.open(p),
                                bg=ibg, fg=fg, activebackground=acc, activeforeground='white',
                                font=self._f(-1), relief='flat', anchor='w', padx=8, pady=3, cursor='hand2',
                            )
                            b.pack(fill='x', pady=1)
                            b.bind('<Button-3>', lambda _e, n=name, p=path: self.remove(n, p))
                        act_r = tk.Frame(grp_body, bg=cbg)
                        act_r.pack(fill='x', pady=2)
                        self._pill_btn(act_r, t('bar_btn_add_file'), lambda n=name: self.add(n, False), pady=3).pack(side='left', expand=True, fill='x', padx=(0, 2))
                        self._pill_btn(act_r, t('bar_btn_add_folder'), lambda n=name: self.add(n, True), pady=3).pack(side='left', expand=True, fill='x', padx=(2, 0))
                self._pill_btn(grp_body, t('bar_btn_new_group'), self.create_group, pady=3).pack(fill='x', pady=(4, 0))

        if not any(self.section_visible.get(k, True) for k in BAR_SECTION_KEYS):
            empty_card = self._card()
            tk.Label(
                empty_card, text=t('bar_all_hidden'),
                bg=cbg, fg=mfg, font=self._f(-1), anchor='w',
                wraplength=round(265 * max(1.0, getattr(self.widgets, 'ui_scale', 1.0))),
                justify='left',
            ).pack(fill='x', pady=2)

        self._bind_scroll_tree(self.scroll_canvas)
        self._bind_scroll_tree(self.foot)
        self.win.update_idletasks()

    def open_style_settings(self):
        """打开右侧快捷中枢专属外观、颜色与模块显示设置窗口（实时预览生效）。"""
        if self.style_dialog and self.style_dialog.winfo_exists():
            self.style_dialog.lift()
            return
        w = self.style_dialog = tk.Toplevel(self.widgets.root)
        w.title(t('bar_style_title'))
        ui = max(1.0, getattr(self.widgets, 'ui_scale', 1.0))
        en = (get_lang() == 'en')
        w.geometry(f'{round((480 if en else 430) * ui)}x{round(465 * ui)}')
        w.minsize(430 if en else 380, 410)

        pane = ttk.Frame(w, padding=14)
        pane.pack(fill='both', expand=True)
        ttk.Label(pane, text=t('bar_style_hdr'),
                  font=('Microsoft YaHei UI', 11, 'bold')).pack(anchor='w', pady=(0, 8))

        vars_ = self._style_vars = {}
        sec_vars = self._section_vars = {}

        def apply(*_args):
            self.style['font_size'] = int(vars_['font_size'].get())
            self.style['opacity'] = int(vars_['opacity'].get())
            self.style = sanitize_bar_style(self.style)
            for sk, sv in sec_vars.items():
                self.section_visible[sk] = bool(sv.get())
            self.render()
            self._refresh_if_visible()
            self.widgets.queue_save()

        lbl_w = 13 if en else 10

        def row(lbl):
            f = ttk.Frame(pane)
            f.pack(fill='x', pady=4)
            ttk.Label(f, text=lbl, width=lbl_w).pack(side='left')
            return f

        for k, lbl_key, lo, hi in (('font_size', 'cd_size', 8, 14), ('opacity', 'cd_opacity', 45, 100)):
            v = vars_[k] = tk.IntVar(value=self.style[k])
            tk.Scale(row(t(lbl_key)), from_=lo, to=hi, orient='horizontal', variable=v,
                     command=apply, showvalue=True).pack(side='left', fill='x', expand=True)

        sec_box = ttk.LabelFrame(pane, text=t('bar_style_sections'), padding=(8, 6))
        sec_box.pack(fill='x', pady=(6, 4))
        for idx, (skey, _slabel) in enumerate(BAR_SECTIONS):
            sv = sec_vars[skey] = tk.BooleanVar(value=self.section_visible.get(skey, True))
            ttk.Checkbutton(sec_box, text=section_title(skey), variable=sv, command=apply).grid(
                row=idx // 3, column=idx % 3, sticky='w', padx=(0, 10), pady=2,
            )

        def apply_preset(name):
            self.style.update(BAR_STYLE_PRESETS[name])
            apply()

        p_row = row(t('bar_style_presets'))
        preset_keys = {
            '深海暗夜': 'bar_preset_dark',
            '磨砂纯白': 'bar_preset_light',
            '极简炭黑': 'bar_preset_carbon',
        }
        for pname in BAR_STYLE_PRESETS:
            ttk.Button(p_row, text=t(preset_keys.get(pname, pname)),
                       command=lambda n=pname: apply_preset(n)).pack(side='left', padx=2)

        def pick_col(key, title):
            col = colorchooser.askcolor(self.style[key], parent=w, title=title)[1]
            if col:
                self.style[key] = col
                apply()

        c1 = row(t('bar_style_bgs'))
        ttk.Button(c1, text=t('bar_style_bg'), command=lambda: pick_col('bg', t('bar_pick_bg'))).pack(side='left', padx=2)
        ttk.Button(c1, text=t('bar_style_card'), command=lambda: pick_col('card_bg', t('bar_pick_card'))).pack(side='left', padx=2)
        ttk.Button(c1, text=t('bar_style_item'), command=lambda: pick_col('item_bg', t('bar_pick_item'))).pack(side='left', padx=2)

        c2 = row(t('bar_style_fgs'))
        ttk.Button(c2, text=t('bar_style_fg'), command=lambda: pick_col('fg', t('bar_pick_fg'))).pack(side='left', padx=2)
        ttk.Button(c2, text=t('bar_style_muted'), command=lambda: pick_col('muted_fg', t('bar_pick_muted'))).pack(side='left', padx=2)
        ttk.Button(c2, text=t('bar_style_accent'), command=lambda: pick_col('accent', t('bar_pick_accent'))).pack(side='left', padx=2)

        def reset_default():
            self.style = BAR_STYLE_DEFAULTS.copy()
            vars_['font_size'].set(self.style['font_size'])
            vars_['opacity'].set(self.style['opacity'])
            for sk, sv in sec_vars.items():
                sv.set(True)
                self.section_visible[sk] = True
            apply()

        btns = ttk.Frame(pane)
        btns.pack(fill='x', pady=(12, 0))
        ttk.Button(btns, text=t('btn_reset_default'), command=reset_default).pack(side='left')
        ttk.Button(btns, text=t('btn_done'), command=w.destroy).pack(side='right')

    # ------------------------------------------------------------ 快捷开关与倒计时动作
    def set_awake(self, enable=None):
        """切换或指定屏幕常亮状态，并刷新快捷抽屉按钮显示。"""
        if enable is None:
            self.awake.toggle()
        else:
            self.awake.set_enabled(bool(enable))
        self.render()
        self._refresh_if_visible()
        return self.awake.active

    def _toggle_awake(self):
        self.set_awake(None)

    def _is_monitor_pinned(self):
        mon = getattr(self.widgets, 'monitor', None)
        if mon is not None and hasattr(mon, 'is_pinned'):
            return bool(mon.is_pinned())
        saved = self.widgets.cfg.get('monitor', {}) if isinstance(getattr(self.widgets, 'cfg', None), dict) else {}
        return bool(saved.get('pinned', False)) if isinstance(saved, dict) else False

    def _toggle_monitor_pin(self):
        mon = getattr(self.widgets, 'monitor', None)
        if mon is not None and hasattr(mon, 'toggle_pin'):
            mon.toggle_pin()
        else:
            self.refresh_monitor_pin_ui()

    def _open_monitor_settings(self):
        mon = getattr(self.widgets, 'monitor', None)
        if mon is not None and hasattr(mon, 'settings'):
            self._dismiss()
            mon.settings()

    def refresh_monitor_pin_ui(self):
        """同步快捷开关面板中的「监控置顶」按钮文字与高亮状态。"""
        btn = self.monitor_pin_btn
        if btn is not None and btn.winfo_exists():
            pinned = self._is_monitor_pinned()
            btn.configure(
                text=t('bar_mon_pinned') if pinned else t('bar_mon_unpinned'),
                bg=GREEN_ACTIVE if pinned else self._c('item_bg'),
                fg='white' if pinned else self._c('fg'),
            )

    def _sleep_screen(self):
        self.win.withdraw()
        if hasattr(self.app, 'screen_off'):
            self.app.screen_off(delay_ms=150)
            return
        if self._sleep_timer is not None:
            try:
                self.widgets.root.after_cancel(self._sleep_timer)
            except tk.TclError:
                pass
            self._sleep_timer = None
        hwnd = getattr(getattr(self.app, 'tray', None), 'hwnd', None)
        self._sleep_timer = self.widgets.root.after(350, lambda: self._fire_sleep_screen(hwnd))

    def _fire_sleep_screen(self, hwnd):
        self._sleep_timer = None
        turn_off_monitors(hwnd)

    def _open_deskkit(self):
        ok, resolved = launch_deskkit(self.deskkit_path, APP_DIR)
        if ok:
            if resolved and resolved != self.deskkit_path:
                self.deskkit_path = resolved
                self.widgets.save()
            self.win.withdraw()
            return
        self._pick_deskkit_path(launch_after=True)

    def _pick_deskkit_path(self, launch_after=False):
        self.busy = True
        try:
            chosen = filedialog.askopenfilename(
                parent=self.win,
                title=t('bar_dk_title'),
                filetypes=[(t('bar_dk_filter'), 'DeskKit.exe DeskKit.cmd launch.pyw *.exe *.cmd'), (t('bar_all_files'), '*.*')],
            )
            if chosen:
                self.deskkit_path = chosen
                self.widgets.save()
                if launch_after:
                    launch_deskkit(self.deskkit_path, APP_DIR)
                    self.win.withdraw()
        finally:
            self.app.discard_mouse()
            self.busy = False
            self.last_inside = time.monotonic()

    def _start_timer(self, minutes, label='专注'):
        self.widgets.start_countdown(minutes, label)
        # 启动番茄钟后立即自动收起侧边栏，避免挡视线
        self._dismiss()

    def _cancel_timer(self):
        self.widgets.cancel_countdown()

    def _custom_timer(self):
        self.busy = True
        started = False
        try:
            mins = simpledialog.askinteger(
                t('bar_cd_custom_title'), t('bar_cd_custom_prompt'),
                parent=self.win, initialvalue=20, minvalue=1, maxvalue=360,
            )
            if mins:
                self.widgets.start_countdown(mins, t('cd_default_label'))
                started = True
        finally:
            self.app.discard_mouse()
            self.busy = False
            self.last_inside = time.monotonic()
        if started:
            self._dismiss()

    def refresh_countdown_ui(self, text=None):
        """同步侧边栏倒计时标签、折叠摘要或切换按钮态。"""
        cd_widget = getattr(self.widgets, 'countdown', None)
        active = bool(cd_widget and cd_widget.active)
        if active:
            cur_txt = text or self.widgets.current_countdown_text() or t('bar_cd_running')
            if self.collapsed.get('countdown', False):
                if self.countdown_fold_btn is not None and self.countdown_fold_btn.winfo_exists():
                    self.countdown_fold_btn.configure(text=f"▸ {section_title('countdown')} · {cur_txt}")
                return
            if self.countdown_label is not None and self.countdown_label.winfo_exists():
                self.countdown_label.configure(text=cur_txt)
                return
        fold_has_time = bool(
            self.countdown_fold_btn is not None
            and self.countdown_fold_btn.winfo_exists()
            and ' · ' in str(self.countdown_fold_btn.cget('text'))
        )
        if (not active and (self.countdown_label is not None or fold_has_time)) or (
            active and self.countdown_label is None
        ):
            self.render()
            self._refresh_if_visible()

    # ------------------------------------------------------------ 便签动作
    def _on_note_focus_in(self):
        now = time.monotonic()
        self._note_focused = True
        self._note_focus_at = now
        self._note_last_input = now

    def _focus_note_entry(self, entry_widget):
        now = time.monotonic()
        self._note_focused = True
        self._note_focus_at = now
        self._note_last_input = now
        self.last_inside = now
        self._set_noactivate(False)
        if self.hwnd:
            user32.SetForegroundWindow(self.hwnd)
        try:
            entry_widget.focus_force()
        except tk.TclError:
            pass

    def _adjust_note_input_height(self, text_widget):
        if text_widget is None or not text_widget.winfo_exists():
            return
        content = text_widget.get('1.0', 'end-1c')
        # 平时保持 1 行极简高度，字数增多后在 1~4 行之间平滑自适应
        est_lines = max(1, min(4, 1 + max(0, len(content) - 1) // 14))
        if int(text_widget.cget('height')) != est_lines:
            text_widget.configure(height=est_lines)
            self._refresh_if_visible()

    def _sync_note_input(self, text_widget):
        self._note_last_input = time.monotonic()
        if text_widget is None or not text_widget.winfo_exists():
            return
        raw = text_widget.get('1.0', 'end-1c')
        if len(raw) > MAX_NOTE_LEN or any(ord(c) < 32 for c in raw):
            cleaned = clean_note_text(raw)
            text_widget.delete('1.0', 'end')
            if cleaned:
                text_widget.insert('1.0', cleaned)
            raw = cleaned
        self._note_draft.set(raw)
        self._adjust_note_input_height(text_widget)

    def _on_note_paste(self, text_widget):
        """拦截 Ctrl+V 粘贴：先清洗并限制字数上限再写入控件，彻底杜绝超长文本导致 Tk 卡死。"""
        self._note_last_input = time.monotonic()
        try:
            clip = self.win.clipboard_get()
        except tk.TclError:
            return 'break'
        pasted = clean_note_text(clip)
        if not pasted or text_widget is None or not text_widget.winfo_exists():
            return 'break'
        try:
            if text_widget.tag_ranges('sel'):
                text_widget.delete('sel.first', 'sel.last')
        except tk.TclError:
            pass
        cur_len = len(text_widget.get('1.0', 'end-1c'))
        remain = MAX_NOTE_LEN - cur_len
        if remain > 0:
            text_widget.insert('insert', pasted[:remain])
        self._sync_note_input(text_widget)
        return 'break'

    def _select_all_note(self, text_widget):
        if text_widget is not None and text_widget.winfo_exists():
            text_widget.tag_add('sel', '1.0', 'end-1c')
        return 'break'

    def _on_note_return(self):
        self._add_note()
        return 'break'

    def _add_note(self):
        if self.note_input is not None and self.note_input.winfo_exists():
            raw = self.note_input.get('1.0', 'end-1c')
        else:
            raw = self._note_draft.get()
        txt = clean_note_text(raw)
        if not txt or len(self.notes) >= MAX_NOTES:
            return
        self.notes.append({'text': txt, 'done': False})
        self._note_draft.set('')
        self._note_focused = False
        self.widgets.save()
        self.render()
        self._refresh_if_visible()

    def _toggle_note(self, idx):
        if 0 <= idx < len(self.notes):
            self.notes[idx]['done'] = not self.notes[idx].get('done', False)
            self.widgets.save()
            self.render()
            self._refresh_if_visible()

    def _delete_note(self, idx):
        if 0 <= idx < len(self.notes):
            self.notes.pop(idx)
            self.widgets.save()
            self.render()
            self._refresh_if_visible()

    # ------------------------------------------------------------ 文件与分组操作
    def _copy_file_item(self, path_str, btn_widget):
        if not copy_file_to_clipboard(path_str, self.hwnd):
            if not os.path.exists(path_str):
                self._show_error(t('bar_err_copy_missing', path=path_str))
                self._refresh_recent_files(force=True)
            else:
                self._show_error(t('bar_err_clip_busy'))
            return
        if btn_widget and btn_widget.winfo_exists():
            btn_widget.configure(text=t('bar_btn_copied'), bg=GREEN_ACTIVE, fg='white')
            self.win.after(1200, lambda: (
                btn_widget.configure(text=t('bar_btn_copy'), bg=self._c('item_bg'), fg=self._c('fg'))
                if btn_widget.winfo_exists() else None
            ))

    def _copy_path_item(self, path_str, btn_widget):
        if not copy_path_to_clipboard(path_str, self.hwnd):
            if not os.path.exists(path_str):
                self._show_error(t('bar_err_copy_path_missing', path=path_str))
                self._refresh_recent_files(force=True)
            else:
                self._show_error(t('bar_err_clip_busy'))
            return
        if btn_widget and btn_widget.winfo_exists():
            btn_widget.configure(text=t('bar_btn_copied_path'), bg=GREEN_ACTIVE, fg='white')
            self.win.after(1200, lambda: (
                btn_widget.configure(text=t('bar_btn_copy'), bg=self._c('item_bg'), fg=self._c('fg'))
                if btn_widget.winfo_exists() else None
            ))

    def _update_file_tab_styles(self):
        cbg = self._c('card_bg')
        ibg = self._c('item_bg')
        mfg = self._c('muted_fg')
        acc = self._c('accent')
        for key, btn in self._file_tab_btns.items():
            if btn is None or not btn.winfo_exists():
                continue
            active = (key == self.files_tab)
            btn.configure(
                bg=ibg if active else cbg,
                fg=acc if active else mfg,
                font=self._f(-1, bold=active),
            )

    def switch_files_tab(self, tab):
        """在「最新下载/桌面」与「Windows 最近打开」双标签之间切换。"""
        if tab not in ('fresh', 'recent'):
            return
        changed = (self.files_tab != tab)
        self.files_tab = tab
        self._update_file_tab_styles()
        if changed:
            self.widgets.queue_save()
        self._refresh_recent_files(force=True, redraw=True)

    def _populate_files_box(self):
        if self.files_box is None or not self.files_box.winfo_exists():
            return
        cbg = self._c('card_bg')
        ibg = self._c('item_bg')
        fg = self._c('fg')
        mfg = self._c('muted_fg')
        acc = self._c('accent')
        for child in self.files_box.winfo_children():
            child.destroy()
        items = self.opened_files if self.files_tab == 'recent' else self.fresh_files
        if not items:
            if not self._file_scan_done.get(self.files_tab, False):
                empty_msg = t('bar_files_loading')
            else:
                empty_msg = t('bar_files_empty_recent') if self.files_tab == 'recent' else t('bar_files_empty_fresh')
            lbl = tk.Label(self.files_box, text=empty_msg, bg=cbg, fg=mfg,
                           font=self._f(-1), anchor='w')
            lbl.pack(fill='x', pady=2)
            self._bind_scroll_tree(lbl)
            return
        for item in items:
            row = tk.Frame(self.files_box, bg=cbg)
            row.pack(fill='x', pady=1)
            raw_src = item.get('source') or ''
            src_lbl = _clip(raw_src, 10 if raw_src.isascii() else 6) if raw_src else ''
            prefix = f"[{src_lbl}] " if src_lbl else ''
            raw_name = item['name']
            disp = f"{item['icon']} {prefix}{_clip(raw_name, 20 if raw_name.isascii() else 14)}"
            fb = tk.Button(
                row, text=disp, command=lambda p=item['path']: self.open(p, record_recent=False),
                bg=ibg, fg=fg, activebackground=acc, activeforeground='white',
                font=self._f(0), relief='flat', anchor='w', padx=6, pady=4, cursor='hand2',
            )
            fb.pack(side='left', fill='x', expand=True, padx=(0, 3))
            fb.bind('<Button-3>', lambda _e, p=item['path']: self._reveal_file(p))

            cp_btn = tk.Button(
                row, text=t('bar_btn_copy'), bg=ibg, fg=fg,
                activebackground=GREEN_ACTIVE, activeforeground='white',
                font=self._f(-1), relief='flat', padx=6, pady=4, cursor='hand2',
            )
            cp_btn.configure(command=lambda p=item['path'], b=cp_btn: self._copy_file_item(p, b))
            cp_btn.bind('<Button-3>', lambda _e, p=item['path'], b=cp_btn: self._copy_path_item(p, b))
            cp_btn.pack(side='right')
            self._bind_scroll_tree(row)

    def _on_file_scan_done(self, tab, latest, ok=True):
        self._file_scan_inflight.discard(tab)
        if self._closed or getattr(self.app, '_quitting', False):
            return
        try:
            if not self.win.winfo_exists():
                return
        except tk.TclError:
            return
        first_done = not self._file_scan_done.get(tab, False)
        self._file_scan_done[tab] = True
        changed = False
        if ok:
            if tab == 'recent':
                old_paths = [x['path'] for x in self.opened_files]
                self.opened_files = latest
            else:
                old_paths = [x['path'] for x in self.fresh_files]
                self.fresh_files = latest
            changed = (old_paths != [x['path'] for x in latest])
        if self.files_tab == tab and (first_done or changed):
            self._populate_files_box()
            self.win.update_idletasks()
            self._refresh_if_visible()

    def _drain_file_scans(self):
        while True:
            try:
                tab, latest, ok = self._file_scan_queue.get_nowait()
            except queue.Empty:
                break
            self._on_file_scan_done(tab, latest, ok)

    def _poll_file_scans(self):
        self._file_poll_job = None
        self._drain_file_scans()
        if self._file_scan_inflight and not self._closed and not getattr(self.app, '_quitting', False):
            try:
                if self.win.winfo_exists():
                    self._file_poll_job = self.win.after(25, self._poll_file_scans)
            except tk.TclError:
                pass

    def _refresh_recent_files(self, force=False, redraw=False):
        """异步扫描当前标签对应的最新/最近文件列表，绝不阻塞主界面线程。"""
        self._drain_file_scans()
        tab = self.files_tab if self.files_tab in ('fresh', 'recent') else 'fresh'
        if redraw:
            self._populate_files_box()
            self.win.update_idletasks()
            self._refresh_if_visible()
        if self._closed or tab in self._file_scan_inflight:
            return
        now = time.monotonic()
        last_scan = self._last_file_scans.get(tab, 0.0)
        if not force and now - last_scan < RECENT_SCAN_TTL:
            return
        self._last_file_scans[tab] = now
        self._file_scan_inflight.add(tab)
        scan_fn = scan_opened_recent_files if tab == 'recent' else scan_recent_files
        out_q = self._file_scan_queue

        def worker():
            latest = []
            ok = True
            try:
                latest = scan_fn(limit=5)
            except Exception:
                ok = False
            out_q.put((tab, latest, ok))

        threading.Thread(target=worker, daemon=True).start()
        if self._file_poll_job is None:
            try:
                self._file_poll_job = self.win.after(25, self._poll_file_scans)
            except tk.TclError:
                pass

    def _reveal_file(self, path_str):
        if not reveal_in_explorer(path_str):
            self._show_error(t('bar_err_file_missing', path=path_str))
            self._refresh_recent_files(force=True)
            return
        self.win.withdraw()

    def set_theme_label(self, dark):
        if self.theme_item is not None and self.theme_item.winfo_exists():
            self.theme_item.configure(text=(t('bar_theme_light') if dark else t('bar_theme_dark')))

    def recolor(self, accent):
        """快捷中枢使用自身独立外观配色（self.style），忽略系统强调色轮询以避免重建打断便签输入。"""
        return

    def _reposition(self, anchor_x, anchor_y):
        """按所在显示器工作区重新计算启动栏尺寸、限高自适应滚动并贴右边缘居中定位。"""
        self.win.update_idletasks()
        wl, wt, wr, wb = bounds(anchor_x, anchor_y, work=True)
        work_h = wb - wt
        # 限制抽屉最高不超过工作区约 68%，保持悬浮轻盈感，超出自动开启平滑滚动
        max_win_h = max(220, min(work_h - 16, max(round(work_h * 0.68), round(380 * self.widgets.ui_scale))))
        min_w = round(300 * self.widgets.ui_scale)

        if self.body is not None and self.foot is not None and self.scroll_canvas is not None:
            body_w = self.body.winfo_reqwidth()
            body_h = self.body.winfo_reqheight()
            foot_w = self.foot.winfo_reqwidth()
            foot_h = self.foot.winfo_reqheight()
            total_h = body_h + foot_h + 4
            need_scroll = total_h > max_win_h
            self._scrollable = need_scroll
            bar_w = 10 if need_scroll else 0
            width = max(body_w + bar_w, foot_w, min_w)
            height = min(total_h, max_win_h)
            if need_scroll:
                if not self.scrollbar.winfo_ismapped():
                    self.scrollbar.pack(side='right', fill='y', padx=(0, 2), pady=(6, 0))
            else:
                if self.scrollbar.winfo_ismapped():
                    self.scrollbar.pack_forget()
                self.scroll_canvas.yview_moveto(0.0)
            inner_w = max(120, width - bar_w - 2)
            self.scroll_canvas.itemconfigure(self._body_win_id, width=inner_w)
            self.scroll_canvas.configure(scrollregion=(0, 0, inner_w, body_h))
        else:
            width = max(self.win.winfo_reqwidth(), min_w)
            height = min(self.win.winfo_reqheight(), max_win_h)

        self.win.geometry(f'{width}x{height}+{wr - width}+{wt + max(0, (wb - wt - height) // 2)}')

    def _refresh_if_visible(self):
        if self.win.winfo_viewable():
            self._reposition(self.win.winfo_x() + self.win.winfo_width() // 2,
                             self.win.winfo_y() + self.win.winfo_height() // 2)

    def _toggle_groups_section(self):
        self.toggle_section('groups')

    def fold(self, name):
        self.expanded.symmetric_difference_update({name})
        self.render()
        self._refresh_if_visible()

    def add(self, name, folder):
        self.busy = True
        try:
            path = filedialog.askdirectory(parent=self.win) if folder else filedialog.askopenfilename(parent=self.win)
            if path and path not in self.groups[name]:
                self.groups[name].append(path)
                self.widgets.save()
                self.render()
                self._refresh_if_visible()
        finally:
            self.app.discard_mouse()
            self.busy = False
            self.last_inside = time.monotonic()

    def create_group(self):
        self.busy = True
        try:
            raw = simpledialog.askstring(t('bar_new_grp_title'), t('bar_new_grp_prompt'), parent=self.win)
            name = (raw or '').strip()[:16]
            if name and name not in self.groups:
                self.groups[name] = []
                self.expanded.add(name)
                self.widgets.save()
                self.render()
                self._refresh_if_visible()
        finally:
            self.app.discard_mouse()
            self.busy = False
            self.last_inside = time.monotonic()

    def delete_group(self, name):
        if name in DEFAULT_GROUPS or name not in self.groups:
            return
        self.busy = True
        try:
            if messagebox.askyesno(t('bar_del_grp_title'), t('bar_del_grp_prompt', name=name), parent=self.win):
                self.groups.pop(name, None)
                self.expanded.discard(name)
                self.widgets.save()
                self.render()
                self._refresh_if_visible()
        finally:
            self.app.discard_mouse()
            self.busy = False
            self.last_inside = time.monotonic()

    def remove(self, name, path):
        items = self.groups.get(name, [])
        if path in items:
            items.remove(path)
            self.widgets.save()
            self.render()
            self._refresh_if_visible()

    def _show_error(self, message):
        self.busy = True
        try:
            messagebox.showerror(t('bar_err_open_title'), message, parent=self.win)
        finally:
            self.app.discard_mouse()
            self.busy = False
            self.last_inside = time.monotonic()

    def open(self, path, record_recent=True):
        if not os.path.exists(path):
            self._show_error(t('bar_err_path_missing', path=path))
            self._refresh_recent_files(force=True)
            return
        try:
            os.startfile(path)
        except OSError as e:
            self._show_error(str(e))
            return
        if record_recent:
            key = os.path.normcase(path)
            self.recent = ([path] + [p for p in self.recent if os.path.normcase(p) != key])[:MAX_RECENT]
            self.widgets.save()
        self.win.withdraw()
        if record_recent:
            self.render()

    # ------------------------------------------------------------ 主循环
    def tick(self, now, p, monitor, blocked, monitor_edge, theme_edge, mouse_held=False):
        """返回本轮是否刚弹出（双阈值防回弹：6px 触发、18px 保持，按住鼠标键或拉滚动条时不误弹）。"""
        self._drain_file_scans()
        l, t, r, b = monitor
        enabled = self.enabled.get()
        scale = max(1.0, getattr(self.widgets, 'ui_scale', 1.0))
        enter_px = max(6, round(6 * scale))
        hold_px = max(18, round(18 * scale))
        max_slide_y = round(48 * scale)

        dist = r - 1 - p.x
        threshold = hold_px if self.edge_since is not None else enter_px
        edge = (
            enabled
            and dist <= threshold
            and not blocked
            and not mouse_held
            and not monitor_edge
            and not theme_edge
        )
        if not edge:
            self.edge_since = None
        elif self.edge_since is None or self.edge_monitor != monitor:
            self.edge_since = now
            self.edge_y = p.y
            self.edge_monitor = monitor
        elif abs(p.y - self.edge_y) > max_slide_y:
            # 鼠标在右边缘快速上下拖动滚动条时重置计时，稳停后才呼出抽屉
            self.edge_since = now
            self.edge_y = p.y

        opened = False
        if edge and now - self.edge_since >= OPEN_DELAY:
            if not self.win.winfo_viewable():
                self._set_noactivate(True)
                self._refresh_recent_files()
                self._reposition(p.x, p.y)
                self.win.deiconify()
                opened = True
            self.last_inside = now

        if self.win.winfo_viewable():
            editing_style = bool(self.style_dialog and self.style_dialog.winfo_exists())
            x, y = self.win.winfo_x(), self.win.winfo_y()
            inside = x <= p.x < x + self.win.winfo_width() and y <= p.y < y + self.win.winfo_height()
            if inside or editing_style:
                self.last_inside = now
            if self._note_focused:
                # 防止无边框窗口收不到 FocusOut 导致永远不隐藏，同时保护中文输入法选词与思考停顿：
                # 激活后 0.6s 内提供焦点建立宽限；有草稿文字时不因鼠标移出而超时收起；点击窗外或切走前台立即收起
                fg = user32.GetForegroundWindow()
                grace = (now - self._note_focus_at) < 0.6
                fg_lost = (not grace) and bool(fg) and (fg != self.hwnd) and (not is_own_window(fg))
                clicked_out = (not inside) and mouse_held
                has_draft = bool(self._note_draft.get().strip())
                idle_typing = (not inside) and (not has_draft) and (now - self._note_last_input > 30.0)
                if fg_lost or clicked_out or idle_typing:
                    self._note_focused = False
                    self._set_noactivate(True)
                else:
                    self.last_inside = now
            if not self.busy and not editing_style and (not enabled or blocked or now - self.last_inside > CLOSE_DELAY):
                self._note_focused = False
                self._set_noactivate(True)
                self.win.withdraw()
        return opened
