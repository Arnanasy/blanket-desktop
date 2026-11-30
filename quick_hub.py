"""右侧快捷中枢核心能力：最新文件自动速取、一键复制文件到剪贴板、随手便签清洗、倒计时格式化、屏幕常亮/息屏与本地工具箱联动。"""
import ctypes
from ctypes import wintypes
import json
import math
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import time
from urllib.request import urlopen
import webbrowser
import winreg

from win32 import (user32, kernel32, shell32, ole32, WM_SYSCOMMAND, SC_MONITORPOWER,
                   SMTO_ABORTIFHUNG, ES_CONTINUOUS, ES_SYSTEM_REQUIRED, ES_DISPLAY_REQUIRED,
                   CF_UNICODETEXT, CF_HDROP, DROPEFFECT_COPY, GMEM_MOVEABLE,
                   COINIT_APARTMENTTHREADED, S_OK, S_FALSE, RPC_E_CHANGED_MODE,
                   FOLDERID_Recent, known_folder_path, ShellLinkResolver)

_SHELL_FOLDERS_KEY = r'Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders'
_DOWNLOADS_GUID = '{374DE290-123F-4565-9164-39C4925E467B}'
_FILE_ATTR_HIDDEN = 0x2
_FILE_ATTR_SYSTEM = 0x4

_SKIP_NAMES = {'desktop.ini', 'thumbs.db'}
_SKIP_EXTS = {'.lnk', '.url', '.tmp', '.crdownload', '.part', '.opdownload', '.download'}

_EXT_ICONS = {
    '.png': '🖼️', '.jpg': '🖼️', '.jpeg': '🖼️', '.webp': '🖼️', '.gif': '🖼️', '.heic': '🖼️', '.bmp': '🖼️', '.svg': '🖼️',
    '.mp4': '🎬', '.mkv': '🎬', '.mov': '🎬', '.avi': '🎬', '.flv': '🎬', '.webm': '🎬',
    '.mp3': '🎵', '.wav': '🎵', '.flac': '🎵', '.m4a': '🎵', '.ogg': '🎵',
    '.pdf': '📕', '.doc': '📘', '.docx': '📘', '.xls': '📗', '.xlsx': '📗', '.csv': '📗', '.ppt': '📙', '.pptx': '📙',
    '.zip': '📦', '.rar': '📦', '.7z': '📦', '.tar': '📦', '.gz': '📦',
    '.exe': '💿', '.msi': '💿',
    '.txt': '📝', '.md': '📝', '.json': '📝',
}

MAX_NOTES = 10
MAX_NOTE_LEN = 200


