# -*- coding: utf-8 -*-
"""
Blanket - 鼠标热区自动隐藏 / 显示桌面图标
核心功能使用 Python 标准库；壁纸亮度自适应使用可选依赖 Pillow。

功能：
- 点桌面空白：在桌面空白处左键单击即切换图标显示/隐藏，点图标不受影响
- 系统托盘：左键单击切换图标显示/隐藏，右键菜单（打开设置、切换主题、退出程序）
- 自动模式：鼠标移到屏幕热区（默认顶部边缘）只唤出桌面图标，不弹设置窗口，
            鼠标静止无操作达设定时间后自动隐藏，桌面只剩壁纸
- 手动切换：Ctrl + Alt + H 切换图标，Ctrl + Alt + T 切换深浅主题
- 打开设置：右键托盘选“打开设置”，或再次双击快捷方式；单实例不重复开进程
- 开机自启：写入当前用户注册表 Run 项，无需管理员权限；程序文件夹移动后自动修正
- 不重启资源管理器，图标切换即时生效、完全可逆
"""
import sys
sys.dont_write_bytecode = True

import ctypes
from threading import Thread
import time
import tkinter as tk
from tkinter import ttk
from pathlib import Path

from automation_dialog import open_automation_dialog
import desktop_recovery
from desktop_widgets import Widgets
from desktop_windows import (DesktopClick, get_cursor, icons_visible, set_icons_visible,
                             in_hotzone, input_idle_seconds, invalidate_cache)
from hotkeys import HOTKEY_ACTIONS, HOTKEY_IDS, hotkey_label, parse_hotkey, sanitize_hotkeys
from i18n import LANGUAGE_OPTIONS, lang_from_label, lang_label, set_lang, t
from preferences import load_config, save_config, autostart_enabled, set_autostart, repair_autostart
from quick_hub import turn_off_monitors
from screen_blackout import ScreenBlackout
from theme_schedule import resolve_schedule_state, sanitize_idle_dim, sanitize_theme_schedule
from tray_icon import (
    TrayIcon, HOTKEY_ICONS, HOTKEY_THEME,
    CLI_MSG_NAME, CLI_ACK_MAGIC,
    CLI_CMD_SETTINGS, CLI_CMD_TOGGLE_ICONS, CLI_CMD_TOGGLE_THEME, CLI_CMD_SCREEN_OFF,
    CLI_CMD_AWAKE_TOGGLE, CLI_CMD_AWAKE_ON, CLI_CMD_AWAKE_OFF,
    CLI_CMD_SHOW_ICONS, CLI_CMD_HIDE_ICONS,
)
from win32 import (user32, kernel32, wtsapi32, toplevel_hwnd, key_down, class_name,
                   WNDENUMPROC, SMTO_ABORTIFHUNG,
                   ERROR_ALREADY_EXISTS, EVENT_MODIFY_STATE, WAIT_OBJECT_0,
                   NOTIFY_FOR_THIS_SESSION, VK_LBUTTON, VK_RBUTTON, VK_MBUTTON,
                   VK_CONTROL, VK_MENU, VK_SHIFT, VK_LWIN, VK_RWIN,
                   MOD_CONTROL, MOD_ALT, MOD_SHIFT, MOD_WIN)

# 单实例与“双击快捷方式唤起主窗口”的跨进程内核对象（兼容旧版运行实例唤起）
MUTEX_NAME = 'Local\\Blanket_SingleInstance'
LEGACY_MUTEX_NAME = 'Local\\JingZhuoMian_SingleInstance'
EVENT_NAME = 'Local\\Blanket_ShowRequest'
LEGACY_EVENT_NAME = 'Local\\JingZhuoMian_ShowRequest'

POLL_MS = 150            # 主轮询间隔
MOUSE_POLL_MS = 20       # 鼠标左键轮询间隔（不装全局低级钩子，避免拖慢系统鼠标）

# 配色（Windows 11 简洁浅色风格）
BG = '#F4F7FC'
BLUE = '#2563EB'
BLUE_D = '#1D4ED8'
GREEN = '#16A34A'
GREEN_D = '#15803D'
GRAY = '#94A3B8'
RED = '#DC2626'
RED_D = '#B91C1C'
TEXT = '#1E293B'
SUBTEXT = '#64748B'
WHITE = '#FFFFFF'

# 主窗口深色配色（跟随系统主题一键切换）
DARK_BG = '#0F172A'
DARK_TEXT = '#E2E8F0'
DARK_SUBTEXT = '#94A3B8'
DARK_PANEL = '#1E293B'
DARK_PANEL_HI = '#334155'
DARK_SELECT = '#1E293B'


def _system_dark():
    try:
        from theme_switch import is_dark
        return is_dark()
    except ImportError:
        return False


