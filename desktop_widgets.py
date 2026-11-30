"""桌面挂件总控：透明时钟 + 当地天气，并调度主题按钮、右侧启动栏与系统监控。

只依赖标准库；“按壁纸亮度配色”需要可选依赖 Pillow。
"""
from concurrent.futures import Future, ThreadPoolExecutor
import ctypes
from ctypes import wintypes
import re
from threading import Thread
import time
import tkinter as tk
from tkinter import colorchooser, ttk

from clock_extras import (DATE_ADDON_OPTIONS, DATE_FORMAT_PRESETS, DEFAULT_DATE_FORMAT,
                          date_format_label, date_format_value, format_clock_text, format_date_text)
from clock_face import ClockFace
from countdown_widget import CountdownWidget
from desktop_windows import find_desktop_windows, input_idle_seconds
from display_geometry import bounds, list_monitors
from i18n import get_lang, opt_label, opt_value, t
from launcher_bar import LauncherBar
from local_weather import refresh as refresh_weather, CACHE_SECONDS
from media_widget import MediaWidget
from preferences import save_config
from sys_monitor import SystemMonitor
from theme_button import ThemeButton
from theme_schedule import compute_idle_dim_alpha
from ui_helpers import attach_hover_preview, usable_fonts
from wallpaper_clock import sample
from widget_layout import AnchorRegistry, capture_anchor, resolve_anchor, retarget_anchor_to_rect
from win32 import (user32, dwmapi, RECT, GetWindowLongPtr, class_name, cursor_pos, toplevel_hwnd,
                   add_exstyle, set_click_through, is_own_window, key_down, place_on_desktop,
                   GWL_STYLE, WS_CAPTION, DWMWA_EXTENDED_FRAME_BOUNDS, HWND_BOTTOM,
                   SW_SHOWNOACTIVATE, SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE,
                   WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW, SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN,
                   SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN, VK_LBUTTON, VK_RBUTTON, VK_MBUTTON)

KEY_COLOR = '#010203'          # 透明色键
TICK_MS = 60                   # 60ms 轻量调度，确保屏幕左右边缘呼出灵敏跟手
THEME_CHECK_SECONDS = 30       # 系统强调色 / 深浅色的检查间隔
SNAP = 18                      # 拖动时钟时吸附到边缘的距离
SNAP_CENTER = 22               # 吸附到水平居中的距离
DRAG_THRESHOLD = 5             # 位移超过此值才视为拖动，避免单击/双击误触发吸附
DEFAULT_POSITION = [40, 70]


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def resolve_on_desktop(foreground, fg_class, prev_on_desktop=False):
    """根据当前前景窗口判断桌面挂件是否应置于桌面之上。

    - 前景为桌面（WorkerW / Progman）：返回 True；
    - 前景为任务栏或空句柄：沿用上一帧状态，避免软件最大化时点任务栏把时钟/音乐顶到最上层，
      也避免在桌面上点任务栏时挂件沉到壁纸下方；
    - 前景为普通软件窗口：返回 False，挂件沉底。
    """
    if fg_class in ('WorkerW', 'Progman'):
        return True
    if not foreground or fg_class in ('Shell_TrayWnd', 'Shell_SecondaryTrayWnd'):
        return bool(prev_on_desktop)
    return False


def resolve_external_app_active(foreground, fg_class, own_window=False, prev_external=False, cursor_on_desktop=False):
    """判断当前是否正在操作外部软件或半屏/全屏游戏（用于防误触锁定桌面背景挂件）。

    - 前景为桌面或 Blanket 自身的设置窗口：返回 False（允许正常交互）；
    - 前景为任务栏或关闭/最小化窗口后的空句柄：若鼠标正位于桌面区域则立即解锁返回 False，否则沿用上一帧；
    - 前景为任何外部程序/窗口化游戏：返回 True（桌面挂件启用鼠标穿透保护）。
    """
    if own_window or fg_class in ('WorkerW', 'Progman'):
        return False
    if not foreground or fg_class in ('Shell_TrayWnd', 'Shell_SecondaryTrayWnd'):
        if cursor_on_desktop:
            return False
        return bool(prev_external)
    return True


SHELL_CLASSES = ('Progman', 'WorkerW', 'Shell_TrayWnd', 'Shell_SecondaryTrayWnd')
STYLE_DEFAULTS = dict(size=52, date_size=18, font='Segoe UI', color='#FFFFFF', background='#18202D',
                      shape='透明', layout='上下排列', bold=False, date=True, seconds=False,
                      hour12=False, date_format=DEFAULT_DATE_FORMAT, date_addon='无',
                      follow=False, opacity=100, padding=20)
STYLE_RANGES = [('size', 16, 160), ('date_size', 10, 60), ('opacity', 30, 100), ('padding', 5, 60)]


