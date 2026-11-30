"""双语切换（简体中文 / English）与老版本 config.json 兼容性测试。"""
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import unittest
from unittest import mock

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

import audio_monitor
import clock_extras
import countdown_widget
import display_geometry
import hotkeys
import i18n
import local_weather
import lyrics_widget
import media_widget
import preferences
import sys_monitor
import tray_icon


class TestI18nCoreAndCompatibility(unittest.TestCase):
    def tearDown(self):
        i18n.set_lang('zh')

    def test_dictionary_keys_and_placeholders_match(self):
        zh = i18n.TRANSLATIONS['zh']
        en = i18n.TRANSLATIONS['en']
        self.assertEqual(set(zh.keys()), set(en.keys()))
        ph_re = re.compile(r'\{([a-zA-Z0-9_]+)\}')
        for key in zh:
            self.assertTrue(zh[key], f'zh[{key}] is empty')
            self.assertTrue(en[key], f'en[{key}] is empty')
            self.assertEqual(
                sorted(ph_re.findall(zh[key])),
                sorted(ph_re.findall(en[key])),
                f'Placeholder mismatch for key: {key}',
            )

    def test_language_normalization_and_config_backward_compat(self):
        self.assertEqual(i18n.normalize_lang(None), 'zh')
        self.assertEqual(i18n.normalize_lang(True), 'zh')
        self.assertEqual(i18n.normalize_lang('fr'), 'zh')
        self.assertEqual(i18n.normalize_lang('简体中文'), 'zh')
        self.assertEqual(i18n.normalize_lang('zh-CN'), 'zh')
        self.assertEqual(i18n.normalize_lang('en'), 'en')
        self.assertEqual(i18n.normalize_lang('English'), 'en')
        self.assertEqual(i18n.normalize_lang('en-US'), 'en')

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, 'config.json')
            # 老版本无 language 字段，且包含所有中文枚举值
            legacy = {
                'auto': False,
                'zone': 'top',
                'delay': '20',
                'widgets': {
                    'appearance': {'shape': '透明', 'layout': '上下排列', 'date_addon': '无'},
                    'monitor': {'edge': '左', 'shape': '透明'},
                    'media': {'style': '极简透明', 'lyrics_mode': '独立拖动', 'lyrics_lines': '双行'},
                    'countdown': {'style': '极简透明'},
                },
            }
            Path(cfg_path).write_text(json.dumps(legacy, ensure_ascii=False), encoding='utf-8')
            with mock.patch.object(preferences, 'APP_DIR', tmp), \
                 mock.patch.object(preferences, 'CONFIG_PATH', cfg_path):
                loaded = preferences.load_config()
                self.assertEqual(loaded['language'], 'zh')

                loaded['language'] = 'en'
                preferences.save_config(loaded)
                reloaded = preferences.load_config()
                self.assertEqual(reloaded['language'], 'en')
                self.assertEqual(reloaded['widgets']['appearance']['shape'], '透明')

                # 非法语言字段自动回退 'zh'
                Path(cfg_path).write_text(json.dumps({'language': 123}), encoding='utf-8')
                self.assertEqual(preferences.load_config()['language'], 'zh')

    def test_option_roundtrip_mapping(self):
        groups = [
            ('透明', '矩形卡片', '圆角卡片', '圆形'),
            ('上下排列', '左右排列'),
            clock_extras.DATE_ADDON_OPTIONS,
            sys_monitor.VALID_EDGES,
            sys_monitor.VALID_SHAPES,
            media_widget.MEDIA_STYLES,
            lyrics_widget.LYRICS_MODES,
            lyrics_widget.LYRICS_LINE_OPTIONS,
            countdown_widget.STYLES,
        ]
        for valid in groups:
            for canonical in valid:
                en_disp = i18n.opt_label(canonical, 'en')
                self.assertTrue(en_disp)
                self.assertEqual(i18n.opt_value(en_disp, valid), canonical)
                self.assertEqual(i18n.opt_value(canonical, valid), canonical)
                self.assertEqual(i18n.opt_label(canonical, 'zh'), canonical)

    def test_english_mode_core_modules(self):
        from datetime import date, datetime

        i18n.set_lang('en')
        self.assertEqual(clock_extras.lunar_date_text(date(2026, 2, 17)), 'Lunar 1/1')
        self.assertIn('Sagittarius', clock_extras.zodiac_text(date(2026, 11, 24)))
        self.assertTrue(clock_extras.solar_term_text(date(2026, 11, 24)).isascii())
        # Legacy Chinese date presets render cleanly in English without stray CJK
        dt = datetime(2026, 11, 29, 10, 0, 0)
        en_date_default = clock_extras.format_date_text(dt, fmt='MM月dd日  EEEE', addon='无')
        self.assertEqual(en_date_default, '11-29  Sunday')
        self.assertEqual(clock_extras.format_date_text(dt, fmt='yyyy/MM/dd  EEE', addon='无'), '2026/11/29  Sun')
        self.assertEqual(clock_extras.date_format_label('MM月dd日  EEEE', 'en'), 'MM-dd  dddd')
        self.assertEqual(clock_extras.date_format_value('MM-dd  dddd'), 'MM月dd日  EEEE')
        self.assertEqual(clock_extras.date_format_value('dd/MM/yyyy'), 'dd/MM/yyyy')

        self.assertEqual(local_weather.conditions(0), 'Clear')
        self.assertEqual(local_weather.conditions(95), 'Thunderstorm')
        # Open-Meteo cache refreshes when language changes
        import time
        om_cache = {'line': '晴  18°', 'source': 'Open-Meteo', 'lang': 'zh', 'updated': time.time()}
        with mock.patch.object(local_weather, 'domestic_weather', side_effect=ValueError('no')), \
             mock.patch.object(local_weather, 'global_weather', return_value={'line': 'Clear  18°', 'source': 'Open-Meteo', 'lang': 'en', 'updated': time.time()}) as glb:
            res = local_weather.refresh(om_cache)
            glb.assert_called_once()
            self.assertEqual(res['line'], 'Clear  18°')

        monitors = display_geometry.list_monitors(work=True)
        self.assertTrue(monitors[0]['label'].startswith('Display 1 (Primary'))

        self.assertEqual(hotkeys.hotkey_label('icons'), 'Toggle Desktop Icons')

        idle = {'active': False, 'playing': False, 'title': '', 'artist': '', 'key': None}
        st = audio_monitor.merge_media_and_audio_state(idle, audio_active=True, audio_assist=True)
        self.assertEqual(st['title'], 'System Audio Playing')
        with mock.patch.object(lyrics_widget, '_fetch_netease_lyrics') as ne, \
             mock.patch.object(lyrics_widget, '_fetch_lrclib_lyrics') as lr:
            self.assertEqual(lyrics_widget.fetch_synced_lyrics(st['title'], st['artist']), [])
            ne.assert_not_called()
            lr.assert_not_called()

        self.assertEqual(countdown_widget.sanitize_quotes([]), list(countdown_widget.DEFAULT_FINISH_QUOTES_EN))
        # Untouched saved Chinese defaults adapt to English; custom quotes are preserved
        self.assertEqual(
            countdown_widget.sanitize_quotes(list(countdown_widget.DEFAULT_FINISH_QUOTES)),
            list(countdown_widget.DEFAULT_FINISH_QUOTES_EN),
        )
        self.assertEqual(countdown_widget.sanitize_quotes(['Custom note']), ['Custom note'])

        # SystemMonitor Sampler.read() in English mode
        sampler = sys_monitor.Sampler()
        readings = sampler.read({'cpu': True, 'memory': True, 'temp': False, 'net': False, 'ping': False}, 1.0)
        self.assertIn('RAM', readings['memory'])

    def test_tray_menu_bilingual(self):
        for lang_code, expected_open, expected_quit in (
            ('zh', '打开设置', '退出程序'),
            ('en', 'Open Settings', 'Quit Blanket'),
        ):
            i18n.set_lang(lang_code)
            appended = []
            tray = tray_icon.TrayIcon(100, lambda: None, lambda: None, lambda: None)
            tray._proc_ref = object()
            with mock.patch.object(tray_icon.user32, 'CreatePopupMenu', return_value=500), \
                 mock.patch.object(tray_icon.user32, 'AppendMenuW', side_effect=lambda m, f, cmd, txt: appended.append((f, cmd, txt)) or 1), \
                 mock.patch.object(tray_icon.user32, 'SetForegroundWindow', return_value=1), \
                 mock.patch.object(tray_icon.user32, 'TrackPopupMenu', return_value=0), \
                 mock.patch.object(tray_icon.user32, 'PostMessageW', return_value=1), \
                 mock.patch.object(tray_icon.user32, 'DestroyMenu', return_value=1):
                tray._show_menu()
            labels = [txt for _f, _cmd, txt in appended if txt]
            self.assertIn(expected_open, labels)
            self.assertIn(expected_quit, labels)

    def test_real_tk_live_language_switch_and_dialogs(self):
        if os.environ.get('CI') or os.environ.get('GITHUB_ACTIONS'):
            self.skipTest('云端无交互式桌面环境跳过真实 Tk 窗口渲染测试')

        import tkinter as tk
        import hide_desktop_icons as hdi

        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f'当前环境无法初始化 Tk 窗口：{exc}')
        root.withdraw()

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = os.path.join(tmp, 'config.json')
            # 写入一份包含中文枚举值的旧版 config.json（无 language 字段）
            Path(cfg_path).write_text(json.dumps({
                'auto': True,
                'zone': 'top',
                'delay': '10',
                'widgets': {
                    'appearance': {'shape': '透明', 'layout': '上下排列', 'date_addon': '无'},
                    'monitor': {'edge': '左', 'shape': '透明'},
                    'media': {'style': '极简透明', 'lyrics_mode': '独立拖动', 'lyrics_lines': '双行', 'enabled': False},
                    'countdown': {'style': '极简透明'},
                },
            }, ensure_ascii=False), encoding='utf-8')

            app = None
            try:
                with mock.patch.object(preferences, 'APP_DIR', tmp), \
                     mock.patch.object(preferences, 'CONFIG_PATH', cfg_path), \
                     mock.patch.object(hdi, 'repair_autostart', return_value=False), \
                     mock.patch.object(hdi, 'autostart_enabled', return_value=False), \
                     mock.patch.object(hdi, 'icons_visible', return_value=True), \
                     mock.patch.object(tray_icon.TrayIcon, 'install', lambda self, hk=None: None), \
                     mock.patch.object(tray_icon.TrayIcon, 'update_tip', lambda self: None), \
                     mock.patch.object(tray_icon.TrayIcon, 'destroy', lambda self: None), \
                     mock.patch.object(hdi.wtsapi32, 'WTSRegisterSessionNotification', return_value=1), \
                     mock.patch.object(hdi.wtsapi32, 'WTSUnRegisterSessionNotification', return_value=1):
                    app = hdi.App(root)
                    self.assertEqual(app.cfg['language'], 'zh')
                    self.assertEqual(list(app.lang_combo.cget('values')), ['简体中文', 'English'])
                    self.assertEqual(app.btn_widgets.cget('text'), '组件设置')

                    # 切换到 English
                    app.lang_var.set('English')
                    app._on_language_changed()
                    self.assertEqual(app.cfg['language'], 'en')
                    self.assertEqual(i18n.get_lang(), 'en')
                    self.assertEqual(app.btn.cget('text'), 'Hide Icons Now')
                    self.assertEqual(app.chk_focus_guard.cget('text'), 'Game / Window Focus Guard')
                    self.assertEqual(app.btn_widgets.cget('text'), 'Widgets')
                    self.assertEqual(app.btn_hide.cget('text'), 'Hide to Tray')
                    self.assertEqual(app.btn_quit.cget('text'), 'Quit')

                    # 确认配置已持久化为 language='en' 且老中文枚举值保持兼容
                    saved = json.loads(Path(cfg_path).read_text(encoding='utf-8'))
                    self.assertEqual(saved['language'], 'en')

                    # 验证各子设置窗口在英文模式下正常打开，且下拉框显示英文、提交仍还原为中文枚举
                    app.open_automation()
                    self.assertEqual(app.automation_dialog.title(), 'Automation & Global Hotkeys')

                    def find_combos(node):
                        out = []
                        for ch in node.winfo_children():
                            if ch.winfo_class() == 'TCombobox':
                                out.append(ch)
                            out.extend(find_combos(ch))
                        return out

                    app.widgets.settings()
                    self.assertEqual(app.widgets.settings_window.title(), 'Clock & Desktop Appearance')
                    self.assertEqual(app.widgets.control_vars['shape'].get(), 'Transparent')
                    w_combos = find_combos(app.widgets.settings_window)
                    shape_cb = next(c for c in w_combos if 'Circle' in list(c.cget('values')))
                    shape_cb.set('Circle')
                    shape_cb.event_generate('<<ComboboxSelected>>')
                    root.update()
                    self.assertEqual(app.widgets.style['shape'], '圆形')

                    app.widgets.monitor.settings()
                    self.assertEqual(app.widgets.monitor.dialog.title(), 'System Monitor Appearance')
                    self.assertEqual(app.widgets.monitor.controls['edge'].get(), 'Left')
                    m_combos = find_combos(app.widgets.monitor.dialog)
                    edge_cb = next(c for c in m_combos if 'Right' in list(c.cget('values')))
                    edge_cb.set('Right')
                    edge_cb.event_generate('<<ComboboxSelected>>')
                    root.update()
                    self.assertEqual(app.widgets.monitor.cfg['edge'], '右')

                    app.widgets.media.open_settings()
                    self.assertEqual(app.widgets.media.dialog.title(), 'Media Pill & Lyrics Settings')
                    self.assertEqual(app.widgets.media._dlg_vars['lyrics_lines'].get(), 'Two Lines')
                    med_combos = find_combos(app.widgets.media.dialog)
                    lines_cb = next(c for c in med_combos if 'Single Line' in list(c.cget('values')))
                    lines_cb.set('Single Line')
                    lines_cb.event_generate('<<ComboboxSelected>>')
                    root.update()
                    self.assertEqual(app.widgets.media.prefs['lyrics_lines'], '单行')

                    app.widgets.countdown.open_settings()
                    self.assertEqual(app.widgets.countdown.dialog.title(), 'Pomodoro Appearance & Quotes')
                    cd_combos = find_combos(app.widgets.countdown.dialog)
                    cd_cb = next(c for c in cd_combos if 'Rounded Card' in list(c.cget('values')))
                    cd_cb.set('Rounded Card')
                    cd_cb.event_generate('<<ComboboxSelected>>')
                    root.update()
                    self.assertEqual(app.widgets.countdown.prefs['style'], '圆角卡片')

                    app.widgets.bar.open_style_settings()
                    self.assertEqual(app.widgets.bar.style_dialog.title(), 'Launcher Bar Style & Sections')

                    # 验证天气悬浮提示在英文模式下不崩溃且能正常翻译来源与定位标签
                    app.widgets.weather = {
                        'line': 'Clear  20°',
                        'place': '系统定位',
                        'source': '中国天气网',
                        'updated': time.time(),
                    }
                    app.widgets.weather_status = 'weather_local'
                    app.widgets.show_weather_tip(type('E', (), {'x_root': 100, 'y_root': 100})())
                    self.assertIsNotNone(app.widgets.weather_tip)
                    tip_text = app.widgets.weather_tip.winfo_children()[0].cget('text')
                    self.assertIn('System Location', tip_text)
                    self.assertIn('Weather.com.cn', tip_text)
                    app.widgets.hide_weather_tip()

                    # 验证进行中的默认倒计时标签 & 预设结束语在语言切换时实时切换
                    app.widgets.start_countdown(25, '专注')
                    self.assertIn('Focus', app.widgets.current_countdown_text())
                    self.assertEqual(app.widgets.countdown.quotes, list(countdown_widget.DEFAULT_FINISH_QUOTES_EN))

                    # 验证文件列表在英文下不截断 [Downloads] / [Desktop]
                    app.widgets.bar.fresh_files = [{
                        'name': 'quarterly_report_final.pdf',
                        'path': r'C:\Temp\quarterly_report_final.pdf',
                        'mtime': 1.0,
                        'source': 'Downloads',
                        'icon': '📕',
                    }]
                    app.widgets.bar.files_tab = 'fresh'
                    app.widgets.bar.collapsed['files'] = False
                    app.widgets.bar.render()
                    file_btns = [
                        w.cget('text') for row in app.widgets.bar.files_box.winfo_children()
                        for w in row.winfo_children() if hasattr(w, 'cget')
                    ]
                    self.assertTrue(any('[Downloads]' in txt for txt in file_btns))

                    # 验证英文模式下各设置窗实际布局不产生水平/垂直裁切溢出
                    for dlg_name, dlg in (
                        ('WidgetsSettings', app.widgets.settings_window),
                        ('MonitorSettings', app.widgets.monitor.dialog),
                        ('MediaSettings', app.widgets.media.dialog),
                        ('CountdownSettings', app.widgets.countdown.dialog),
                        ('BarStyle', app.widgets.bar.style_dialog),
                    ):
                        dlg.update_idletasks()
                        dlg.update()
                        self.assertLessEqual(
                            dlg.winfo_reqwidth(), dlg.winfo_width() + 2,
                            f'{dlg_name} horizontal overflow: req={dlg.winfo_reqwidth()} > actual={dlg.winfo_width()}',
                        )
                        self.assertLessEqual(
                            dlg.winfo_reqheight(), dlg.winfo_height() + 2,
                            f'{dlg_name} vertical overflow: req={dlg.winfo_reqheight()} > actual={dlg.winfo_height()}',
                        )

                    # 切回简体中文时，所有已打开的弹窗也会同步刷新回中文
                    app.lang_var.set('简体中文')
                    app._on_language_changed()
                    self.assertEqual(app.cfg['language'], 'zh')
                    self.assertEqual(app.btn_widgets.cget('text'), '组件设置')
                    self.assertEqual(app.automation_dialog.title(), '自动护眼与全局快捷键')
                    self.assertEqual(app.widgets.settings_window.title(), '时钟与桌面外观')
                    self.assertIn('专注', app.widgets.current_countdown_text())
                    self.assertEqual(app.widgets.countdown.quotes, list(countdown_widget.DEFAULT_FINISH_QUOTES))
            finally:
                if app is not None:
                    app._quitting = True
                    try:
                        app.widgets.hide_all()
                        app.widgets.monitor.cancel_save()
                        app.widgets.worker.shutdown(wait=False, cancel_futures=True)
                    except Exception:
                        pass
                try:
                    root.destroy()
                except Exception:
                    pass


if __name__ == '__main__':
    unittest.main()