class App:
    def __init__(self, root, show_event=None):
        self.root = root
        self.cfg = load_config()
        set_lang(self.cfg.get('language', 'zh'))
        self.theme_schedule = self.cfg.setdefault('theme_schedule', sanitize_theme_schedule(None))
        self.idle_dim = self.cfg.setdefault('idle_dim', sanitize_idle_dim(None))
        self.hotkeys = self.cfg.setdefault('hotkeys', sanitize_hotkeys(None))
        self._show_event = show_event
        # 启动时要恢复的图标状态必须先取出来：恢复完成前 refresh_ui 不得覆盖它
        self._initial_visible = icons_visible()
        self._restore_target = self.cfg.get('last_visible')
        self._restoring = True
        self._ui_state = 'unset'
        self._dark = None
        self._quitting = False
        self.recovery_guard = None
        self.automation_dialog = None
        self._warn_until = {}
        self._last_schedule_check = 0.0
        self._solar_probing = False
        self._last_solar_fail = 0.0
        self._hk_held_map = {}
        self._last_screen_off = 0.0
        self._screen_off_timer = None
        self._resume_timer = None
        try:
            from preferences import resource_path
            root.iconbitmap(default=resource_path('Blanket.ico'))
        except tk.TclError:
            pass
        root.title('Blanket')
        root.configure(bg=BG)
        root.resizable(False, False)

        f_title = ('Microsoft YaHei UI', 16, 'bold')
        f_sub = ('Microsoft YaHei UI', 9)
        f_btn = ('Microsoft YaHei UI', 12, 'bold')
        f_state = ('Microsoft YaHei UI', 10, 'bold')
        f_normal = ('Microsoft YaHei UI', 9)
        f_small = ('Microsoft YaHei UI', 8)

        self.subtext_labels = set()
        self.neutral_buttons = set()

        # 顶部极简标题栏：左侧品牌名 + 右侧日夜主题切换小按钮
        header = tk.Frame(root, bg=BG)
        header.pack(fill='x', padx=22, pady=(16, 10))
        tk.Label(header, text='Blanket', font=f_title, bg=BG, fg=TEXT).pack(side='left')
        self.theme_button = tk.Button(
            header, text='☾', command=self.toggle_theme, font=('Segoe UI Symbol', 11),
            bg='#E2E8F0', fg=TEXT, activebackground='#CBD5E1',
            relief='flat', borderwidth=0, cursor='hand2', width=3, pady=2,
        )
        self.theme_button.pack(side='right')
        self.neutral_buttons.add(self.theme_button)

        # 主切换按钮
        self.btn = tk.Button(root, text=t('btn_hide_now'), font=f_btn,
                             bg=BLUE, fg=WHITE, activebackground=BLUE_D,
                             activeforeground=WHITE, relief='flat',
                             borderwidth=0, cursor='hand2',
                             width=18, pady=9, command=self.manual_toggle)
        self.btn.pack(fill='x', padx=22)

        # 状态行
        state_frame = tk.Frame(root, bg=BG)
        state_frame.pack(pady=(9, 4))
        self.dot_canvas = tk.Canvas(state_frame, width=12, height=12, bg=BG, highlightthickness=0)
        self.dot_canvas.pack(side='left', padx=(0, 6))
        self.dot = self.dot_canvas.create_oval(1, 1, 11, 11, fill=GREEN, outline=GREEN)
        self.state_label = tk.Label(state_frame, text=t('state_icons_shown'), font=f_state, bg=BG, fg=TEXT)
        self.state_label.pack(side='left')

        # 精简设置区
        opt = tk.Frame(root, bg=BG)
        opt.pack(fill='x', padx=22, pady=(6, 2))

        def check(text, variable, command, **pack):
            cb = tk.Checkbutton(opt, text=text, variable=variable, font=f_normal, bg=BG, fg=TEXT,
                                activebackground=BG, selectcolor=WHITE, anchor='w',
                                command=command)
            cb.pack(anchor='w', **pack)
            return cb

        self.focus_guard_var = tk.BooleanVar(value=bool(self.cfg.get('focus_guard', True)))
        self.chk_focus_guard = check(t('opt_focus_guard'), self.focus_guard_var, self._persist)

        repair_autostart()     # 程序文件夹移动过或存在旧注册表名时，自动迁移修正
        self.startup_var = tk.BooleanVar(value=autostart_enabled())
        self.chk_startup = check(t('opt_startup'), self.startup_var, self._toggle_autostart, pady=(4, 0))

        self.auto_var = tk.BooleanVar(value=bool(self.cfg['auto']))
        self.chk_auto = check(t('opt_auto_hide'), self.auto_var, self._on_auto_changed, pady=(4, 0))

        # 仅在勾选「自动隐藏」时展开的紧凑两行细项（未勾选时自动收起，保持主窗口极致清爽）
        self.auto_detail_frame = tk.Frame(opt, bg=BG)
        self.zone_var = tk.StringVar(value=self.cfg['zone'])
        zone_row = tk.Frame(self.auto_detail_frame, bg=BG)
        zone_row.pack(fill='x', pady=(4, 2))
        self.zone_label = tk.Label(zone_row, text=t('opt_zone_prefix'), font=f_small, bg=BG, fg=SUBTEXT)
        self.zone_label.pack(side='left')
        self.subtext_labels.add(self.zone_label)
        self.zone_radios = []
        for text_key, val in [('zone_top', 'top'), ('zone_any', 'any'), ('zone_corner', 'corner')]:
            rb = tk.Radiobutton(zone_row, text=t(text_key), variable=self.zone_var, value=val,
                                font=f_small, bg=BG, fg=TEXT, activebackground=BG,
                                selectcolor=WHITE, command=self._persist)
            rb.pack(side='left', padx=(0, 4))
            self.zone_radios.append((rb, text_key))

        self.delay_var = tk.StringVar(value=str(self.cfg['delay']))
        delay_row = tk.Frame(self.auto_detail_frame, bg=BG)
        delay_row.pack(fill='x', pady=(0, 2))
        self.delay_label = tk.Label(delay_row, text=t('opt_delay_prefix'), font=f_small, bg=BG, fg=SUBTEXT)
        self.delay_label.pack(side='left')
        self.subtext_labels.add(self.delay_label)
        self.delay_radios = []
        for text_key, val in [('delay_5', '5'), ('delay_10', '10'), ('delay_20', '20')]:
            rb = tk.Radiobutton(delay_row, text=t(text_key), variable=self.delay_var, value=val,
                                font=f_small, bg=BG, fg=TEXT, activebackground=BG,
                                selectcolor=WHITE, command=self._persist)
            rb.pack(side='left', padx=(0, 6))
            self.delay_radios.append((rb, text_key))

        if self.auto_var.get():
            self.auto_detail_frame.pack(fill='x', padx=(16, 0), pady=(2, 2))

        theme_auto_row = tk.Frame(opt, bg=BG)
        theme_auto_row.pack(fill='x', pady=(4, 0))
        self.auto_theme_var = tk.BooleanVar(value=bool(self.theme_schedule.get('enabled', False)))
        self.chk_auto_theme = tk.Checkbutton(
            theme_auto_row, text=t('opt_auto_theme'), variable=self.auto_theme_var,
            font=f_normal, bg=BG, fg=TEXT, activebackground=BG, selectcolor=WHITE,
            anchor='w', command=self._on_auto_theme_toggled,
        )
        self.chk_auto_theme.pack(side='left')
        self.auto_cfg_btn = tk.Button(theme_auto_row, text=t('btn_automation'), command=self.open_automation,
                                      font=f_small, bg='#E2E8F0', fg=TEXT, activebackground='#CBD5E1',
                                      relief='flat', borderwidth=0, cursor='hand2', padx=8, pady=2)
        self.auto_cfg_btn.pack(side='right', padx=(6, 0))
        self.neutral_buttons.add(self.auto_cfg_btn)

        # 语言切换下拉框（简体中文 / English）
        lang_row = tk.Frame(opt, bg=BG)
        lang_row.pack(fill='x', pady=(6, 0))
        self.lang_label = tk.Label(lang_row, text=t('opt_lang_prefix'), font=f_normal, bg=BG, fg=TEXT)
        self.lang_label.pack(side='left')
        self.lang_var = tk.StringVar(value=lang_label(self.cfg.get('language', 'zh')))
        self.lang_combo = ttk.Combobox(
            lang_row, textvariable=self.lang_var,
            values=[lbl for _, lbl in LANGUAGE_OPTIONS],
            state='readonly', width=13,
        )
        self.lang_combo.pack(side='left', padx=(4, 0))
        self.lang_combo.bind('<<ComboboxSelected>>', self._on_language_changed)

        # 底部一行三按钮
        actions = tk.Frame(root, bg=BG)
        actions.pack(fill='x', padx=22, pady=(10, 4))
        actions.columnconfigure((0, 1, 2), weight=1, uniform='action')

        def action(label, command, column, danger=False):
            button = tk.Button(actions, text=label, command=command, font=f_normal,
                               bg=RED if danger else '#E2E8F0', fg=WHITE if danger else TEXT,
                               activebackground=RED_D if danger else '#CBD5E1',
                               relief='flat', borderwidth=0, cursor='hand2', pady=7)
            if not danger:
                self.neutral_buttons.add(button)
            button.grid(row=0, column=column, sticky='ew', padx=3)
            return button

        self.btn_widgets = action(t('btn_widgets'), lambda: self.widgets.settings(), 0)
        self.btn_hide = action(t('btn_hide_to_tray'), self.hide_window, 1)
        self.btn_quit = action(t('btn_quit'), self.quit_app, 2, danger=True)

        self.hint_label = tk.Label(root, text='', font=f_small, bg=BG, fg=SUBTEXT)
        self.hint_label.pack(pady=(4, 12))
        self.subtext_labels.add(self.hint_label)
        self._refresh_hotkey_hint()

        self.pause_button = None
        self._update_theme_label(_system_dark())
        self._paused = False

        # 运行状态
        self._in_zone = False
        self._last_x, self._last_y = get_cursor()
        self._last_activity = time.monotonic()
        self._grace_until = time.monotonic() + 5  # 启动 5 秒宽限，先看清界面

        root.protocol('WM_DELETE_WINDOW', self.hide_window)

        # 系统托盘图标：WNDPROC 只入队，由 poll_mouse 在正常 Tk 上下文里消费，彻底杜绝 Tcl 重入崩溃
        top_hwnd = toplevel_hwnd(root)
        self.tray = TrayIcon(top_hwnd, self._tray_toggle, self._tray_open, self.quit_app)
        self.tray.on_resume = self.resume_desktop
        self.tray.on_lock = lambda: self.blackout.wake() if getattr(self, 'blackout', None) else None
        self.tray.on_shutdown = lambda: self.blackout.close() if getattr(self, 'blackout', None) else None
        self.tray.on_theme = lambda: self.toggle_theme(manual=True)
        self.tray.get_focus_guard = lambda: self.focus_guard_var.get()
        self.tray.on_toggle_focus_guard = self.toggle_focus_guard
        self.tray.get_monitor_pinned = lambda: bool(getattr(self, 'widgets', None) and self.widgets.monitor.is_pinned())
        self.tray.on_toggle_monitor_pin = self.toggle_monitor_pin
        self.tray.on_hotkey_icons = self.manual_toggle
        self.tray.on_hotkey_theme = lambda: self.toggle_theme(manual=True)
        self.tray.on_hotkey_screen_off = self.screen_off
        self.tray.on_hotkey_awake = self.toggle_awake
        self.tray.on_cli_command = self.handle_cli_command
        self.mouse_cutoff = 0
        self.tray.menu_closed = self.discard_mouse
        self.tray.install(self.hotkeys)
        wtsapi32.WTSRegisterSessionNotification(top_hwnd, NOTIFY_FOR_THIS_SESSION)

        # 点桌面空白处切换图标：使用轻量 20ms 轮询，不安装 WH_MOUSE_LL 全局钩子，
        # 避免 Python GIL 阻塞系统级鼠标消息导致任务栏/游戏里鼠标迟钝
        self.desktop_click = DesktopClick(self._click_unavailable)
        self.blackout = ScreenBlackout(
            self.root,
            wake_on_move=bool(self.cfg.get('screen_off_wake_move', False)),
            on_brightness_guard=self._sync_brightness_guard,
        )
        self.widgets = Widgets(self)
        self.restore_visibility()

        self._persist()
        self._check_theme_schedule(force=True)
        self.refresh_ui()
        self.sync_theme(_system_dark())
        if self.tray.hotkey_conflicts:
            self.root.after(1200, self._notify_hotkey_conflicts)
        self.root.after(POLL_MS, self.poll)
        self.root.after(10, self.poll_mouse)

    # ------------------------------------------------------------ 鼠标
    def _click_unavailable(self):
        from tkinter import messagebox
        self.root.after_idle(lambda: messagebox.showinfo(
            t('msg_desktop_click_title'), t('msg_desktop_click_body'), parent=self.root))

    def discard_mouse(self):
        """菜单或对话框关闭后短暂忽略点击，避免松手瞬间误触发桌面切换。"""
        self.mouse_cutoff = time.monotonic() + 0.12
        self.desktop_click.reset()

    def poll_mouse(self):
        try:
            self.tray.process_events()
            if self._quitting:
                return
            if self.blackout.active or self.widgets.busy or time.monotonic() <= self.mouse_cutoff:
                self.desktop_click.reset()
            elif self.desktop_click.check(suppress=self.widgets.guard_active):
                self._blank_click()
        finally:
            if not self._quitting:
                self.root.after(MOUSE_POLL_MS, self.poll_mouse)

    # ------------------------------------------------------------ 托盘回调
    def _tray_toggle(self):
        self.manual_toggle()

    def open_settings(self):
        if getattr(self, 'blackout', None) and self.blackout.active:
            self.blackout.wake()
        self._grace_until = time.monotonic() + 5
        self.root.deiconify()
        self.root.lift()
        self._last_activity = time.monotonic()

    _tray_open = open_settings

    def _blank_click(self):
        """点桌面空白处：切换图标显示/隐藏。"""
        self.manual_toggle()

    # ------------------------------------------------------------ 提示与自动化设置
    def warn_user(self, key, title, message, cooldown=60.0):
        """带节流冷却的托盘气泡提示，避免异常时连续弹窗轰炸。"""
        now = time.monotonic()
        if now < self._warn_until.get(key, 0.0):
            return False
        self._warn_until[key] = now + float(cooldown)
        try:
            self.tray.notify(title, message)
        except Exception:
            pass
        return True

    def _notify_hotkey_conflicts(self):
        conflicts = getattr(self.tray, 'hotkey_conflicts', {})
        if not conflicts:
            return
        desc = t('list_sep').join(f'{hotkey_label(k)}({v})' for k, v in conflicts.items())
        self.warn_user(
            'hotkey_conflict',
            t('notify_hk_conflict_title'),
            t('notify_hk_conflict_body', desc=desc),
            cooldown=120.0,
        )

    def _refresh_hotkey_hint(self):
        hk_i = self.hotkeys.get('icons') or t('hk_unset')
        hk_t = self.hotkeys.get('theme') or t('hk_unset')
        self.hint_label.config(text=t('hint_hotkey_line', icons=hk_i, theme=hk_t))

    def _on_language_changed(self, _event=None):
        new_lang = lang_from_label(self.lang_var.get())
        old_lang = self.cfg.get('language', 'zh')
        set_lang(new_lang)
        self.cfg['language'] = new_lang
        self._persist()
        if new_lang != old_lang:
            self.apply_language()

    def apply_language(self):
        """语言切换后实时刷新主界面、托盘提示及各桌面挂件文案。"""
        self.chk_focus_guard.config(text=t('opt_focus_guard'))
        self.chk_startup.config(text=t('opt_startup'))
        self.chk_auto.config(text=t('opt_auto_hide'))
        self.zone_label.config(text=t('opt_zone_prefix'))
        for rb, key in self.zone_radios:
            rb.config(text=t(key))
        self.delay_label.config(text=t('opt_delay_prefix'))
        for rb, key in self.delay_radios:
            rb.config(text=t(key))
        self.chk_auto_theme.config(text=t('opt_auto_theme'))
        self.auto_cfg_btn.config(text=t('btn_automation'))
        self.lang_label.config(text=t('opt_lang_prefix'))
        self.lang_var.set(lang_label(self.cfg.get('language', 'zh')))
        self.btn_widgets.config(text=t('btn_widgets'))
        self.btn_hide.config(text=t('btn_hide_to_tray'))
        self.btn_quit.config(text=t('btn_quit'))
        if self.pause_button is not None:
            self.pause_button.config(text=t('btn_resume_auto') if self._paused else t('btn_pause_auto'))

        self._ui_state = 'unset'
        self.refresh_ui()
        self._refresh_hotkey_hint()
        self.tray.update_tip()

        self.root.update_idletasks()
        w = max(self.root.winfo_reqwidth(), round(300 * self.root.winfo_fpixels('1i') / 96))
        h = min(self.root.winfo_reqheight() + 8, self.root.winfo_screenheight() - 40)
        self.root.geometry(f'{w}x{h}')

        if getattr(self, 'widgets', None):
            from countdown_widget import default_finish_quotes, is_builtin_quotes
            self.widgets.last_clock = ''
            self.widgets.redraw()
            self.widgets.bar.render()
            self.widgets.bar._refresh_if_visible()
            mon = self.widgets.monitor
            if mon.sampler._ping_text in ('超时', 'Timeout'):
                mon.sampler._ping_text = t('mon_timeout')
            if mon.visible:
                mon.sample(time.monotonic())
            mon.render()
            cd = self.widgets.countdown
            if cd.dialog and cd.dialog.winfo_exists() and callable(getattr(cd.dialog, '_save_quotes_fn', None)):
                cd.dialog._save_quotes_fn()
            if is_builtin_quotes(cd.quotes):
                cd.quotes = list(default_finish_quotes())
            cd._last_text = ''
            self.widgets.media._render()
            self.widgets.media.lyrics.refresh_now()

            # 若次级设置窗口当前正打开，自动重开以立即应用新语言
            if self.automation_dialog and self.automation_dialog.winfo_exists():
                self.automation_dialog.destroy()
                self.open_automation()
            if self.widgets.settings_window and self.widgets.settings_window.winfo_exists():
                self.widgets.settings_window.destroy()
                self.widgets.settings()
            if self.widgets.bar.style_dialog and self.widgets.bar.style_dialog.winfo_exists():
                self.widgets.bar.style_dialog.destroy()
                self.widgets.bar.open_style_settings()
            if self.widgets.media.dialog and self.widgets.media.dialog.winfo_exists():
                self.widgets.media.dialog.destroy()
                self.widgets.media.open_settings()
            if mon.dialog and mon.dialog.winfo_exists():
                if 'ping_host' in mon.controls:
                    mon.cfg['ping_host'] = mon.controls['ping_host'].get().strip() or mon.defaults['ping_host']
                committed = self.widgets.cfg.get('monitor')
                if isinstance(committed, dict):
                    committed.update(mon.cfg)
                mon.flush_save()
                mon.dialog.destroy()
                mon.dialog = None
                mon.controls = {}
                mon.settings()
            if cd.dialog and cd.dialog.winfo_exists():
                cd.dialog.destroy()
                cd.dialog = None
                cd.open_settings()

    def open_automation(self):
        open_automation_dialog(self)

    def _on_auto_theme_toggled(self):
        self.update_theme_schedule(enabled=self.auto_theme_var.get(), apply_now=True,
                                   probe_loc=(self.theme_schedule.get('mode') == 'solar'))

    def update_hotkeys(self, new_hotkeys, notify_conflict=True):
        self.hotkeys = sanitize_hotkeys(new_hotkeys)
        self.cfg['hotkeys'] = dict(self.hotkeys)
        self._hk_held_map.clear()
        conflicts = self.tray.apply_hotkeys(self.hotkeys)
        self._refresh_hotkey_hint()
        save_config(self.cfg)
        if conflicts and notify_conflict:
            self._notify_hotkey_conflicts()
        return conflicts

    def refresh_solar_location(self, on_done=None):
        """在后台线程获取一次本地经纬度用于计算日出日落时间，不阻塞界面。"""
        if self._solar_probing:
            return
        self._solar_probing = True

        def worker():
            point = None
            place = ''
            try:
                import local_weather
                lat, lon, loc_place = local_weather.location()
                point = [lat, lon]
                place = loc_place or ''
            except Exception:
                self._last_solar_fail = time.monotonic()
            finally:
                def finish():
                    self._solar_probing = False
                    if point is not None:
                        self.theme_schedule['solar_point'] = point
                        if place:
                            self.theme_schedule['solar_place'] = place
                        self.cfg['theme_schedule'] = dict(self.theme_schedule)
                        save_config(self.cfg)
                        self._check_theme_schedule(force=True)
                    if callable(on_done):
                        try:
                            on_done()
                        except Exception:
                            pass
                try:
                    self.root.after_idle(finish)
                except tk.TclError:
                    self._solar_probing = False

        Thread(target=worker, name='solar-location', daemon=True).start()

    def update_theme_schedule(self, enabled=None, mode=None, light_time=None, dark_time=None,
                              apply_now=False, probe_loc=False, on_done=None, on_loc=None):
        merged = dict(self.theme_schedule)
        if enabled is not None:
            merged['enabled'] = bool(enabled)
        if mode is not None:
            merged['mode'] = mode
        if light_time is not None:
            merged['light_time'] = light_time
        if dark_time is not None:
            merged['dark_time'] = dark_time
        if apply_now:
            merged['manual_window'] = ''
        self.theme_schedule = sanitize_theme_schedule(merged)
        self.cfg['theme_schedule'] = dict(self.theme_schedule)
        if hasattr(self, 'auto_theme_var'):
            self.auto_theme_var.set(bool(self.theme_schedule['enabled']))
        save_config(self.cfg)
        if apply_now and self.theme_schedule['enabled']:
            self._check_theme_schedule(force=True)
        if probe_loc and self.theme_schedule['mode'] == 'solar':
            weather_pt = getattr(self, 'widgets', None) and self.widgets.weather.get('point')
            if not weather_pt and not self.theme_schedule.get('solar_point'):
                self.refresh_solar_location(on_done=on_loc or on_done)

    def update_idle_dim(self, enabled=None, minutes=None, opacity=None, wake_on_move=None):
        merged = dict(self.idle_dim)
        if enabled is not None:
            merged['enabled'] = bool(enabled)
        if minutes is not None:
            merged['minutes'] = minutes
        if opacity is not None:
            merged['opacity'] = opacity
        self.idle_dim = sanitize_idle_dim(merged)
        self.cfg['idle_dim'] = dict(self.idle_dim)
        if wake_on_move is not None:
            self.cfg['screen_off_wake_move'] = bool(wake_on_move)
            if getattr(self, 'blackout', None):
                self.blackout.wake_on_move = bool(wake_on_move)
        save_config(self.cfg)
        if getattr(self, 'widgets', None):
            self.widgets.apply_idle_dim(self.idle_dim, input_idle_seconds())

    def _check_theme_schedule(self, force=False):
        if not self.theme_schedule.get('enabled'):
            return
        now_mono = time.monotonic()
        if not force and (now_mono - self._last_schedule_check) < 10.0:
            return
        self._last_schedule_check = now_mono

        weather_cache = getattr(self, 'widgets', None) and self.widgets.weather
        if (self.theme_schedule.get('mode') == 'solar'
                and not (isinstance(weather_cache, dict) and weather_cache.get('point'))
                and not self.theme_schedule.get('solar_point')
                and (now_mono - self._last_solar_fail) >= 300.0):
            self.refresh_solar_location()

        st = resolve_schedule_state(self.theme_schedule, weather_cache=weather_cache)
        if self.theme_schedule.get('manual_window') == st['window_id']:
            return
        if self.theme_schedule.get('manual_window'):
            self.theme_schedule['manual_window'] = ''
            self.cfg['theme_schedule'] = dict(self.theme_schedule)
            save_config(self.cfg)

        try:
            import theme_switch
            if theme_switch.is_dark() != st['target_dark']:
                if theme_switch.set_theme(st['target_dark']):
                    self.sync_theme(st['target_dark'])
                    if getattr(self, 'widgets', None):
                        self.widgets.theme()
        except OSError:
            pass

    def _sync_brightness_guard(self, brightness_or_none):
        """将息屏前的原始背光百分比实时同步给守护子进程，防止主进程被强杀后屏幕停在 0% 亮度。"""
        guard = self.recovery_guard
        if not guard or not guard.stdin:
            return
        msg = b'brightness:clear\n' if brightness_or_none is None else f'brightness:{int(brightness_or_none)}\n'.encode('ascii')
        try:
            guard.stdin.write(msg)
            guard.stdin.flush()
        except OSError:
            pass

    def screen_off(self, delay_ms=150):
        now = time.monotonic()
        if now - self._last_screen_off < 1.5:
            return
        self._last_screen_off = now
        if self._screen_off_timer is not None:
            try:
                self.root.after_cancel(self._screen_off_timer)
            except tk.TclError:
                pass
            self._screen_off_timer = None
        if getattr(self, 'blackout', None) and self.blackout.active:
            self.blackout.wake()
            return
        if self.cfg.get('screen_off_mode') == 'hardware':
            hwnd = getattr(getattr(self, 'tray', None), 'hwnd', None)
            wait_ms = max(350, int(delay_ms))
            self._screen_off_timer = self.root.after(wait_ms, lambda: self._run_hardware_screen_off(hwnd))
            return
        if delay_ms > 0:
            self._screen_off_timer = self.root.after(int(delay_ms), self._run_blackout_screen_off)
        else:
            self._run_blackout_screen_off()

    def _run_blackout_screen_off(self):
        self._screen_off_timer = None
        self.blackout.start()

    def _run_hardware_screen_off(self, hwnd):
        self._screen_off_timer = None
        turn_off_monitors(hwnd)

    def toggle_awake(self, enable=None):
        if getattr(self, 'widgets', None) and getattr(self.widgets, 'bar', None):
            return self.widgets.bar.set_awake(enable)
        return False

    def handle_cli_command(self, cmd_id):
        if cmd_id == CLI_CMD_SETTINGS:
            self.open_settings()
        elif cmd_id == CLI_CMD_TOGGLE_ICONS:
            self.manual_toggle()
        elif cmd_id == CLI_CMD_SHOW_ICONS:
            self.set_icons_state(True)
        elif cmd_id == CLI_CMD_HIDE_ICONS:
            self.set_icons_state(False)
        elif cmd_id == CLI_CMD_TOGGLE_THEME:
            self.toggle_theme(manual=True)
        elif cmd_id == CLI_CMD_SCREEN_OFF:
            self.screen_off()
        elif cmd_id == CLI_CMD_AWAKE_TOGGLE:
            self.toggle_awake(None)
        elif cmd_id == CLI_CMD_AWAKE_ON:
            self.toggle_awake(True)
        elif cmd_id == CLI_CMD_AWAKE_OFF:
            self.toggle_awake(False)

    # ------------------------------------------------------------ 操作
    def _report_icon_failure(self):
        self.state_label.config(text=t('state_icons_missing'))
        self.warn_user(
            'desktop_icons',
            t('notify_icons_fail_title'),
            t('notify_icons_fail_body'),
        )

    def set_icons_state(self, show):
        if not set_icons_visible(bool(show)):
            invalidate_cache()
            if not set_icons_visible(bool(show)):
                self._report_icon_failure()
                return False
        self._last_activity = time.monotonic()
        self.refresh_ui()
        return True

    def manual_toggle(self):
        vis = icons_visible()
        if vis is None:
            invalidate_cache()
            vis = icons_visible()
        if vis is None:
            self._report_icon_failure()
            return
        self.set_icons_state(not vis)

    def _on_auto_changed(self):
        if self.auto_var.get():
            self.auto_detail_frame.pack(fill='x', padx=(16, 0), pady=(2, 2))
        else:
            self.auto_detail_frame.pack_forget()
        self.root.update_idletasks()
        w = max(self.root.winfo_reqwidth(), round(300 * self.root.winfo_fpixels('1i') / 96))
        h = min(self.root.winfo_reqheight() + 8, self.root.winfo_screenheight() - 40)
        self.root.geometry(f'{w}x{h}')
        self._persist()

    def pause_auto(self):
        self._paused = not self._paused
        if self.pause_button is not None:
            self.pause_button.config(text=t('btn_resume_auto') if self._paused else t('btn_pause_auto'))
        self._last_activity = time.monotonic()

    def _update_theme_label(self, dark):
        self.theme_button.config(text='☀' if dark else '☾')

    def sync_theme(self, dark):
        """当外部或程序内切换了系统深浅色时，同步更新主窗口配色与按钮文字。"""
        dark = bool(dark)
        if dark == self._dark:
            return
        self._dark = dark
        self._restyle(dark)
        self._update_theme_label(dark)

    def toggle_theme(self, manual=True):
        """一键切换 Windows 深色/浅色主题，应用和浏览器同时生效。"""
        try:
            import theme_switch
            dark = theme_switch.toggle()
        except OSError as error:
            if self.root.winfo_viewable():
                from tkinter import messagebox
                messagebox.showerror(t('err_theme_title'), str(error), parent=self.root)
            else:
                self.warn_user('theme_err', t('notify_theme_err_title'),
                               t('notify_theme_err_body'))
            return
        if manual and self.theme_schedule.get('enabled'):
            weather_cache = getattr(self, 'widgets', None) and self.widgets.weather
            st = resolve_schedule_state(self.theme_schedule, weather_cache=weather_cache)
            self.theme_schedule['manual_window'] = st['window_id']
            self.cfg['theme_schedule'] = dict(self.theme_schedule)
            save_config(self.cfg)
        self.sync_theme(dark)
        self.widgets.theme()               # 刷新时钟配色与主题按钮

    def _restyle(self, dark):
        """让主窗口配色跟随系统深/浅色主题。"""
        bg = DARK_BG if dark else BG
        text = DARK_TEXT if dark else TEXT
        sub = DARK_SUBTEXT if dark else SUBTEXT
        select = DARK_SELECT if dark else WHITE

        def walk(w):
            cls = w.winfo_class()
            if cls == 'Toplevel':
                return  # 挂件窗口各自管理配色，不递归
            try:
                if cls == 'Label':
                    fg = sub if w in self.subtext_labels else text
                    w.configure(bg=bg, fg=fg)
                elif cls in ('Frame', 'Canvas'):
                    w.configure(bg=bg)
                elif cls in ('Checkbutton', 'Radiobutton'):
                    w.configure(bg=bg, activebackground=bg, activeforeground=text, fg=text, selectcolor=select)
                elif cls == 'Button' and w in self.neutral_buttons:
                    w.configure(bg=DARK_PANEL if dark else '#E2E8F0',
                                activebackground=DARK_PANEL_HI if dark else '#CBD5E1',
                                fg=text, activeforeground=text)
                for child in w.winfo_children():
                    walk(child)
            except tk.TclError:
                pass

        # ttk 控件与 tk.Scale 走全局样式，设置窗口等弹窗同步生效
        from tkinter import ttk
        from ui_helpers import install_checkmark_style
        style = ttk.Style(self.root)
        if style.theme_use() != 'clam':
            style.theme_use('clam')
        ui_scale = max(1.0, self.root.winfo_fpixels('1i') / 96.0)
        install_checkmark_style(self.root, style, dark=dark, ui_scale=ui_scale)
        style.configure('.', background=bg, foreground=text, fieldbackground=select,
                        troughcolor=bg, selectbackground=BLUE, selectforeground=WHITE,
                        insertcolor=text, arrowcolor=text)
        for name in ('TButton', 'TCheckbutton', 'TRadiobutton', 'TCombobox', 'TEntry', 'TSpinbox'):
            style.map(name, foreground=[('disabled', sub), ('active', text), ('!disabled', text)],
                      background=[('active', select)], fieldbackground=[('readonly', select), ('!disabled', select)])
        self.root.option_add('*Scale.background', bg)
        self.root.option_add('*Scale.foreground', text)
        self.root.option_add('*Scale.troughColor', select)
        self.root.option_add('*Toplevel.background', bg)

        def scales(parent):
            for child in parent.winfo_children():
                if isinstance(child, tk.Scale):
                    child.configure(bg=bg, fg=text, troughcolor=select)
                scales(child)

        scales(self.root)
        self.root.configure(bg=bg)
        walk(self.root)

    def desktop_icons_visible(self):
        return icons_visible()

    def hide_window(self):
        self.root.withdraw()

    def _toggle_autostart(self):
        if not set_autostart(self.startup_var.get()):
            # 写入失败则回退为实际状态
            self.startup_var.set(autostart_enabled())

    def toggle_focus_guard(self):
        self.focus_guard_var.set(not self.focus_guard_var.get())
        self._persist()

    def toggle_monitor_pin(self):
        if getattr(self, 'widgets', None) and getattr(self.widgets, 'monitor', None):
            self.widgets.monitor.toggle_pin()

    def _persist(self):
        self.cfg.update({
            'auto': self.auto_var.get(),
            'focus_guard': self.focus_guard_var.get(),
            'zone': self.zone_var.get(),
            'delay': self.delay_var.get(),
            'theme_schedule': dict(self.theme_schedule),
            'idle_dim': dict(self.idle_dim),
            'hotkeys': dict(self.hotkeys),
        })
        save_config(self.cfg)

    def restore_visibility(self, attempt=0):
        """恢复上次退出前的图标状态；资源管理器尚未就绪时每 0.5 秒重试，最多 10 秒。"""
        if self._restore_target is not None:
            state = icons_visible()
            if state is None and attempt < 20:
                self.root.after(500, lambda: self.restore_visibility(attempt + 1))
                return
            if state is not None and state != self._restore_target:
                set_icons_visible(self._restore_target)
        self._restoring = False
        self.refresh_ui()

    def resume_desktop(self):
        """睡眠唤醒、解锁、显示器变化或资源管理器重启后，防抖合并刷新的同时重新定位桌面窗口。"""
        if self._resume_timer is not None:
            try:
                self.root.after_cancel(self._resume_timer)
            except tk.TclError:
                pass
        self._resume_timer = self.root.after(200, self._do_resume_desktop)

    def _do_resume_desktop(self):
        self._resume_timer = None
        if self._quitting:
            return
        invalidate_cache()
        self.widgets.reset_refresh()
        self.refresh_ui()

    def quit_app(self):
        if self._quitting:
            return
        self._quitting = True
        # 先立刻隐藏所有窗口并移除托盘图标，避免清理 I/O 与钩子卸载造成“退出卡一下”
        try:
            self.root.withdraw()
            if getattr(self, 'blackout', None):
                self.blackout.close()
            if self.automation_dialog and self.automation_dialog.winfo_exists():
                self.automation_dialog.withdraw()
            self.widgets.hide_all()
            self.root.update_idletasks()
        except tk.TclError:
            pass
        self.tray.destroy()

        state = icons_visible()
        if state is not None:
            self.cfg['last_visible'] = state
        self.widgets.monitor.cancel_save()
        self.widgets.save()          # 会一并保存 self.cfg
        self.widgets.worker.shutdown(wait=False, cancel_futures=True)
        wtsapi32.WTSUnRegisterSessionNotification(self.tray.hwnd)
        # 退出前仅当启动时桌面图标原本是显示的（而非用户在 Windows 里本来就关掉了图标）时，才恢复显示；
        # 仅在确认无需恢复或恢复成功后才通知守护进程撤退，否则留给守护进程在管道 EOF 后重试兜底
        need_restore = (state is False) and (self._initial_visible is not False)
        restored = not need_restore
        if need_restore:
            restored = bool(set_icons_visible(True) and icons_visible() is True)
        if self.recovery_guard:
            try:
                if restored:
                    self.recovery_guard.stdin.write(b'restored\n')
                self.recovery_guard.stdin.close()
            except OSError:
                pass
        self.root.destroy()

    # ------------------------------------------------------------ 显示恢复
    def _ensure_shown(self):
        # 热区只唤出桌面图标，不自动弹出设置主窗口（避免打扰）
        if icons_visible() is False:
            set_icons_visible(True)
        # 显示时重置活动计时，给用户完整的无操作宽限
        self._last_activity = time.monotonic()
        self.refresh_ui()

    # ------------------------------------------------------------ 快捷键
    def check_hotkey(self):
        if getattr(self.tray, 'suspended', False):
            self._hk_held_map.clear()
            return
        # 已通过 RegisterHotKey 注册的热键由系统事件分发，仅对被其他程序占用的热键回退轮询
        actions = {
            'icons': self.manual_toggle,
            'theme': lambda: self.toggle_theme(manual=True),
            'screen_off': self.screen_off,
            'awake': self.toggle_awake,
        }
        for action in HOTKEY_ACTIONS:
            hk_id = HOTKEY_IDS[action]
            if hk_id in self.tray.hotkeys_registered:
                self._hk_held_map[action] = False
                continue
            parsed = parse_hotkey(self.hotkeys.get(action, ''))
            if parsed is None:
                self._hk_held_map[action] = False
                continue
            mods, vk, _canon = parsed
            ok = key_down(vk)
            if ok and (mods & MOD_CONTROL) and not key_down(VK_CONTROL):
                ok = False
            if ok and (mods & MOD_ALT) and not key_down(VK_MENU):
                ok = False
            if ok and (mods & MOD_SHIFT) and not key_down(VK_SHIFT):
                ok = False
            if ok and (mods & MOD_WIN) and not (key_down(VK_LWIN) or key_down(VK_RWIN)):
                ok = False
            if ok and not self._hk_held_map.get(action, False):
                actions[action]()
            self._hk_held_map[action] = ok

    # ------------------------------------------------------------ 主轮询
    def poll(self):
        try:
            self._poll_once()
        finally:
            # 即使本轮出错也继续调度，避免一次异常让整个程序停止响应
            if not self._quitting:
                self.root.after(POLL_MS, self.poll)

    def _poll_once(self):
        self.check_hotkey()
        self._check_theme_schedule()

        # 用户双击快捷方式（第二个实例）请求打开设置窗口
        if self._show_event is not None and \
                kernel32.WaitForSingleObject(self._show_event, 0) == WAIT_OBJECT_0:
            self._tray_open()

        if (not self.blackout.active) and self.auto_var.get() and not self._paused and time.monotonic() >= self._grace_until:
            x, y = get_cursor()

            # 鼠标位置变化 = 用户在活动，刷新最后活动时间
            if (x, y) != (self._last_x, self._last_y):
                self._last_x, self._last_y = x, y
                self._last_activity = time.monotonic()

            in_zone = in_hotzone(x, y, self.zone_var.get())
            entered = in_zone and not self._in_zone
            self._in_zone = in_zone
            if entered:
                fg = user32.GetForegroundWindow()
                fg_cls = class_name(fg)
                if not self.widgets.fullscreen_active(fg, fg_cls) and not self.widgets.guard_active:
                    self._ensure_shown()
            elif not in_zone and icons_visible():
                # 图标显示中：仅当鼠标静止、无操作超过设定时间才隐藏（按住鼠标拖拽图标期间持续刷新活动时间）
                if any(key_down(key) for key in (VK_LBUTTON, VK_RBUTTON, VK_MBUTTON)):
                    self._last_activity = time.monotonic()
                    idle = 0
                else:
                    idle = min(time.monotonic() - self._last_activity, input_idle_seconds())
                if idle >= int(self.delay_var.get()):
                    set_icons_visible(False)

        self.refresh_ui()

    def refresh_ui(self):
        vis = icons_visible()
        # 记住最近状态供下次启动恢复；启动恢复完成前不覆盖，否则会冲掉要恢复的目标
        if vis is not None and not self._restoring and self.cfg.get('last_visible') != vis:
            self.cfg['last_visible'] = vis
            self.widgets.queue_save()
        if self._ui_state == vis:
            return
        self._ui_state = vis
        if vis is None:
            self.state_label.config(text=t('state_icons_unknown'))
            return
        if vis:
            self.btn.config(text=t('btn_hide_now'), bg=BLUE, activebackground=BLUE_D)
            self.state_label.config(text=t('state_icons_shown'))
            self.dot_canvas.itemconfig(self.dot, fill=GREEN, outline=GREEN)
        else:
            self.btn.config(text=t('btn_show_now'), bg=GREEN, activebackground=GREEN_D)
            self.state_label.config(text=t('state_icons_hidden'))
            self.dot_canvas.itemconfig(self.dot, fill=GRAY, outline=GRAY)