class Widgets:
    def __init__(self, app):
        self.app = app
        self.root = app.root
        self.cfg = app.cfg.setdefault('widgets', {})
        self.face = ClockFace()
        self.accent = '#89B4FA'
        self.ui_scale = max(1, self.root.winfo_fpixels('1i') / 96)
        self.clock_on = tk.BooleanVar(value=self.cfg.get('clock', True))
        self.style = self._load_style()
        self.adaptive = tk.BooleanVar(value=self.cfg.get('adaptive', False))
        self.palette = None
        self.palettes = self._load_palettes()
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.sampling = None
        self.sample_again = False
        self.offset = None
        self._drag_origin = None
        self._dragging = False
        self.save_timer = None
        self.hint_timer = None
        self.control_vars = {}
        self.settings_window = None
        self.preview = None
        self._preview_overrides = {}
        self._last_alpha = None
        self._idle_dimmed = False
        self._font_choices = None

        # 天气
        self.weather_on = tk.BooleanVar(value=self.cfg.get('weather_enabled', True))
        cached = self.cfg.get('weather_cache')
        valid = isinstance(cached, dict) and isinstance(cached.get('line'), str) \
            and _is_number(cached.get('updated'))
        self.weather = cached if valid else {}
        self.weather_status = 'weather_waiting'
        self.weather_job = None
        self.weather_due = 0
        self.weather_tip = None

        # 时钟窗口
        self.clock = tk.Toplevel(self.root)
        self.clock.withdraw()
        self.clock.overrideredirect(True)
        self.clock.configure(bg=KEY_COLOR)
        self.clock.wm_attributes('-transparentcolor', KEY_COLOR)
        self.clock_label = tk.Canvas(self.clock, bg=KEY_COLOR, highlightthickness=0)
        self.clock_label.pack()
        bind = self.clock_label.bind
        bind('<Enter>', self.show_weather_tip)
        bind('<Leave>', self.hide_weather_tip)
        bind('<ButtonPress-1>', self.drag_start)
        bind('<B1-Motion>', self.drag)
        bind('<ButtonRelease-1>', lambda e: self.finish_drag())
        bind('<Double-Button-1>', lambda e: None if self.guard_active else self.app.toggle_theme())
        bind('<Button-3>', lambda e: None if self.guard_active else self.settings())
        bind('<MouseWheel>', self.wheel)
        bind('<Button-2>', lambda e: None if self.guard_active else self.adjust('seconds', not self.style['seconds']))
        self.clock_hwnd = toplevel_hwnd(self.clock)
        add_exstyle(self.clock_hwnd, WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
        self.draw_clock()

        # 其他挂件与统一锚点管理
        self.anchors = AnchorRegistry()
        self.theme_button = ThemeButton(self.root, self.cfg.get('theme_btn', {}), self.ui_scale,
                                        on_toggle=self.app.toggle_theme, on_settings=self.settings,
                                        on_save=self.save)
        self.bar = LauncherBar(self, self.cfg)
        self.monitor = SystemMonitor(self, bounds)
        self.media = MediaWidget(self, self.cfg.get('media', {}), on_save=self.save, on_settings=self.settings)
        self.countdown = CountdownWidget(self, self.cfg.get('countdown', {}), on_save=self.save)
        self.anchors.register(self._relayout_clock)
        self.anchors.register(lambda: self.theme_button.place() if self.theme_button.visible() else None)
        self.anchors.register(self.media.relayout)
        self.anchors.register(self.countdown.relayout)
        self.last_theme = 0
        self.last_clock = ''
        self._was_on_desktop = False
        self._external_active = False
        self._clock_passthrough = False
        self.last_position_check = 0
        self.root.after(TICK_MS, self.tick)

    # ------------------------------------------------------------ 配置
    def _load_style(self):
        style = STYLE_DEFAULTS.copy()
        saved = self.cfg.get('appearance', {})
        if isinstance(saved, dict):
            for k, v in saved.items():
                if k in STYLE_DEFAULTS and type(v) is type(STYLE_DEFAULTS[k]):
                    style[k] = v
        for k, lo, hi in STYLE_RANGES:
            style[k] = max(lo, min(hi, style[k]))
        for k in ('color', 'background'):
            try:
                self.root.winfo_rgb(style[k])
            except tk.TclError:
                style[k] = STYLE_DEFAULTS[k]
        # 过滤 Windows 竖排专用字体（@ 开头）及已知排版异常字体
        if isinstance(style.get('font'), str):
            if style['font'].startswith('@'):
                style['font'] = style['font'].lstrip('@') or STYLE_DEFAULTS['font']
            if '汉仪中黑' in style['font']:
                style['font'] = STYLE_DEFAULTS['font']
        return style

    def _load_palettes(self):
        palettes = {'dark': ['#F8FAFC', '#64748B'], 'light': ['#18202D', '#525866']}
        supplied = self.cfg.get('wallpaper_palettes', {})
        for mode in palettes:
            pair = supplied.get(mode) if isinstance(supplied, dict) else None
            if isinstance(pair, list) and len(pair) == 2 and \
                    all(isinstance(c, str) and re.fullmatch(r'#[0-9a-fA-F]{6}', c) for c in pair):
                palettes[mode] = pair
        return palettes

    @property
    def busy(self):
        return bool(self.bar.busy or getattr(self.countdown, 'menu_open', False))

    @property
    def guard_active(self):
        """是否处于游戏 / 窗口防误触锁定态（实时校验当前前台句柄，避免从其他软件切回桌面时首击被 60ms 缓存吞掉）。"""
        focus_var = getattr(self.app, 'focus_guard_var', None)
        enabled = bool(focus_var.get()) if focus_var is not None else True
        if not enabled or not self._external_active:
            return False
        fg = user32.GetForegroundWindow()
        if fg and class_name(fg) in ('Progman', 'WorkerW'):
            self._external_active = False
            return False
        return True

    @property
    def timer_end(self):
        return self.countdown.end_at

    def start_countdown(self, minutes, label='专注'):
        self.countdown.start(minutes, label)
        self.bar.refresh_countdown_ui()

    def cancel_countdown(self):
        self.countdown.cancel()
        self.bar.refresh_countdown_ui()

    def current_countdown_text(self, now=None):
        return self.countdown.current_text(now)

    def hide_all(self):
        """退出时立即隐藏全部挂件和弹窗，做到点击即消失。"""
        self.hide_weather_tip()
        self.media.close()
        self.bar.close()
        for win in (self.clock, self.theme_button.win, self.bar.win, self.bar.style_dialog,
                    self.monitor.win, self.media.win, self.media.lyrics.win, self.media.dialog,
                    self.countdown.win, self.countdown.dialog, self.settings_window, self.monitor.dialog):
            if win is not None:
                try:
                    win.withdraw()
                except tk.TclError:
                    pass

    def save(self):
        if self.save_timer:
            self.root.after_cancel(self.save_timer)
            self.save_timer = None
        self.cfg['weather_enabled'] = self.weather_on.get()
        if self.weather:
            self.cfg['weather_cache'] = {k: self.weather[k] for k in
                                         ('line', 'updated', 'place', 'source', 'station', 'point')
                                         if k in self.weather}
        self.cfg.update(groups=self.bar.groups, notes=self.bar.notes, deskkit_path=self.bar.deskkit_path,
                        bar_style=self.bar.style, files_tab=self.bar.files_tab,
                        bar_sections=self.bar.section_visible, bar_collapsed=self.bar.collapsed,
                        clock=self.clock_on.get(), bar=self.bar.enabled.get(),
                        appearance=self.style, adaptive=self.adaptive.get(), recent=self.bar.recent,
                        wallpaper_palettes=self.palettes, theme_btn=self.theme_button.config(),
                        media=self.media.config(), countdown=self.countdown.config())
        save_config(self.app.cfg)

    def queue_save(self):
        if self.save_timer:
            self.root.after_cancel(self.save_timer)
        self.save_timer = self.root.after(400, self.save)

    # ------------------------------------------------------------ 时钟外观
    def wheel(self, event):
        if self.guard_active or not event.delta:
            return
        direction = 1 if event.delta > 0 else -1
        if event.state & 4:       # Ctrl + 滚轮调字号
            self.adjust('size', max(16, min(160, self.style['size'] + direction * 2)))
            return 'break'
        if event.state & 1:       # Shift + 滚轮调不透明度（防止裸滚轮误触）
            self.adjust('opacity', max(30, min(100, self.style['opacity'] + direction * 5)))
            return 'break'

    def adjust(self, key, value):
        self.style[key] = value
        if self.settings_window and self.settings_window.winfo_exists() and key in self.control_vars:
            self.control_vars[key].set(value)
        self.redraw()
        label = {'opacity': t('adj_opacity', val=value), 'size': t('adj_size', val=value),
                 'seconds': t('adj_sec_on') if value else t('adj_sec_off')}[key]
        self.clock_label.create_text(4, 2, anchor='nw', text=label, fill='orange', tags='hint')
        if self.hint_timer:
            self.root.after_cancel(self.hint_timer)
        self.hint_timer = self.root.after(750, lambda: self.clock_label.delete('hint'))
        self.queue_save()

    def redraw(self):
        self.draw_clock()
        if self.preview and self.preview.winfo_exists():
            self.draw_clock(self.preview)

    def draw_clock(self, canvas=None, style_override=None):
        weather = ''
        if self.weather_on.get():
            weather = self.weather.get('line') or \
                (t('weather_unavail') if self.weather_status == 'weather_failed' else t('weather_fetching'))
            city = self.weather.get('place')
            if city and city not in ('系统定位', '网络定位', 'System Location', 'IP Location'):
                weather = f'{city} · {weather}'
            if self.weather and (self.weather_status == 'weather_failed'
                                 or not (0 <= time.time() - self.weather['updated'] <= 1800)):
                weather += t('weather_cached_suffix')
        palette = self.palettes.get(self.palette) if self.adaptive.get() else None
        is_preview = canvas is not None and canvas is self.preview
        if style_override is not None:
            style = style_override
        elif is_preview and self._preview_overrides:
            style = {**self.style, **self._preview_overrides}
        else:
            style = self.style
        max_size = None
        if is_preview:
            parent = getattr(self, 'preview_viewport', None)
            if parent and parent.winfo_exists():
                pw = max(260, parent.winfo_width() - 16)
                ph = max(110, parent.winfo_height() - 16)
                max_size = (pw, ph)
        self.face.draw(canvas or self.clock_label, style, self.accent, palette, weather, max_size=max_size)
        if canvas is None:
            alpha = self._effective_clock_alpha()
            if alpha != self._last_alpha:
                self._last_alpha = alpha
                self.clock.attributes('-alpha', alpha)

    def _effective_clock_alpha(self):
        idle_cfg = self.app.cfg.get('idle_dim') if hasattr(self.app, 'cfg') else None
        if self._idle_dimmed and isinstance(idle_cfg, dict) and idle_cfg.get('enabled'):
            dim_pct = max(15, min(80, int(idle_cfg.get('opacity', 35))))
            return min(self.style['opacity'], dim_pct) / 100.0
        return self.style['opacity'] / 100.0

    def apply_idle_dim(self, idle_cfg, idle_seconds):
        """根据电脑闲置时间同步压暗或恢复桌面时钟与系统监控的透明度。"""
        alpha, dimmed = compute_idle_dim_alpha(idle_cfg, idle_seconds, self.style['opacity'])
        self._idle_dimmed = dimmed
        if alpha != self._last_alpha:
            self._last_alpha = alpha
            try:
                self.clock.attributes('-alpha', alpha)
            except tk.TclError:
                pass
        if dimmed and isinstance(idle_cfg, dict):
            mon_alpha = max(1, int(self.monitor.cfg.get('alpha', 100)))
            dim_pct = max(15, min(80, int(idle_cfg.get('opacity', 35))))
            self.monitor.set_idle_dim(min(1.0, dim_pct / mon_alpha))
        else:
            self.monitor.set_idle_dim(1.0)

    def move_widgets_to_monitor(self, target_rect):
        """把时钟、音乐胶囊、同步歌词、倒计时与贴边主题按钮一键迁移到指定屏幕工作区。"""
        l, t, r, b = (int(v) for v in target_rect)
        # 1. 时钟
        cw, ch = max(1, self.clock.winfo_reqwidth()), max(1, self.clock.winfo_reqheight())
        c_pos, c_anchor = retarget_anchor_to_rect(self.cfg.get('anchor'), self._saved_position(), cw, ch, target_rect, margin=0)
        self.cfg['position'] = c_pos
        self.cfg['anchor'] = c_anchor

        # 2. 音乐胶囊 & 独立歌词
        mw, mh = self.media._current_width(), self.media._card_h()
        self.media.pos, self.media.anchor = retarget_anchor_to_rect(
            self.media.anchor, self.media.pos, mw, mh, target_rect, margin=8,
        )
        lw, lh = self.media.lyrics._last_size
        self.media.lyrics.pos, self.media.lyrics.anchor = retarget_anchor_to_rect(
            self.media.lyrics.anchor, self.media.lyrics.pos, max(220, lw), max(40, lh), target_rect, margin=8,
        )

        # 3. 番茄钟 / 倒计时
        dw, dh = self.countdown._last_size
        self.countdown.pos, self.countdown.anchor = retarget_anchor_to_rect(
            self.countdown.anchor, self.countdown.pos, max(120, dw), max(40, dh), target_rect, margin=8,
        )

        # 4. 贴边主题按钮（贴在目标屏幕右边缘）
        tb = self.theme_button
        btn_y = max(t + 8, min(int(tb.cur_y), b - tb.size - 8))
        tb.pos = [max(l, r - 6), btn_y]
        tb.cur_x = float(tb.pos[0])
        tb.target_x = float(tb.pos[0])
        tb.cur_y = float(btn_y)
        if tb.visible():
            tb.place()

        # 5. 系统监控（按原屏幕纵坐标比例迁移，并贴到目标屏幕左/右边缘）
        mon = getattr(self, 'monitor', None)
        if mon is not None:
            mw, mh = mon._window_size()
            old_pos = mon.cfg.get('position', [l + 5, t + 20])
            mapped_pos, _ = retarget_anchor_to_rect(None, old_pos, mw, mh, target_rect, margin=0)
            edge_x = l + 5 if mon.cfg.get('edge') == '左' else max(l + 5, r - mw - 5)
            my = max(t, min(int(mapped_pos[1]), max(t, b - mh)))
            mon._pos = [edge_x, my]
            mon.cfg['position'] = [edge_x, my]
            if mon.visible:
                mon.place(edge_x, my)

        self.anchors.relayout_all()
        self.save()

    # ------------------------------------------------------------ 壁纸取色
    def sample_wallpaper(self):
        if not self.adaptive.get():
            self.palette = None
            self.draw_clock()
            return
        if self.sampling:
            self.sample_again = True
            return
        x, y = self._saved_position()
        w, h = self.clock.winfo_reqwidth(), self.clock.winfo_reqheight()
        l, t, vw, vh = [user32.GetSystemMetrics(i) for i in
                        (SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN)]
        self.sampling = self.worker.submit(sample, (x, y, w, h), bounds(x + w // 2, y + h // 2),
                                           (l, t, l + vw, t + vh))
        self.root.after(80, self.finish_sample)

    def finish_sample(self):
        if not self.sampling.done():
            self.root.after(80, self.finish_sample)
            return
        try:
            self.palette = self.sampling.result() if self.adaptive.get() else None
        except Exception:
            self.palette = None
        self.sampling = None
        self.redraw()
        if self.sample_again:
            self.sample_again = False
            self.sample_wallpaper()

    # ------------------------------------------------------------ 天气
    def hide_weather_tip(self, event=None):
        if self.weather_tip:
            self.weather_tip.destroy()
            self.weather_tip = None

    def show_weather_tip(self, event):
        self.hide_weather_tip()
        if self.guard_active or not self.weather_on.get():
            return
        details = t(self.weather_status)
        if self.weather:
            try:
                stamp = time.strftime('%m-%d %H:%M', time.localtime(self.weather['updated']))
            except (OSError, OverflowError, ValueError, TypeError):
                stamp = t('weather_unknown_time')
            place_val = self.weather.get('place', '')
            if place_val in ('系统定位', 'System Location'):
                place_val = t('loc_system')
            elif place_val in ('网络定位', 'IP Location'):
                place_val = t('loc_network')
            place_part = f'{place_val} · ' if place_val else ''
            details = t('weather_tip_fmt', place_part=place_part, stamp=stamp, details=details)
        self.weather_tip = tk.Toplevel(self.clock)
        self.weather_tip.withdraw()
        self.weather_tip.overrideredirect(True)
        self.weather_tip.attributes('-topmost', True)
        source = self.weather.get('source')
        if source == '中国天气网':
            source = t('weather_source_cn')
        tip_text = f'{details} · {source}' if source else details
        tk.Label(self.weather_tip, text=tip_text, padx=5, pady=2).pack()
        self.weather_tip.update_idletasks()
        tw, th = self.weather_tip.winfo_reqwidth(), self.weather_tip.winfo_reqheight()
        l, top_y, r, b = bounds(event.x_root, event.y_root, work=True)
        tx = max(l, min(event.x_root + 15, r - tw - 4))
        ty = max(top_y, min(event.y_root + 20, b - th - 4))
        self.weather_tip.geometry(f'+{tx}+{ty}')
        self.weather_tip.deiconify()
        self.weather_tip.after(2200, self.hide_weather_tip)

    def update_weather(self, now):
        if self.weather_job and self.weather_job.done():
            try:
                result = self.weather_job.result()
                if self.weather_on.get():
                    self.weather = result
                    self.weather_status = 'weather_local'
                    self.save()
                # 与天气缓存有效期对齐：缓存过期时再去刷新，避免空跑
                updated = result.get('updated', 0)
                age = time.time() - updated if _is_number(updated) else CACHE_SECONDS
                delay = max(60, min(CACHE_SECONDS, CACHE_SECONDS - age))
            except Exception:
                self.weather_status = 'weather_failed'
                delay = 120
            self.weather_job = None
            self.weather_due = now + delay
            self.last_clock = ''
        if self.weather_on.get() and self.weather_job is None and now >= self.weather_due:
            self.weather_status = 'weather_updating'
            future = Future()
            self.weather_job = future
            previous = self.weather.copy()

            def fetch():
                try:
                    future.set_result(refresh_weather(previous))
                except Exception as error:
                    future.set_exception(error)

            Thread(target=fetch, name='weather', daemon=True).start()

    def toggle_weather(self):
        self.weather_due = 0
        self.last_clock = ''
        self.hide_weather_tip()
        self.save()

    # ------------------------------------------------------------ 设置窗口
    def settings(self):
        if self.settings_window and self.settings_window.winfo_exists():
            self.settings_window.lift()
            return
        w = tk.Toplevel(self.root)
        self.settings_window = w
        w.title(t('w_dlg_title'))
        en = (get_lang() == 'en')
        base_w = 670 if en else 610
        w.geometry(f'{round(base_w * self.ui_scale)}x{min(round(740 * self.ui_scale), w.winfo_screenheight() - 40)}')
        w.minsize(580 if en else 520, 560)
        toolbar = ttk.Frame(w)
        toolbar.pack(fill='x', padx=16, pady=(8, 0))
        ttk.Button(toolbar, text=t('w_btn_media'), command=self.media.open_settings).pack(side='left')
        ttk.Button(toolbar, text=t('w_btn_countdown'), command=self.countdown.open_settings).pack(side='left', padx=(8, 0))
        ttk.Button(toolbar, text=t('w_btn_monitor'), command=self.monitor.settings).pack(side='left', padx=(8, 0))
        ttk.Button(toolbar, text=t('w_btn_quit'), command=self.app.quit_app).pack(side='right')
        pane = ttk.Frame(w, padding=16)
        pane.pack(fill='both', expand=True)
        ttk.Label(pane, text=t('w_hdr'), font=('Microsoft YaHei UI', 14)).pack(anchor='w')
        box = ttk.Frame(pane)
        box.pack(fill='x', pady=8)
        variables = self.control_vars = {}
        option_canonicals = {
            'shape': ('透明', '矩形卡片', '圆角卡片', '圆形'),
            'layout': ('上下排列', '左右排列'),
            'date_addon': tuple(DATE_ADDON_OPTIONS),
        }

        def apply(*_args):
            for key, var in variables.items():
                val = var.get()
                if key == 'date_format':
                    self.style[key] = date_format_value(val)
                else:
                    self.style[key] = opt_value(val, option_canonicals[key]) if key in option_canonicals else val
            self.redraw()
            self.queue_save()

        lbl_w = 14 if en else 12

        def row(label):
            f = ttk.Frame(box)
            f.pack(fill='x', pady=3)
            ttk.Label(f, text=label, width=lbl_w).pack(side='left')
            return f

        for key, label_key, lo, hi in [('size', 'w_time_size', 16, 160), ('date_size', 'w_date_size', 10, 60),
                                       ('padding', 'w_padding', 5, 60), ('opacity', 'w_opacity', 30, 100)]:
            var = variables[key] = tk.IntVar(value=self.style[key])
            tk.Scale(row(t(label_key)), from_=lo, to=hi, orient='horizontal', variable=var, command=apply,
                     showvalue=True, length=340).pack(side='left', fill='x', expand=True)

        if self._font_choices is None:
            self._font_choices = usable_fonts(
                ('Bahnschrift', 'Segoe UI Variable Display', 'Segoe UI', 'Microsoft YaHei UI', 'Consolas', 'Arial')
            )

        def bind_preview_combo(cb, key):
            def on_prev(val):
                if key == 'date_format':
                    self._preview_overrides[key] = date_format_value(val)
                elif key in option_canonicals:
                    self._preview_overrides[key] = opt_value(val, option_canonicals[key])
                else:
                    self._preview_overrides[key] = val
                if self.preview and self.preview.winfo_exists():
                    self.draw_clock(self.preview)

            def on_rest():
                self._preview_overrides.pop(key, None)
                if self.preview and self.preview.winfo_exists():
                    self.draw_clock(self.preview)

            def on_comm():
                self._preview_overrides.pop(key, None)
                apply()

            def get_cur():
                cur = self.style.get(key)
                if key == 'date_format':
                    return date_format_label(cur)
                return opt_label(cur) if key in option_canonicals else cur

            attach_hover_preview(w, cb, get_cur, on_prev, on_rest, on_comm)

        for key, label_key, values in [('font', 'w_font', self._font_choices),
                                       ('shape', 'w_shape', list(option_canonicals['shape'])),
                                       ('layout', 'w_layout', list(option_canonicals['layout'])),
                                       ('date_addon', 'w_date_addon', list(DATE_ADDON_OPTIONS))]:
            is_opt = key in option_canonicals
            disp_vals = [opt_label(v) for v in values] if is_opt else values
            init_val = opt_label(self.style[key]) if is_opt else self.style[key]
            var = variables[key] = tk.StringVar(value=init_val)
            cb = ttk.Combobox(row(t(label_key)), textvariable=var, values=disp_vals, state='readonly', width=30)
            cb.pack(side='left')
            bind_preview_combo(cb, key)

        fmt_presets = [date_format_label(p) for p in DATE_FORMAT_PRESETS]
        fmt_var = variables['date_format'] = tk.StringVar(value=date_format_label(self.style['date_format']))
        fmt_cb = ttk.Combobox(row(t('w_date_fmt')), textvariable=fmt_var, values=fmt_presets, width=30)
        fmt_cb.pack(side='left')
        bind_preview_combo(fmt_cb, 'date_format')
        fmt_cb.bind('<Return>', apply)
        fmt_cb.bind('<FocusOut>', apply)
        w.bind('<Destroy>', lambda _e: self._preview_overrides.clear(), add='+')

        def choose(key):
            color = colorchooser.askcolor(self.style[key], parent=w, title=t('w_choose_color'))[1]
            if color:
                self.style[key] = color
                if key == 'color':
                    variables['follow'].set(False)
                apply()

        colors = row(t('w_colors'))
        ttk.Button(colors, text=t('w_text_color'), command=lambda: choose('color')).pack(side='left', padx=3)
        ttk.Button(colors, text=t('w_bg_color'), command=lambda: choose('background')).pack(side='left', padx=3)
        checks = ttk.Frame(box)
        checks.pack(fill='x', pady=7)
        for key, title_key in [('bold', 'w_bold'), ('date', 'w_show_date'), ('seconds', 'w_show_sec'),
                               ('hour12', 'w_hour12'), ('follow', 'w_follow_sys')]:
            var = variables[key] = tk.BooleanVar(value=self.style[key])
            ttk.Checkbutton(checks, text=t(title_key), variable=var, command=apply).pack(side='left', padx=(0, 6))

        def toggle_adaptive():
            self.sample_wallpaper()
            self.save()

        ttk.Checkbutton(box, text=t('w_adaptive'), variable=self.adaptive,
                        command=toggle_adaptive).pack(anchor='w')
        switches = ttk.Frame(pane)
        switches.pack(fill='x', pady=(4, 0))
        switch_items = [
            ('w_sw_weather', self.weather_on, self.toggle_weather),
            ('w_sw_clock', self.clock_on, self.save),
            ('w_sw_media', self.media.enabled, self.save),
            ('w_sw_bar', self.bar.enabled, self.save),
            ('w_sw_theme_btn', self.theme_button.always, self.save),
        ]
        for idx, (text_key, var, command) in enumerate(switch_items):
            ttk.Checkbutton(switches, text=t(text_key), variable=var, command=command).grid(
                row=idx // 3, column=idx % 3, sticky='w', padx=(0, 12), pady=1,
            )

        mon_state = {'items': list_monitors(work=True)}
        mon_row = ttk.Frame(pane)
        mon_row.pack(fill='x', pady=(8, 0))
        ttk.Label(mon_row, text=t('w_mon_row')).pack(side='left')
        mon_labels = [m['label'] for m in mon_state['items']]
        mon_var = tk.StringVar(value=mon_labels[0])

        def refresh_monitor_choices():
            fresh = list_monitors(work=True)
            mon_state['items'] = fresh
            labels = [m['label'] for m in fresh]
            mon_cb.configure(values=labels)
            if mon_var.get() not in labels:
                mon_var.set(labels[0])

        mon_cb = ttk.Combobox(
            mon_row, textvariable=mon_var, values=mon_labels,
            state='readonly', width=32 if en else 28, postcommand=refresh_monitor_choices,
        )
        mon_cb.pack(side='left', padx=(4, 8))

        def move_to_selected():
            refresh_monitor_choices()
            monitors = mon_state['items']
            idx = mon_cb.current()
            if idx < 0 or idx >= len(monitors):
                idx = 0
            self.move_widgets_to_monitor(monitors[idx]['rect'])

        ttk.Button(mon_row, text=t('w_mon_move'), command=move_to_selected).pack(side='left')

        ttk.Label(
            pane,
            text=t('w_footer_hint'),
            wraplength=round((base_w - 44) * self.ui_scale),
            justify='left',
        ).pack(anchor='w', pady=(6, 4))
        frame = ttk.Frame(pane)
        frame.pack(fill='both', expand=True)
        viewport = self.preview_viewport = tk.Canvas(frame, bg='#334155', highlightthickness=0, height=round(115 * self.ui_scale))
        viewport.pack(fill='both', expand=True)
        self.preview = tk.Canvas(viewport, bg='#334155', highlightthickness=0)
        preview_item = viewport.create_window(0, 0, window=self.preview, anchor='center')

        def center_preview(_e=None):
            if not viewport.winfo_exists() or not self.preview.winfo_exists():
                return
            vw = max(1, viewport.winfo_width())
            vh = max(1, viewport.winfo_height())
            viewport.coords(preview_item, vw / 2, vh / 2)
            self.draw_clock(self.preview)

        viewport.bind('<Configure>', center_preview)
        w.after(20, center_preview)
        ttk.Button(pane, text=t('btn_done_autosave'), command=w.destroy).pack(pady=(10, 0))

    # ------------------------------------------------------------ 时钟位置
    def _saved_position(self):
        pos = self.cfg.get('position')
        if isinstance(pos, list) and len(pos) == 2 and all(type(v) is int for v in pos):
            return pos
        return list(DEFAULT_POSITION)

    def place_clock(self, x, y, snap=False):
        width, height = self.clock.winfo_reqwidth(), self.clock.winfo_reqheight()
        # 用窗口中心点查询所在显示器，避免多屏向右拖动时被主屏右边界卡住
        l, t, r, b = bounds(x + width // 2, y + height // 2, work=True)
        x = max(l, min(x, r - width))
        y = max(t, min(y, b - height))
        if snap:
            if abs(x - l) < SNAP:
                x = l
            elif abs(x + width - r) < SNAP:
                x = max(l, r - width)
            elif abs(x + width // 2 - (l + r) // 2) < SNAP_CENTER:
                x = (l + r) // 2 - width // 2
            if abs(y - t) < SNAP:
                y = t
            elif abs(y + height - b) < SNAP:
                y = max(t, b - height)
        if (x, y) != (self.clock.winfo_x(), self.clock.winfo_y()):
            user32.SetWindowPos(self.clock_hwnd, None, x, y, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
        self.cfg['position'] = [x, y]

    def drag_start(self, e):
        if self.guard_active:
            return
        self._drag_origin = (e.x_root, e.y_root)
        self._dragging = False
        self.offset = (e.x_root - self.clock.winfo_x(), e.y_root - self.clock.winfo_y())

    def drag(self, e):
        if self.offset is None or self._drag_origin is None:
            return
        if not self._dragging:
            dx = abs(e.x_root - self._drag_origin[0])
            dy = abs(e.y_root - self._drag_origin[1])
            if dx + dy <= DRAG_THRESHOLD:
                return
            self._dragging = True
        self.place_clock(e.x_root - self.offset[0], e.y_root - self.offset[1])

    def finish_drag(self):
        was_dragging = self._dragging
        self.offset = None
        self._drag_origin = None
        self._dragging = False
        if not was_dragging:
            return
        self.place_clock(self.clock.winfo_x(), self.clock.winfo_y(), snap=True)
        pos = self._saved_position()
        self.cfg['anchor'] = capture_anchor(pos[0], pos[1], self.clock.winfo_reqwidth(), self.clock.winfo_reqheight())
        # 拖放松手后置于桌面与动态壁纸（如 Wallpaper Engine）正上方，切回普通软件时再由 tick 自动沉底
        place_on_desktop(self.clock_hwnd, pos[0], pos[1], on_desktop=True)
        self._was_on_desktop = True
        self.save()
        self.sample_wallpaper()

    def _relayout_clock(self):
        width, height = self.clock.winfo_reqwidth(), self.clock.winfo_reqheight()
        x, y = resolve_anchor(self.cfg.get('anchor'), self._saved_position(), width, height)
        self.cfg['position'] = [x, y]
        if self.clock.winfo_viewable():
            place_on_desktop(self.clock_hwnd, x, y, on_desktop=self._was_on_desktop)

    def _show_clock(self, on_desktop=False):
        width, height = self.clock.winfo_reqwidth(), self.clock.winfo_reqheight()
        x, y = resolve_anchor(self.cfg.get('anchor'), self._saved_position(), width, height)
        self.cfg['position'] = [x, y]
        self.clock.geometry(f'{x:+d}{y:+d}')
        place_on_desktop(self.clock_hwnd, x, y, on_desktop=on_desktop, show=True)

    def fullscreen_active(self, hwnd, name):
        if not hwnd or name in SHELL_CLASSES:
            return False
        # 带标题栏的普通最大化窗口不算全屏（避免在自动隐藏任务栏或无任务栏副屏上误判）
        if (GetWindowLongPtr(hwnd, GWL_STYLE) & WS_CAPTION) == WS_CAPTION:
            return False
        rect = RECT()
        # 优先取 DWM 真实可见边界，排除 7~8px 的隐形缩放阴影边框
        hr = dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS,
                                          ctypes.byref(rect), ctypes.sizeof(rect))
        if hr != 0 and not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return False
        l, t, r, b = bounds((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
        return rect.left <= l and rect.top <= t and rect.right >= r and rect.bottom >= b

    # ------------------------------------------------------------ 主题
    def theme(self):
        """同步壁纸配色、系统强调色与深浅色图标。"""
        self.sample_wallpaper()
        color = wintypes.DWORD()
        opaque = wintypes.BOOL()
        if dwmapi.DwmGetColorizationColor(ctypes.byref(color), ctypes.byref(opaque)) == 0:
            rgb = [(color.value >> shift) & 255 for shift in (16, 8, 0)]
            accent = '#' + ''.join(f'{max(120, c):02x}' for c in rgb)
            if accent != self.accent:
                self.accent = accent
                self.draw_clock()
                self.bar.recolor(accent)
        self.refresh_theme_button()

    def refresh_theme_button(self):
        dark = self.theme_button.refresh()
        self.bar.set_theme_label(dark)
        self.app.sync_theme(dark)

    def reset_refresh(self):
        """系统恢复或显示器变化后，触发下一帧立刻刷新主题、位置和时钟。"""
        self.last_theme = 0
        self.last_position_check = 0
        self.last_clock = ''
        self.anchors.relayout_all()

    # ------------------------------------------------------------ 主循环
    def tick(self):
        try:
            self._tick()
        finally:
            # 即使本轮出错也继续调度，避免一次异常让时钟和挂件全部停摆
            if not self.app._quitting:
                self.root.after(TICK_MS, self.tick)

    def _tick(self):
        blackout = getattr(self.app, 'blackout', None)
        if blackout is not None and blackout.active:
            blackout.ensure_top()
            return
        now = time.monotonic()
        p = cursor_pos()
        self.update_weather(now)
        if now - self.last_theme > THEME_CHECK_SECONDS:
            self.theme()
            self.last_theme = now
        text = (
            format_clock_text(seconds=bool(self.style['seconds']), hour12=bool(self.style['hour12']))
            + '|' + format_date_text(fmt=self.style['date_format'], addon=self.style['date_addon'])
        )
        if text != self.last_clock:
            self.redraw()
            self.last_clock = text

        idle_cfg = self.app.cfg.get('idle_dim') if hasattr(self.app, 'cfg') else None
        if isinstance(idle_cfg, dict) and idle_cfg.get('enabled'):
            self.apply_idle_dim(idle_cfg, input_idle_seconds())
        elif self._idle_dimmed:
            self.apply_idle_dim({'enabled': False}, 0.0)

        foreground = user32.GetForegroundWindow()
        name = class_name(foreground)
        on_desktop = resolve_on_desktop(foreground, name, self._was_on_desktop)
        own_win = False if on_desktop else is_own_window(foreground)
        cursor_on_desk = False
        if not foreground or name in ('Shell_TrayWnd', 'Shell_SecondaryTrayWnd'):
            hit_hwnd = user32.WindowFromPoint(p)
            shell_hwnd, lv_hwnd = find_desktop_windows()
            cursor_on_desk = bool(
                hit_hwnd and (hit_hwnd in (shell_hwnd, lv_hwnd) or class_name(hit_hwnd) in ('Progman', 'WorkerW'))
            )
            if cursor_on_desk:
                on_desktop = True
        self._external_active = resolve_external_app_active(
            foreground, name, own_window=own_win, prev_external=self._external_active,
            cursor_on_desktop=cursor_on_desk,
        )
        guard = self.guard_active
        mouse_buttons_held = any(key_down(vk) for vk in (VK_LBUTTON, VK_RBUTTON, VK_MBUTTON))
        # 按住鼠标拖拽桌面图标或框选期间，冻结挂件层级重排（restack），避免惊动 Explorer / Wallpaper Engine 拖拽会话
        restack = (not mouse_buttons_held) and ((on_desktop != self._was_on_desktop) or bool(user32.IsIconic(self.clock_hwnd)))
        if not mouse_buttons_held:
            self._was_on_desktop = on_desktop
        blocked = self.fullscreen_active(foreground, name)
        icons = self.app.desktop_icons_visible()
        # 桌面图标显示期间同样强制挂件保持鼠标穿透兜底，杜绝透明边框遮挡桌面图标拖拽
        passthrough = bool(guard or icons is not False)

        if passthrough != self._clock_passthrough:
            self._clock_passthrough = passthrough
            set_click_through(self.clock_hwnd, passthrough)
            if passthrough:
                self.hide_weather_tip()

        # 时钟：仅在图标隐藏、且没有全屏程序时显示；退回桌面或 Win+D 时自动拉回桌面之上
        visible = bool(self.clock.winfo_viewable())
        if self.clock_on.get() and icons is False and not blocked:
            if not visible:
                self._show_clock(on_desktop=on_desktop)
                set_click_through(self.clock_hwnd, passthrough)
            elif restack and self.offset is None:
                place_on_desktop(self.clock_hwnd, on_desktop=on_desktop, show=True)
            elif self.offset is None and not mouse_buttons_held and now - self.last_position_check > 1:
                # 显示器布局变化后把时钟拉回可见区域；拖动或按住鼠标期间绝不干预
                self.place_clock(self.clock.winfo_x(), self.clock.winfo_y())
                self.last_position_check = now
        elif visible:
            self.clock.withdraw()

        theme_edge = self.theme_button.tick(now, p, blocked, icons, guard=guard)
        monitor = bounds(p.x, p.y)
        monitor_edge = self.monitor.tick(
            now, p.x, p.y, monitor, blocked, self.bar.enabled.get(),
            suppress_edge=theme_edge or mouse_buttons_held, foreground=foreground, guard=guard,
        )
        self.media.tick(now, blocked, icons, on_desktop=on_desktop, force_restack=restack, guard=passthrough)
        cd_done, cd_text, cd_msg = self.countdown.tick(now, blocked, on_desktop=on_desktop, force_restack=restack, guard=guard)
        if cd_done:
            try:
                lbl = self.countdown.display_label()
                self.app.tray.notify(t('cd_notify_title', label=lbl), cd_msg or t('cd_notify_body'))
            except Exception:
                pass
            self.bar.refresh_countdown_ui()
        elif self.countdown.active and cd_text:
            self.bar.refresh_countdown_ui(cd_text)
        bar_opened = self.bar.tick(
            now, p, monitor, blocked, monitor_edge, theme_edge, mouse_held=mouse_buttons_held,
        )
        if bar_opened and not mouse_buttons_held:
            self.theme_button.raise_()