def _user_folder(reg_name, fallback_sub):
    """读取当前用户的真实系统文件夹路径（兼容用户将桌面/下载迁移到 D 盘的场景）。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _SHELL_FOLDERS_KEY) as key:
            raw, _ = winreg.QueryValueEx(key, reg_name)
        if isinstance(raw, str) and raw.strip():
            expanded = Path(os.path.expandvars(raw.strip()))
            if expanded.is_dir():
                return expanded
    except OSError:
        pass
    fb = Path.home() / fallback_sub
    return fb if fb.is_dir() else None


def default_watch_dirs():
    """返回 [(来源标签, Path), ...]，默认扫描下载与桌面文件夹。"""
    from i18n import t
    pairs = []
    seen = set()
    for label, reg_name, sub in (
        (t('dir_downloads'), _DOWNLOADS_GUID, 'Downloads'),
        (t('dir_desktop'), 'Desktop', 'Desktop'),
    ):
        p = _user_folder(reg_name, sub)
        if p is not None:
            norm = os.path.normcase(str(p.resolve()))
            if norm not in seen:
                seen.add(norm)
                pairs.append((label, p))
    return pairs


def file_icon(name):
    return _EXT_ICONS.get(Path(name).suffix.lower(), '📄')


def _is_clean_file_entry(name, st):
    """过滤隐藏/系统文件、Office 锁文件、快捷方式与未下完临时文件。"""
    low = name.lower()
    if not name or name.startswith(('.', '~$')) or low in _SKIP_NAMES:
        return False
    if os.path.splitext(low)[1] in _SKIP_EXTS:
        return False
    attrs = getattr(st, 'st_file_attributes', 0)
    if attrs & (_FILE_ATTR_HIDDEN | _FILE_ATTR_SYSTEM):
        return False
    return True


def scan_recent_files(limit=5, dir_pairs=None):
    """极速扫描指定目录顶层最新产生的文件（自动过滤隐藏文件、Office 锁文件、快捷方式与未下完临时文件）。"""
    if dir_pairs is None:
        dir_pairs = default_watch_dirs()
    candidates = []
    seen_paths = set()

    for source, folder in dir_pairs:
        p_dir = Path(folder)
        if not p_dir.is_dir():
            continue
        try:
            with os.scandir(p_dir) as it:
                for entry in it:
                    name = entry.name
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if not _is_clean_file_entry(name, st):
                        continue
                    norm = os.path.normcase(entry.path)
                    if norm in seen_paths:
                        continue
                    seen_paths.add(norm)
                    candidates.append({
                        'name': name,
                        'path': entry.path,
                        'mtime': st.st_mtime,
                        'source': source,
                        'icon': file_icon(name),
                    })
        except OSError:
            continue

    candidates.sort(key=lambda item: item['mtime'], reverse=True)
    return candidates[:max(1, int(limit))]


def default_recent_dir():
    """返回 Windows 系统「最近使用的项目 (Recent)」文件夹路径。"""
    raw = known_folder_path(FOLDERID_Recent)
    if raw:
        p = Path(raw)
        if p.is_dir():
            return p
    appdata = os.environ.get('APPDATA', '').strip()
    if appdata:
        p = Path(appdata) / 'Microsoft' / 'Windows' / 'Recent'
        if p.is_dir():
            return p
    fb = Path.home() / 'AppData' / 'Roaming' / 'Microsoft' / 'Windows' / 'Recent'
    return fb if fb.is_dir() else None


def _source_label_for_path(target_path, watch_map):
    """为最近打开文件生成简短来源标签（优先匹配桌面/下载中文名，否则取所在文件夹名）。"""
    parent = Path(target_path).parent
    try:
        norm_parent = os.path.normcase(str(parent.resolve()))
    except OSError:
        norm_parent = os.path.normcase(str(parent))
    if norm_parent in watch_map:
        return watch_map[norm_parent]
    return parent.name or str(parent).rstrip('\\/')


def _is_local_drive_mounted(target_path, drive_mask):
    """通过内存级 GetLogicalDrives 位掩码判断盘符是否在线，避免 stat 已拔出 U 盘/脱机映射盘造成主线程卡顿。"""
    if not drive_mask:
        return True
    drive, _ = os.path.splitdrive(target_path)
    if len(drive) == 2 and drive[1] == ':' and drive[0].isalpha():
        bit = 1 << (ord(drive[0].upper()) - ord('A'))
        return bool(drive_mask & bit)
    return True


def scan_opened_recent_files(limit=5, recent_dir=None, resolver=None, max_probe=80):
    """扫描 Windows 系统级最近打开的真实文件（从 Recent 目录按时间倒序按需解析 .lnk，自动过滤文件夹与失效路径）。"""
    limit = max(1, int(limit))
    if recent_dir is None:
        recent_dir = default_recent_dir()
    if recent_dir is None:
        return []
    r_dir = Path(recent_dir)
    if not r_dir.is_dir():
        return []

    lnk_entries = []
    try:
        with os.scandir(r_dir) as it:
            for entry in it:
                if not entry.name.lower().endswith('.lnk'):
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                lnk_entries.append((st.st_mtime, entry.path))
    except OSError:
        return []

    if not lnk_entries:
        return []
    lnk_entries.sort(key=lambda item: item[0], reverse=True)
    probe_entries = lnk_entries[:max(int(max_probe), limit * 12)]

    watch_map = {}
    for label, folder in default_watch_dirs():
        try:
            watch_map[os.path.normcase(str(Path(folder).resolve()))] = label
        except OSError:
            pass

    results = []
    seen_paths = set()
    drive_mask = kernel32.GetLogicalDrives()

    def _collect(resolve_fn):
        for opened_mtime, lnk_path in probe_entries:
            raw_target = resolve_fn(lnk_path)
            if not raw_target:
                continue
            target = os.path.expandvars(str(raw_target).strip())
            if not target:
                continue
            # 跳过网络 UNC 共享路径与未挂载盘符（如已拔出的 U 盘/脱机映射盘），避免阻塞界面
            if target.startswith('\\\\') and not target.startswith('\\\\?\\'):
                continue
            if not _is_local_drive_mounted(target, drive_mask):
                continue
            try:
                st = os.stat(target)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            name = os.path.basename(target)
            if not _is_clean_file_entry(name, st):
                continue
            norm = os.path.normcase(os.path.abspath(target))
            if norm in seen_paths:
                continue
            seen_paths.add(norm)
            results.append({
                'name': name,
                'path': os.path.abspath(target),
                'mtime': opened_mtime,
                'source': _source_label_for_path(target, watch_map),
                'icon': file_icon(name),
            })
            if len(results) >= limit:
                break

    if resolver is not None:
        _collect(resolver)
    else:
        with ShellLinkResolver() as com_resolver:
            _collect(com_resolver.resolve)
    return results


def reveal_in_explorer(path_str):
    """在资源管理器中打开并高亮选中目标文件（使用 Shell PIDL 原生接口，兼容含英文逗号等特殊字符的文件名）。"""
    p = Path(path_str)
    if not p.exists():
        return False
    resolved = str(p.resolve())
    hr_init = ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
    try:
        pidl = shell32.ILCreateFromPathW(resolved)
        if pidl:
            try:
                if shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0) == S_OK:
                    return True
            finally:
                shell32.ILFree(pidl)
    finally:
        if hr_init in (S_OK, S_FALSE):
            ole32.CoUninitialize()
    creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    subprocess.Popen(f'explorer.exe /select,"{resolved}"', creationflags=creationflags)
    return True


class _DROPFILES(ctypes.Structure):
    _fields_ = [
        ('pFiles', wintypes.DWORD),
        ('pt', wintypes.POINT),
        ('fNC', wintypes.BOOL),
        ('fWide', wintypes.BOOL),
    ]


def build_cf_hdrop_bytes(path_str):
    """构造 Windows 标准 CF_HDROP 剪贴板内存载荷（UTF-16LE 双空结尾）。"""
    resolved = str(Path(path_str).resolve())
    header = _DROPFILES()
    header.pFiles = ctypes.sizeof(_DROPFILES)
    header.fWide = True
    # 单个 UTF-16LE 路径以 \x00\x00 结尾，文件列表再以额外 \x00\x00 结束
    path_bytes = resolved.encode('utf-16-le') + b'\x00\x00\x00\x00'
    return bytes(header) + path_bytes


def build_file_clipboard_payloads(path_str):
    """构造与 Windows 资源管理器 Ctrl+C 完全对齐的多格式文件剪贴板载荷字典。

    同时提供：
    - CF_HDROP：供微信/QQ/飞书、Chrome/Edge/Firefox 网页 paste 事件直接粘贴上传任意文件；
    - Preferred DropEffect (DROPEFFECT_COPY=1)：供校验复制/剪切意图的目标程序识别；
    - FileNameW / FileName：供 Cherry Studio、豆包桌面版、Cursor 等基于 Electron 的桌面 AI 软件读取。
    """
    resolved = str(Path(path_str).resolve())
    extra = [
        ('Preferred DropEffect', struct.pack('<I', DROPEFFECT_COPY)),
        ('FileNameW', resolved.encode('utf-16-le') + b'\x00\x00'),
    ]
    if sys.platform == 'win32':
        try:
            ansi = resolved.encode('mbcs')
            if ansi.decode('mbcs') == resolved:
                extra.append(('FileName', ansi + b'\x00'))
        except (UnicodeError, LookupError):
            pass
    return build_cf_hdrop_bytes(resolved), extra


def _alloc_global_bytes(payload):
    """分配 GMEM_MOVEABLE 全局内存并拷入字节载荷，失败返回 None。"""
    h_global = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(payload))
    if not h_global:
        return None
    ptr = kernel32.GlobalLock(h_global)
    if not ptr:
        kernel32.GlobalFree(h_global)
        return None
    ctypes.memmove(ptr, payload, len(payload))
    kernel32.GlobalUnlock(h_global)
    return h_global


def _open_clipboard_with_retry(owner_hwnd=None):
    for _ in range(3):
        if user32.OpenClipboard(owner_hwnd):
            return True
        time.sleep(0.01)
    return False


def copy_file_to_clipboard(path_str, owner_hwnd=None):
    """将本地文件本体写入系统剪贴板（对齐资源管理器多格式，兼容聊天软件、浏览器网页与桌面 AI 软件）。"""
    p = Path(path_str)
    if not p.is_file():
        return False
    hdrop_bytes, extra_formats = build_file_clipboard_payloads(p)
    h_hdrop = _alloc_global_bytes(hdrop_bytes)
    if not h_hdrop:
        return False

    if not _open_clipboard_with_retry(owner_hwnd):
        kernel32.GlobalFree(h_hdrop)
        return False

    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(CF_HDROP, h_hdrop):
            kernel32.GlobalFree(h_hdrop)
            return False
        # SetClipboardData 成功后 h_hdrop 所有权归属系统剪贴板；继续补充 Shell 扩展格式以兼容桌面 AI 客户端
        for fmt_name, fmt_bytes in extra_formats:
            fmt_id = user32.RegisterClipboardFormatW(fmt_name)
            if not fmt_id:
                continue
            h_ext = _alloc_global_bytes(fmt_bytes)
            if not h_ext:
                continue
            if not user32.SetClipboardData(fmt_id, h_ext):
                kernel32.GlobalFree(h_ext)
        return True
    finally:
        user32.CloseClipboard()


def copy_path_to_clipboard(path_str, owner_hwnd=None):
    """将文件完整路径纯文本写入剪贴板（用于传统网页上传弹窗底部直接粘贴路径秒开）。"""
    p = Path(path_str)
    if not p.exists():
        return False
    text_bytes = str(p.resolve()).encode('utf-16-le') + b'\x00\x00'
    h_text = _alloc_global_bytes(text_bytes)
    if not h_text:
        return False
    if not _open_clipboard_with_retry(owner_hwnd):
        kernel32.GlobalFree(h_text)
        return False
    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(CF_UNICODETEXT, h_text):
            kernel32.GlobalFree(h_text)
            return False
        return True
    finally:
        user32.CloseClipboard()


def clean_note_text(raw, limit=MAX_NOTE_LEN):
    """安全清洗单条便签文本（先截断防超长卡顿，剔除控制字符并折叠换行为空格）。"""
    if not isinstance(raw, str):
        return ''
    limit = max(1, int(limit))
    head = raw[:max(limit * 4, 800)]
    safe = ''.join(' ' if (ord(ch) < 32 or ord(ch) == 127) else ch for ch in head)
    return ' '.join(safe.split())[:limit]


def sanitize_notes(raw):
    """清洗随手便签列表，过滤损坏项并限制条数与字数。"""
    if not isinstance(raw, list):
        return []
    cleaned = []
    for item in raw:
        if isinstance(item, dict):
            raw_txt = item.get('text')
            txt = clean_note_text(raw_txt if isinstance(raw_txt, str) else '')
            if txt:
                cleaned.append({'text': txt, 'done': bool(item.get('done', False))})
        elif isinstance(item, str):
            txt = clean_note_text(item)
            if txt:
                cleaned.append({'text': txt, 'done': False})
        if len(cleaned) >= MAX_NOTES:
            break
    return cleaned


def format_countdown(remaining_seconds, label='倒计时'):
    """将剩余秒数格式化为桌面时钟附属展示文本（如 '⏳ 倒计时 24:59'）。"""
    if remaining_seconds is None or remaining_seconds <= 0:
        return ''
    total = max(1, int(math.ceil(float(remaining_seconds))))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    time_str = f'{h}:{m:02d}:{s:02d}' if h > 0 else f'{m:02d}:{s:02d}'
    prefix = f'⏳ {label} ' if label else '⏳ '
    return prefix + time_str


class KeepAwake:
    """基于 SetThreadExecutionState 的零权限屏幕常亮控制（退出自动释放）。"""

    def __init__(self):
        self.active = False

    def set_enabled(self, enable):
        enable = bool(enable)
        flags = (ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED) if enable else ES_CONTINUOUS
        if kernel32.SetThreadExecutionState(flags):
            self.active = enable
        return self.active

    def toggle(self):
        return self.set_enabled(not self.active)

    def release(self):
        if self.active:
            kernel32.SetThreadExecutionState(ES_CONTINUOUS)
            self.active = False


def turn_off_monitors(owner_hwnd=None):
    """向单个窗口投递关闭显示器电源消息（严禁用 HWND_BROADCAST，避免多窗口排队重触发导致黑屏回不来或唤醒后持续闪烁）。"""
    if owner_hwnd and user32.IsWindow(owner_hwnd):
        return bool(user32.PostMessageW(owner_hwnd, WM_SYSCOMMAND, SC_MONITORPOWER, 2))
    tmp = user32.CreateWindowExW(0, 'STATIC', None, 0, 0, 0, 0, 0, None, None, None, None)
    if not tmp:
        return False
    try:
        res = ctypes.c_size_t()
        return bool(user32.SendMessageTimeoutW(
            tmp, WM_SYSCOMMAND, SC_MONITORPOWER, 2, SMTO_ABORTIFHUNG, 500, ctypes.byref(res),
        ))
    finally:
        user32.DestroyWindow(tmp)


def _running_deskkit_port(start_port=18642, span=20):
    """探测已运行的 DeskKit 本地服务端口（对齐全部 20 个候选端口并校验健康响应载荷）。"""
    for port in range(start_port, start_port + span):
        try:
            with urlopen(f'http://127.0.0.1:{port}/api/health', timeout=0.08) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read(4096).decode('utf-8', 'replace'))
                    if isinstance(data, dict) and data.get('ok') is True:
                        return port
        except (OSError, ValueError):
            continue
    return None


def find_deskkit_entry(saved_path='', app_dir=''):
    """按已保存路径 -> 同级目录 -> 桌面目录自动搜寻 DeskKit 启动入口（零硬编码本机路径）。"""
    if saved_path:
        p = Path(saved_path)
        if p.is_file():
            return p
        if p.is_dir():
            for name in ('DeskKit.exe', 'DeskKit.cmd', 'launch.pyw'):
                cand = p / name
                if cand.is_file():
                    return cand

    roots = []
    if app_dir:
        roots.append(Path(app_dir).resolve().parent)
    desk = _user_folder('Desktop', 'Desktop')
    if desk and desk not in roots:
        roots.append(desk)

    for root in roots:
        for folder_name in ('本地工具箱', 'DeskKit', 'deskkit'):
            d = root / folder_name
            if not d.is_dir():
                continue
            for entry_name in ('DeskKit.exe', 'DeskKit.cmd', 'launch.pyw'):
                cand = d / entry_name
                if cand.is_file():
                    return cand
    return None


def launch_deskkit(saved_path='', app_dir=''):
    """一键打开或拉起本地工具箱 DeskKit。返回 (是否成功, 解析到的入口路径字符串)。"""
    port = _running_deskkit_port()
    if port:
        webbrowser.open(f'http://127.0.0.1:{port}/')
        return True, saved_path

    entry = find_deskkit_entry(saved_path, app_dir)
    if entry is None:
        return False, ''

    creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    ext = entry.suffix.lower()
    if ext == '.exe':
        subprocess.Popen([str(entry)], cwd=str(entry.parent))
    elif ext == '.cmd':
        subprocess.Popen(['cmd.exe', '/c', str(entry)], cwd=str(entry.parent), creationflags=creationflags)
    elif ext == '.pyw':
        pyw = Path(sys.executable)
        if pyw.name.lower() == 'python.exe':
            cand_pyw = pyw.with_name('pythonw.exe')
            if cand_pyw.is_file():
                pyw = cand_pyw
        if not getattr(sys, 'frozen', False):
            subprocess.Popen([str(pyw), '-B', str(entry)], cwd=str(entry.parent), creationflags=creationflags)
        else:
            os.startfile(str(entry))
    else:
        os.startfile(str(entry))
    return True, str(entry)