def _signal_running_instance(mutex, event_names=(EVENT_NAME, LEGACY_EVENT_NAME)):
    """已有实例在运行：通知它显示设置窗口，然后本进程退出。"""
    existing_event = None
    for _ in range(20):
        for ev_name in event_names:
            existing_event = kernel32.OpenEventW(EVENT_MODIFY_STATE, False, ev_name)
            if existing_event:
                break
        if existing_event:
            break
        time.sleep(0.1)
    if mutex:
        kernel32.CloseHandle(mutex)
    if not existing_event:
        set_lang(load_config().get('language', 'zh'))
        raise RuntimeError(t('err_signal_running'))
    kernel32.SetEvent(existing_event)
    kernel32.CloseHandle(existing_event)


CLI_FLAG_TO_CMD = {
    '--settings': CLI_CMD_SETTINGS,
    '--toggle-icons': CLI_CMD_TOGGLE_ICONS,
    '--show-icons': CLI_CMD_SHOW_ICONS,
    '--hide-icons': CLI_CMD_HIDE_ICONS,
    '--toggle-theme': CLI_CMD_TOGGLE_THEME,
    '--screen-off': CLI_CMD_SCREEN_OFF,
    '--awake-toggle': CLI_CMD_AWAKE_TOGGLE,
    '--awake-on': CLI_CMD_AWAKE_ON,
    '--awake-off': CLI_CMD_AWAKE_OFF,
}


