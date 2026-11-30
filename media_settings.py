"""桌面音乐胶囊与同步歌词专属设置窗口（从 media_widget.py 拆分）。"""
import tkinter as tk
from tkinter import colorchooser, font as tkfont, ttk

from i18n import get_lang, opt_label, opt_value, t
from lyrics_widget import LYRICS_LINE_OPTIONS, LYRICS_MODES
from ui_helpers import attach_hover_preview, usable_fonts


def open_media_settings(widget, media_defaults, media_styles, sanitize_fn):
    """打开音乐胶囊与同步歌词专属设置窗口（修改实时生效，附带歌词实时预览区）。"""
    if widget.dialog and widget.dialog.winfo_exists():
        widget.dialog.lift()
        return
    w = tk.Toplevel(widget.root)
    widget.dialog = w
    w.title(t('media_dlg_title'))
    ui = max(1.0, getattr(widget.widgets, 'ui_scale', 1.0))
    base_w = 560 if get_lang() == 'en' else 520
    w.geometry(f'{round(base_w * ui)}x{min(round(820 * ui), w.winfo_screenheight() - 60)}')
    w.minsize(500 if get_lang() == 'en' else 470, 680)
    pane = ttk.Frame(w, padding=16)
    pane.pack(fill='both', expand=True)
    ttk.Label(pane, text=t('media_dlg_hdr'),
              font=('Microsoft YaHei UI', 12)).pack(anchor='w', pady=(0, 8))

    box = ttk.Frame(pane)
    box.pack(fill='x')
    vars_ = widget._dlg_vars = {}
    preview_overrides = {}
    preview_canvas = None

    option_canonicals = {
        'style': tuple(media_styles),
        'lyrics_mode': tuple(LYRICS_MODES),
        'lyrics_lines': tuple(LYRICS_LINE_OPTIONS),
    }

    def draw_lyrics_preview():
        if preview_canvas is None or not preview_canvas.winfo_exists():
            return
        p = {**widget.prefs, **preview_overrides}
        c = preview_canvas
        cw = max(240, c.winfo_width())
        ch = max(84, c.winfo_height())
        c.delete('all')

        cur = getattr(widget.lyrics, '_last_cur', '') or t('media_preview_cur')
        nxt = getattr(widget.lyrics, '_last_nxt', '') or t('media_preview_nxt')
        two_lines = p.get('lyrics_lines') == '双行'
        family = p.get('lyrics_font') or 'Microsoft YaHei UI'
        bold = bool(p.get('lyrics_bold', True))
        fg = p.get('lyrics_color') or p.get('fg') or '#F8FAFC'
        next_fg = p.get('lyrics_next_color') or '#CBD5E1'

        size = max(14, min(42, int(p.get('lyrics_size', 22))))
        sub_size = max(11, round(size * 0.72))
        weight = 'bold' if bold else 'normal'

        # 超出预览框尺寸时按比例自适应缩小，保证完整居中不裁切
        max_w, max_h = cw - 24, ch - 16
        for _ in range(2):
            mf = tkfont.Font(family=family, size=size, weight=weight)
            sf = tkfont.Font(family=family, size=sub_size)
            tw = max(mf.measure(cur), sf.measure(nxt) if two_lines else 0)
            th = mf.metrics('linespace') + (sf.metrics('linespace') + 4 if two_lines else 0)
            if tw <= max_w and th <= max_h:
                break
            scale = min(max_w / max(1, tw), max_h / max(1, th)) * 0.94
            size = max(10, int(size * scale))
            sub_size = max(8, int(sub_size * scale))
        else:
            mf = tkfont.Font(family=family, size=size, weight=weight)
            sf = tkfont.Font(family=family, size=sub_size)

        mh = mf.metrics('linespace')
        sh = sf.metrics('linespace') if two_lines else 0
        total_h = mh + (sh + 4 if two_lines else 0)
        y0 = (ch - total_h) / 2

        def draw_outlined(y, text, fnt, fill):
            for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1), (1, 1)):
                c.create_text(cw / 2 + dx, y + dy, text=text, font=fnt, fill='#0b0f19', anchor='n')
            c.create_text(cw / 2, y, text=text, font=fnt, fill=fill, anchor='n')

        draw_outlined(y0, cur, mf, fg)
        if two_lines:
            draw_outlined(y0 + mh + 4, nxt, sf, next_fg)

    def apply(*_args):
        for k, var in vars_.items():
            if k == 'locked':
                widget.locked = bool(var.get())
                widget._start_anim(1.0 if widget.locked or widget._hover else 0.0)
            elif k in option_canonicals:
                widget.prefs[k] = opt_value(var.get(), option_canonicals[k])
            else:
                widget.prefs[k] = var.get()
        widget.prefs = sanitize_fn(widget.prefs)
        widget._sync_audio_monitor()
        widget._render()
        widget.relayout(on_desktop=True)
        widget.lyrics.refresh_now()
        draw_lyrics_preview()
        widget.widgets.queue_save()

    def bind_lyrics_preview_combo(cb, key):
        def on_prev(val):
            preview_overrides[key] = opt_value(val, option_canonicals[key]) if key in option_canonicals else val
            draw_lyrics_preview()

        def on_rest():
            preview_overrides.pop(key, None)
            draw_lyrics_preview()

        def on_comm():
            preview_overrides.pop(key, None)
            apply()

        def get_cur():
            cur = widget.prefs.get(key)
            return opt_label(cur) if key in option_canonicals else cur

        attach_hover_preview(w, cb, get_cur, on_prev, on_rest, on_comm)

    lbl_w = 22 if get_lang() == 'en' else 15

    def row(label):
        f = ttk.Frame(box)
        f.pack(fill='x', pady=3)
        ttk.Label(f, text=label, width=lbl_w).pack(side='left')
        return f

    for key, label_key, lo, hi in (
        ('scale', 'media_scale', 80, 220),
        ('opacity', 'media_opacity', 35, 100),
        ('radius', 'media_radius', 4, 32),
        ('pause_hide', 'media_pause_hide', 0, 60),
    ):
        var = vars_[key] = tk.IntVar(value=widget.prefs[key])
        tk.Scale(row(t(label_key)), from_=lo, to=hi, orient='horizontal', variable=var,
                 command=apply, showvalue=True, length=240).pack(side='left', fill='x', expand=True)

    style_var = vars_['style'] = tk.StringVar(value=opt_label(widget.prefs['style']))
    cb = ttk.Combobox(row(t('media_style')), textvariable=style_var,
                      values=[opt_label(v) for v in media_styles],
                      state='readonly', width=22)
    cb.pack(side='left')
    cb.bind('<<ComboboxSelected>>', apply)

    def pick_color(key, title):
        color = colorchooser.askcolor(widget.prefs[key], parent=w, title=title)[1]
        if color:
            widget.prefs[key] = color
            apply()

    colors = row(t('media_colors'))
    ttk.Button(colors, text=t('media_bg'), command=lambda: pick_color('bg', t('media_pick_bg'))).pack(side='left', padx=3)
    ttk.Button(colors, text=t('media_fg'), command=lambda: pick_color('fg', t('media_pick_fg'))).pack(side='left', padx=3)
    ttk.Button(colors, text=t('media_accent'), command=lambda: pick_color('accent', t('media_pick_accent'))).pack(side='left', padx=3)

    ttk.Separator(box, orient='horizontal').pack(fill='x', pady=8)

    l_checks = ttk.Frame(box)
    l_checks.pack(fill='x', pady=2)
    lyr_en = vars_['lyrics_enabled'] = tk.BooleanVar(value=widget.prefs['lyrics_enabled'])
    ttk.Checkbutton(l_checks, text=t('media_lyr_en'), variable=lyr_en, command=apply).pack(side='left', padx=(0, 14))
    lock_var = vars_['locked'] = tk.BooleanVar(value=widget.locked)
    ttk.Checkbutton(l_checks, text=t('media_locked'), variable=lock_var, command=apply).pack(side='left')

    a_checks = ttk.Frame(box)
    a_checks.pack(fill='x', pady=(2, 4))
    audio_var = vars_['audio_assist'] = tk.BooleanVar(value=widget.prefs['audio_assist'])
    ttk.Checkbutton(
        a_checks,
        text=t('media_audio_assist'),
        variable=audio_var,
        command=apply,
    ).pack(side='left')

    font_list = usable_fonts(
        ('Microsoft YaHei UI', 'Segoe UI', 'Bahnschrift', 'SimHei', 'KaiTi', 'FangSong', 'Consolas', 'Arial')
    )
    for key, label_key, values in (
        ('lyrics_mode', 'media_lyr_mode', list(LYRICS_MODES)),
        ('lyrics_lines', 'media_lyr_lines', list(LYRICS_LINE_OPTIONS)),
        ('lyrics_font', 'media_lyr_font', font_list),
    ):
        is_opt = key in option_canonicals
        disp_vals = [opt_label(v) for v in values] if is_opt else values
        init_val = opt_label(widget.prefs[key]) if is_opt else widget.prefs[key]
        var = vars_[key] = tk.StringVar(value=init_val)
        cbox = ttk.Combobox(row(t(label_key)), textvariable=var, values=disp_vals, state='readonly', width=22)
        cbox.pack(side='left')
        if key in ('lyrics_lines', 'lyrics_font'):
            bind_lyrics_preview_combo(cbox, key)
        else:
            cbox.bind('<<ComboboxSelected>>', apply)

    lstyle = row(t('media_lyr_text'))
    ttk.Button(lstyle, text=t('media_lyr_cur_col'), command=lambda: pick_color('lyrics_color', t('media_pick_lyr_cur'))).pack(side='left', padx=3)
    ttk.Button(lstyle, text=t('media_lyr_nxt_col'), command=lambda: pick_color('lyrics_next_color', t('media_pick_lyr_nxt'))).pack(side='left', padx=3)
    lbold = vars_['lyrics_bold'] = tk.BooleanVar(value=widget.prefs['lyrics_bold'])
    ttk.Checkbutton(lstyle, text=t('media_lyr_bold'), variable=lbold, command=apply).pack(side='left', padx=(8, 0))

    lsize = vars_['lyrics_size'] = tk.IntVar(value=widget.prefs['lyrics_size'])
    tk.Scale(row(t('media_lyr_size')), from_=14, to=42, orient='horizontal', variable=lsize,
             command=apply, showvalue=True, length=240).pack(side='left', fill='x', expand=True)

    loff = vars_['lyrics_offset'] = tk.DoubleVar(value=widget.prefs['lyrics_offset'])
    tk.Scale(row(t('media_lyr_offset')), from_=-3.0, to=3.0, resolution=0.2, orient='horizontal',
             variable=loff, command=apply, showvalue=True, length=240).pack(side='left', fill='x', expand=True)

    # 歌词实时预览区
    preview_canvas = tk.Canvas(pane, bg='#334155', highlightthickness=0, height=round(92 * ui))
    preview_canvas.pack(fill='both', expand=True, pady=(8, 4))
    preview_canvas.bind('<Configure>', lambda _e: draw_lyrics_preview())
    w.after(20, draw_lyrics_preview)

    ttk.Label(pane, text=t('media_hint'),
              foreground='#64748B').pack(anchor='w', pady=(4, 8))

    btns = ttk.Frame(pane)
    btns.pack(fill='x')

    def reset_defaults():
        widget.prefs = media_defaults.copy()
        for k, var in vars_.items():
            if k in widget.prefs:
                var.set(opt_label(widget.prefs[k]) if k in option_canonicals else widget.prefs[k])
        apply()

    ttk.Button(btns, text=t('btn_reset_default'), command=reset_defaults).pack(side='left')
    ttk.Button(btns, text=t('media_open_main'), command=widget.on_settings).pack(side='left', padx=8)
    ttk.Button(btns, text=t('btn_done'), command=w.destroy).pack(side='right')