def parse_cli_args(argv):
    """解析命令行参数 -> (mode, payload)，mode 为 help / restore-icons / remote / run。"""
    args = [str(a).strip().lower() for a in (argv or ())]
    if '--help' in args or '-h' in args:
        return 'help', None
    if '--restore-icons' in args:
        return 'restore-icons', None
    for arg in args:
        if arg in CLI_FLAG_TO_CMD:
            return 'remote', CLI_FLAG_TO_CMD[arg]
    start_minimized = ('--minimized' in args) or ('-m' in args)
    return 'run', start_minimized


def _send_cli_command(cmd_id):
    """向已在运行中的 Blanket 主实例发送遥控指令，成功返回 True。"""
    cli_msg = user32.RegisterWindowMessageW(CLI_MSG_NAME)
    if not cli_msg:
        return False
    delivered = []

    def enum_cb(hwnd, _lparam):
        length = user32.GetWindowTextLengthW(hwnd)
        if length == 7:  # len('Blanket')
            buf = ctypes.create_unicode_buffer(16)
            user32.GetWindowTextW(hwnd, buf, 16)
            if buf.value == 'Blanket':
                res = ctypes.c_size_t()
                ok = user32.SendMessageTimeoutW(
                    hwnd, cli_msg, int(cmd_id), None, SMTO_ABORTIFHUNG, 400, ctypes.byref(res),
                )
                if ok and res.value == CLI_ACK_MAGIC:
                    delivered.append(True)
                    return False
        return True

    user32.EnumWindows(WNDENUMPROC(enum_cb), 0)
    return bool(delivered)


def _run_standalone_blackout(cfg):
    """主实例未运行时，以独立轻量窗口执行无闪烁纯黑息屏，唤醒后自动还原背光并退出。"""
    root = tk.Tk()
    root.withdraw()
    guard = desktop_recovery.start()

    def sync_guard(val):
        if guard and guard.stdin:
            line = b'brightness:clear\n' if val is None else f'brightness:{int(val)}\n'.encode('ascii')
            try:
                guard.stdin.write(line)
                guard.stdin.flush()
            except OSError:
                pass

    holder = {}

    def finish():
        blk = holder.get('blk')
        if blk is not None:
            blk.close()
        if guard and guard.stdin:
            try:
                guard.stdin.write(b'restored\n')
                guard.stdin.close()
            except OSError:
                pass
        try:
            root.destroy()
        except tk.TclError:
            pass

    blk = ScreenBlackout(
        root,
        wake_on_move=bool(cfg.get('screen_off_wake_move', False)),
        on_brightness_guard=sync_guard,
        on_wake=lambda: root.after(20, finish),
    )
    holder['blk'] = blk
    root.after(80, blk.start)
    root.mainloop()


def _run_stateless_cli(cmd_id):
    """主实例未运行时，直接执行无需常驻后台的命令行指令。"""
    if cmd_id == CLI_CMD_TOGGLE_ICONS:
        vis = icons_visible()
        return False if vis is None else set_icons_visible(not vis)
    if cmd_id == CLI_CMD_SHOW_ICONS:
        return set_icons_visible(True)
    if cmd_id == CLI_CMD_HIDE_ICONS:
        return set_icons_visible(False)
    if cmd_id == CLI_CMD_TOGGLE_THEME:
        import theme_switch
        theme_switch.toggle()
        return True
    if cmd_id == CLI_CMD_SCREEN_OFF:
        cfg = load_config()
        if cfg.get('screen_off_mode') == 'hardware':
            turn_off_monitors()
        else:
            _run_standalone_blackout(cfg)
        return True
    return False


def main():
    mode, payload = parse_cli_args(sys.argv[1:])
    if mode == 'help':
        set_lang(load_config().get('language', 'zh'))
        print(t('cli_help'))
        return
    if mode == 'restore-icons':
        desktop_recovery.recover_icons()
        return

    start_minimized = bool(payload) if mode == 'run' else False
    remote_cmd = payload if mode == 'remote' else None

    legacy_mutex = kernel32.CreateMutexW(None, False, LEGACY_MUTEX_NAME)
    if legacy_mutex and ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        if remote_cmd is not None:
            for _ in range(10):
                if _send_cli_command(remote_cmd):
                    kernel32.CloseHandle(legacy_mutex)
                    return
                time.sleep(0.1)
        if start_minimized:
            kernel32.CloseHandle(legacy_mutex)
        else:
            _signal_running_instance(legacy_mutex, (LEGACY_EVENT_NAME, EVENT_NAME))
        return
    if legacy_mutex:
        kernel32.CloseHandle(legacy_mutex)

    mutex = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not mutex:
        raise ctypes.WinError(ctypes.get_last_error())
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        if remote_cmd is not None:
            for _ in range(10):
                if _send_cli_command(remote_cmd):
                    kernel32.CloseHandle(mutex)
                    return
                time.sleep(0.1)
        if start_minimized:
            kernel32.CloseHandle(mutex)
        elif remote_cmd in (None, CLI_CMD_SETTINGS):
            _signal_running_instance(mutex)
        else:
            kernel32.CloseHandle(mutex)
        return

    if remote_cmd is not None and remote_cmd != CLI_CMD_SETTINGS:
        kernel32.CloseHandle(mutex)
        set_lang(load_config().get('language', 'zh'))
        try:
            ok = _run_stateless_cli(remote_cmd)
            if not ok and remote_cmd in (CLI_CMD_AWAKE_TOGGLE, CLI_CMD_AWAKE_ON, CLI_CMD_AWAKE_OFF):
                print(t('cli_need_running'))
        except OSError as err:
            print(t('cli_exec_failed', err=err))
        return

    # 主实例：创建自动复位的唤起事件（manualReset=False）
    show_event = kernel32.CreateEventW(None, False, False, EVENT_NAME)
    if not show_event:
        error = ctypes.get_last_error()
        kernel32.CloseHandle(mutex)
        raise ctypes.WinError(error)

    try:
        root = tk.Tk()
        # 先隐藏再构建组件并计算居中坐标，避免窗口先在默认左上角闪一下再跳到屏幕中间
        root.withdraw()
        guard = desktop_recovery.start()
        app = App(root, show_event)
        app.recovery_guard = guard

        root.update_idletasks()
        w = max(root.winfo_reqwidth(), round(300 * root.winfo_fpixels('1i') / 96))
        # 高度随内容自适应，确保所有选项都完整可见
        screen_h = root.winfo_screenheight()
        h = min(root.winfo_reqheight() + 8, screen_h - 40)
        x = (root.winfo_screenwidth() - w) // 2
        y = (screen_h - h) // 4
        root.geometry(f'{w}x{h}+{x}+{y}')
        if not start_minimized:
            root.deiconify()
        root.mainloop()
    finally:
        kernel32.CloseHandle(show_event)
        kernel32.CloseHandle(mutex)


if __name__ == '__main__':
    main()
