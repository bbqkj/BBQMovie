#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
m3u8 播放器 · 本地存储（localStorage）落盘备份服务
--------------------------------------------------
背景：2026-11-12 Chrome 的 Local Storage\leveldb 整个库被删并重建，
      收藏 / 观看历史 / 剧集缓存 / 自定义片库 全部丢失（磁盘满触发的自愈行为）。

本服务把页面里的 iePlayer_* / home_* 键原样镜像到磁盘（player-backup/data），
页面下次打开时若发现 localStorage 是空的，会自动从磁盘恢复。

- 只监听 127.0.0.1:19998，对外由 nginx 反代到 http://<站>/api/persist/*
- 纯标准库，无第三方依赖
- 写盘走「临时文件 + os.replace」原子替换，断电不会留半个 JSON
- 内容没变化不重复写快照（按 sha256 去重），只刷新 lastSeen
- 快照文件名带档位：`<时间>_<原因>_<s|p>_<页面>.json`，s=结构变化 / p=仅进度
- 三档保留（互不挤占）：热 20 份（最近，含进度）｜温 10 份（最近的结构变化）｜冷 10 天（每天最多 1 份）
- 磁盘剩余空间低于 MIN_FREE_MB 时拒绝写入（上一次事故就是磁盘满引起的）
"""

import json
import os
import re
import socket
import sys
import threading
import time
import hashlib
import shutil
import traceback
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

VERSION = "1.3"

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE, "data")
SNAP_DIR = os.path.join(DATA_DIR, "snapshots")
LATEST = os.path.join(DATA_DIR, "latest.json")
META = os.path.join(DATA_DIR, "meta.json")
LOG = os.path.join(DATA_DIR, "service.log")

HOST = "127.0.0.1"
PORT = 19998                     # 只监听本机回环，由 nginx 反代对外提供 /api/persist/

MAX_BODY = 16 * 1024 * 1024      # 单次快照上限 16MB
KEEP_HOT = 20                    # 热：最近 20 份（每次变化都存，等价原方案的高频记录）
KEEP_WARM = 10                   # 温：最近 10 份「结构变化」（收藏/历史/片库/设置/片源…）
KEEP_COLD_DAYS = 10              # 冷：最近 10 天，每天最多留 1 份
MIN_FREE_MB = 200                # 低于此剩余空间拒绝写盘
LOG_MAX = 2 * 1024 * 1024

# 快照"值不值得单独存一份"的判据（2026-11-19）：
# 只有**结构**变了才落一份快照文件；播放进度 / 暂停点 / 缓存 / 时间戳这类每几秒抖一次的，
# 只更新 latest.json（恢复时也只读 latest.json），别再拿 500KB 的新快照把有价值的老快照挤掉。
VOLATILE_FIELDS = {"watchedPosition", "playTime", "position", "time", "ts",
                   "updatedAt", "lastPlayAt", "savedAt", "lastSeenAt", "at"}
VOLATILE_KEY_PREFIXES = ("home_categoryCache:", "iePlayer_episodeDataCache",
                         "iePlayer_privateIp", "iePlayer_pauseList")

LOCK = threading.RLock()
_LAST_ERROR = {"at": None, "msg": ""}


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------
def now_local():
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def log(msg):
    line = "[%s] %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > LOG_MAX:
            bak = LOG + ".1"
            try:
                if os.path.exists(bak):
                    os.remove(bak)
                os.replace(LOG, bak)
            except Exception:
                pass
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass
    try:
        sys.stdout.write(line)
        sys.stdout.flush()
    except Exception:
        pass


def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def atomic_write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def free_mb(path):
    try:
        return shutil.disk_usage(path).free // (1024 * 1024)
    except Exception:
        return -1


def payload_hash(data):
    h = hashlib.sha256()
    for k in sorted(data.keys()):
        h.update(k.encode("utf-8", "surrogatepass"))
        h.update(b"\x00")
        h.update(str(data[k]).encode("utf-8", "surrogatepass"))
        h.update(b"\x01")
    return h.hexdigest()


def _strip_volatile(obj):
    if isinstance(obj, dict):
        return {k: _strip_volatile(v) for k, v in obj.items() if k not in VOLATILE_FIELDS}
    if isinstance(obj, list):
        return [_strip_volatile(x) for x in obj]
    return obj


def structure_hash(data):
    """只对"值钱"的部分算哈希：忽略播放进度/暂停点/缓存/时间戳这类高频抖动。

    🔴 2026-11-19：原来按全量哈希去重，播放时进度每变一次就是一份新快照
    （一天几十份 × 500KB），轮转把早期有意义的备份挤掉了。
    现在只有结构变了（收藏/历史条目/片库/设置/片源…）才配新快照文件。
    """
    h = hashlib.sha256()
    for k in sorted(data.keys()):
        if any(k.startswith(p) for p in VOLATILE_KEY_PREFIXES):
            continue
        raw = data[k]
        try:
            v = json.loads(raw)
            if isinstance(v, (dict, list)):
                v = _strip_volatile(v)
            canon = json.dumps(v, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            canon = raw
        h.update(k.encode("utf-8", "surrogatepass"))
        h.update(b"\x00")
        h.update(canon.encode("utf-8", "surrogatepass"))
        h.update(b"\x01")
    return h.hexdigest()


def counts_of(data):
    """给人类看的统计：不解全量，只数关键数组长度。"""
    def arr_len(key):
        raw = data.get(key)
        if not isinstance(raw, str):
            return -1
        try:
            v = json.loads(raw)
            return len(v) if isinstance(v, list) else 0
        except Exception:
            return -1
    return {
        "playHistory": arr_len("iePlayer_playHistory"),
        "favorites": arr_len("iePlayer_favorites"),
        "customLibrary": arr_len("iePlayer_customLibrary"),
        "favGroups": arr_len("iePlayer_favGroups"),
        "keys": len(data),
        "bytes": len(json.dumps(data, ensure_ascii=False).encode("utf-8")),
    }


def snap_name(reason, page, struct=False):
    """文件名：<时间戳>_<原因>_<档位>_<页面>.json，档位 s=结构变化 / p=仅进度。

    档位写进文件名是为了 prune 时**不用读文件内容**就能分冷热。
    老文件只有 3 段（没有档位），按 p 处理。
    """
    def clean(s):
        s = re.sub(r"[^0-9A-Za-z_-]+", "", str(s or ""))[:16]
        return s or "auto"
    return "%s_%s_%s_%s.json" % (datetime.now().strftime("%Y%m%d-%H%M%S"),
                                 clean(reason), "s" if struct else "p", clean(page))


def snap_kind(name):
    """从文件名取档位：'s' 结构变化 / 'p' 仅进度（老文件按 p）。"""
    try:
        parts = name[:-5].split("_")
        if len(parts) >= 4 and parts[-2] in ("s", "p"):
            return parts[-2]
    except Exception:
        pass
    return "p"


def prune_snapshots():
    """三档保留（冷热分开，别让高频进度把有价值的老快照挤掉）：

    - 热 KEEP_HOT 份：最近 20 份，不分档位（原方案的高频记录，回滚最近几十分钟用）
    - 温 KEEP_WARM 份：最近 10 份「结构变化」的（收藏/历史/片库/设置/片源…）
    - 冷 KEEP_COLD_DAYS 天：最近 10 天，每天最多留 1 份（当天最新那份）
    """
    try:
        files = [f for f in os.listdir(SNAP_DIR) if f.endswith(".json")]
    except Exception:
        return
    files.sort(reverse=True)          # 新 → 旧
    keep = set(files[:KEEP_HOT])
    keep.update([f for f in files if snap_kind(f) == "s"][:KEEP_WARM])
    seen_days = []
    for f in files:
        day = f[:8]
        if day not in seen_days:
            seen_days.append(day)
            if len(seen_days) <= KEEP_COLD_DAYS:
                keep.add(f)
    removed = 0
    for name in files:
        if name in keep:
            continue
        try:
            os.remove(os.path.join(SNAP_DIR, name))
            removed += 1
        except Exception:
            pass
    if removed:
        log("prune 清理 %d 份旧快照（热%d/温%d/冷%d天，保留 %d 份）" % (
            removed, KEEP_HOT, KEEP_WARM, KEEP_COLD_DAYS, len(keep)))


def snapshot_index(limit=40):
    out = []
    try:
        files = [f for f in os.listdir(SNAP_DIR) if f.endswith(".json")]
    except Exception:
        files = []
    files.sort(reverse=True)
    for name in files[:limit]:
        p = os.path.join(SNAP_DIR, name)
        try:
            st = os.stat(p)
        except Exception:
            continue
        out.append({"name": name, "bytes": st.st_size,
                    "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%dT%H:%M:%S")})
    return out


# --------------------------------------------------------------------------
# 屏幕状态（2026-11-17）：给播放页提供「系统熄屏 / 锁屏」信号
# --------------------------------------------------------------------------
# 背景：浏览器拿不到"显示器被关掉"这件事（OS 不派 visibilitychange），
#       所以「熄屏后不准播放」以前只能挡切后台/最小化。现在由本服务读系统状态，
#       页面每 2 秒问一次 GET /screen，熄屏或锁屏就暂停。
#
# 两个判据：
#   ① 控制台显示器电源状态：注册电源设置通知 GUID_CONSOLE_DISPLAY_STATE
#      （0=关 1=开 2=变暗）。要一个隐藏的**顶层**窗口 + 消息循环才能收到，
#      message-only 窗口收不到 WM_POWERBROADCAST（广播只发给顶层窗口）。
#   ② 会话锁定：OpenInputDesktop() 拿不到输入桌面 = 已锁屏（Win+L / 自动锁屏）。
#      🔴 必须记住"是否成功过"：进程若在 session 0 / 别的用户下跑，OpenInputDesktop
#         永远失败，直接当"锁屏"会让页面永远暂停。从没成功过 → 判为不可用（None）。
# 两个都不可用时 detected=False，页面自动退回原来的 document.hidden 逻辑。
_SCREEN = {
    "available": False,     # 侦测线程是否起得来
    "registered": False,    # 电源通知是否注册成功
    "display": None,        # 0=关 1=开 2=变暗  None=没收到过
    "locked": None,         # True/False/None（None=这个进程判断不了）
    "idleSec": None,        # 系统空闲秒数（只作参考，不参与判定：播放视频时鼠标不动但不会熄屏）
    "at": None,
}
_SCREEN_LOCK = threading.Lock()

GUID_CONSOLE_DISPLAY_STATE = "6FE69556-704A-47A0-8F24-C28D936FDA47"


def screen_snapshot():
    with _SCREEN_LOCK:
        s = dict(_SCREEN)
    d = s.get("ddc") or {}
    s["ok"] = True
    # 熄屏判据（任一成立）：
    #   ① 电源通知说控制台显示器关了（display==0）
    #   ② 会话已锁定（Win+L / 自动锁屏）
    #   ③ DDC：一块都不亮，或**主显示器**（DISPLAY1，播放窗口基本都在它上面）关了
    #      —— 双屏时关掉副屏不算熄屏（用户可能只是关掉不用的那块）
    off = (s.get("display") == 0) or (s.get("locked") is True)
    if not off and d.get("knownCount"):
        off = (d.get("onCount") == 0) or (d.get("primaryState") == "off")
    s["off"] = off
    s["now"] = now_local()
    return s


def _screen_set(**kw):
    with _SCREEN_LOCK:
        _SCREEN.update(kw)


def _screen_thread():
    """隐藏顶层窗口 + 消息循环，收 GUID_CONSOLE_DISPLAY_STATE 通知。"""
    import ctypes
    from ctypes import wintypes
    import uuid

    user32 = ctypes.WinDLL("user32", use_last_error=True)

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

    def mkguid(s):
        u = uuid.UUID(s)
        g = GUID()
        g.Data1 = u.time_low
        g.Data2 = u.time_mid
        g.Data3 = u.time_hi_version
        for i, b in enumerate(u.bytes[8:]):
            g.Data4[i] = b
        return g

    guid_display = mkguid(GUID_CONSOLE_DISPLAY_STATE)
    guid_bytes = bytes(ctypes.string_at(ctypes.byref(guid_display), 16))
    WM_POWERBROADCAST = 0x0218
    PBT_POWERSETTINGCHANGE = 0x8014
    WS_POPUP = 0x80000000

    user32.CreateWindowExW.restype = wintypes.HWND
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
    user32.RegisterPowerSettingNotification.restype = wintypes.HANDLE
    user32.RegisterPowerSettingNotification.argtypes = [
        wintypes.HWND, ctypes.POINTER(GUID), wintypes.DWORD]

    hwnd = user32.CreateWindowExW(0, "STATIC", "ieScreenWatch", WS_POPUP,
                                  0, 0, 0, 0, None, None, None, None)
    if not hwnd:
        _screen_set(available=False, registered=False)
        log("屏幕状态：创建隐藏窗口失败 err=%s" % ctypes.get_last_error())
        return

    notify = user32.RegisterPowerSettingNotification(hwnd, ctypes.byref(guid_display), 0)
    _screen_set(available=True, registered=bool(notify))
    log("屏幕状态侦测已启动 registered=%s" % bool(notify))

    msg = wintypes.MSG()
    while True:
        r = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
        if r in (0, -1):
            break
        try:
            if msg.message == WM_POWERBROADCAST and int(msg.wParam) == PBT_POWERSETTINGCHANGE and msg.lParam:
                head = ctypes.string_at(msg.lParam, 16)
                if head == guid_bytes:
                    # POWERBROADCAST_SETTING = { GUID(16) + DWORD DataLength + UCHAR Data[1] }
                    val = ctypes.cast(ctypes.c_void_p(int(msg.lParam) + 20),
                                      ctypes.POINTER(ctypes.c_ubyte))[0]
                    _screen_set(display=int(val), at=now_local())
                    log("屏幕状态变化 display=%d（0=关 1=开 2=变暗）" % int(val))
        except Exception:
            pass
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))


def _lock_thread():
    """每秒探一次锁屏 + 系统空闲秒数。"""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.OpenInputDesktop.restype = wintypes.HANDLE
    user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    lii = LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(lii)
    ever_ok = False
    while True:
        try:
            h = user32.OpenInputDesktop(0, False, 0x0100)   # DESKTOP_READOBJECTS
            if h:
                user32.CloseDesktop(h)
                ever_ok = True
                locked = False
            else:
                locked = True if ever_ok else None
            idle = None
            if user32.GetLastInputInfo(ctypes.byref(lii)):
                idle = max(0, int((kernel32.GetTickCount() - lii.dwTime) / 1000))
            _screen_set(locked=locked, idleSec=idle)
        except Exception:
            _screen_set(locked=None)
        time.sleep(1.0)


# --------------------------------------------------------------------------
# DDC/CI：直接问显示器「你电源开着吗」（VCP 0xD6）
# --------------------------------------------------------------------------
# 🔴 为什么必须靠这个：本机电源方案是「高性能」，AC 下 VIDEOIDLE=0（永不自动关屏），
#    用户是自己按显示器电源键 —— 这种情况 OS **完全不知道**（控制台显示状态不变），
#    浏览器和电源通知都拿不到。只有 DDC/CI 能问到显示器本身。
#    实测本机两块屏都支持：VCP 0xD6 = 1(开)，亮度 VCP 0x10 也能读。
# 判据：VCP 0xD6 1=开 2=待机 3=挂起 4/5=关；调用失败（显示器断电后不应答）连续
#       DDC_FAIL_MAX 次也算关，但**必须**这块屏成功读到过（否则就是本进程根本不支持 DDC，
#       不能当成"关着"，否则页面会永远暂停）。
_DDC = {
    "supported": None,      # True/False/None（没结论）
    "monitors": [],         # [{desc, cur, state}]  state: on/off/unknown
    "onCount": None,        # 亮着的屏数
    "knownCount": None,     # 有结论的屏数
    "pollAt": None,
}
_DDC_FAIL_MAX = 3           # 连续 3 次没应答 = 认为关了（约 6 秒）


def _ddc_enum(dxva2, user32, ctypes, wintypes):
    """枚举显示器拓扑 → [{"device","primary","h","desc"}]；失败返回 []

    每块**拓扑里的**显示器至少占一行。拿不到物理监控器时 `h=None`
    （显示器断电/待机时 dxva2 常返回 NULL 句柄，甚至 0 个物理监控器）——
    不能直接丢掉，否则 ① 管理页数字变成 1/1，看不出少了一块；
    ② 少掉的正好是主屏时，「主屏关了就算熄屏」这条判据永远不成立。
    """
    class PHYSICAL_MONITOR(ctypes.Structure):
        _fields_ = [("hPhysicalMonitor", wintypes.HANDLE),
                    ("szPhysicalMonitorDescription", wintypes.WCHAR * 128)]

    class MONITORINFOEXW(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD),
                    ("szDevice", wintypes.WCHAR * 32)]

    MONITORENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
                                         ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)
    hmons = []

    @MONITORENUMPROC
    def _cb(h, hdc, r, lp):
        hmons.append(h)
        return True

    try:
        user32.EnumDisplayMonitors(None, None, _cb, 0)
    except Exception:
        return []
    dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR.argtypes = [wintypes.HMONITOR, ctypes.POINTER(wintypes.DWORD)]
    dxva2.GetPhysicalMonitorsFromHMONITOR.argtypes = [wintypes.HMONITOR, wintypes.DWORD,
                                                      ctypes.POINTER(PHYSICAL_MONITOR)]
    out = []
    for hm in hmons:
        # 主显示器（DISPLAY1）：播放窗口基本都在它上面，判定"屏幕关了"以它为准
        is_primary = False
        device = ""
        try:
            mi = MONITORINFOEXW()
            mi.cbSize = ctypes.sizeof(mi)
            if user32.GetMonitorInfoW(hm, ctypes.byref(mi)):
                is_primary = bool(mi.dwFlags & 1)   # MONITORINFOF_PRIMARY
                device = str(mi.szDevice or "")
        except Exception:
            pass
        got = False
        n = wintypes.DWORD(0)
        try:
            if dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR(hm, ctypes.byref(n)) and n.value > 0:
                arr = (PHYSICAL_MONITOR * n.value)()
                if dxva2.GetPhysicalMonitorsFromHMONITOR(hm, n.value, arr):
                    for i in range(n.value):
                        h = arr[i].hPhysicalMonitor
                        if not h:
                            continue          # NULL 句柄 = 这块屏现在读不到
                        out.append({"device": device, "primary": is_primary, "h": h,
                                    "desc": str(arr[i].szPhysicalMonitorDescription or "")})
                        got = True
        except Exception:
            pass
        if not got:
            out.append({"device": device, "primary": is_primary, "h": None, "desc": ""})
    return out


def _ddc_thread():
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    try:
        dxva2 = ctypes.WinDLL("dxva2", use_last_error=True)
    except Exception as e:
        _DDC["supported"] = False
        log("DDC/CI 不可用（dxva2 加载失败）：%s" % e)
        return
    dxva2.GetVCPFeatureAndVCPFeatureReply.argtypes = [
        wintypes.HANDLE, ctypes.c_ubyte, ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD)]
    dxva2.DestroyPhysicalMonitor.argtypes = [wintypes.HANDLE]

    rows = []
    ever_ok = False
    fails = {}
    last = {}
    last_enum = 0.0

    def _read(row):
        h = row.get("h")
        if not h:
            return (False, 0)
        t = wintypes.DWORD(0)
        cur = wintypes.DWORD(0)
        mx = wintypes.DWORD(0)
        ok = dxva2.GetVCPFeatureAndVCPFeatureReply(h, 0xD6, ctypes.byref(t),
                                                   ctypes.byref(cur), ctypes.byref(mx))
        return (bool(ok), int(cur.value))

    def _destroy(rs):
        for r in rs:
            h = r.get("h")
            if not h:
                continue
            try:
                dxva2.DestroyPhysicalMonitor(h)
            except Exception:
                pass

    while True:
        try:
            now = time.time()
            results = [_read(r) for r in rows] if rows else []
            try:
                topo = int(user32.GetSystemMetrics(80))    # SM_CMONITORS：系统认得的显示器数
            except Exception:
                topo = 0
            # 什么时候重新枚举句柄（便宜，但别每 2 秒都开一遍）：
            #   ① 有屏读失败 → 句柄可能作废了（显示器断电再开/拔插/切输入源后读永远失败，
            #      不重枚举会一直卡在「熄屏」）；真关着的屏重枚举后照样读不到 → 仍判 off。
            #   ② 有屏拿不到物理监控器（h=None）→ 它可能刚上电还没枚举出来，10 秒后再试。
            #   ③ 系统拓扑里的显示器数比我们手里的多 → 新屏上线了，立刻跟上
            #      （不然会永远停在 1/1，看不到新接回来的那块）。
            need = not rows
            if not need and (now - last_enum >= 3.0):
                if any(not ok for ok, _ in results):
                    need = True
                elif topo and len(set((r.get("device") or "") for r in rows)) < topo:
                    need = True
                elif (now - last_enum >= 10.0) and any(not r.get("h") for r in rows):
                    need = True
            if need:
                fresh = _ddc_enum(dxva2, user32, ctypes, wintypes)
                last_enum = time.time()
                if fresh:
                    _destroy(rows)
                    rows = fresh
                    results = [_read(r) for r in rows]
                    # 拓扑里已经没了的显示器，把它的历史状态丢掉
                    alive = set((r.get("device") or "") for r in rows)
                    for k in list(fails.keys()):
                        if k not in alive:
                            fails.pop(k, None)
                            last.pop(k, None)
                elif not rows:
                    _DDC["supported"] = False if ever_ok is False else _DDC.get("supported")
            mons = []
            on_count = 0
            known = 0
            primary_state = None
            for idx, (row, (ok, cur)) in enumerate(zip(rows, results)):
                # key 用显示器设备名（\\.\DISPLAY1/2），句柄和序号都会变，设备名稳定
                key = row.get("device") or ("#%d" % idx)
                if ok:
                    ever_ok = True
                    _DDC["supported"] = True
                    fails[key] = 0
                    state = "on" if cur == 1 else ("off" if cur in (2, 3, 4, 5) else "unknown")
                    last[key] = state
                else:
                    fails[key] = fails.get(key, 0) + 1
                    # 只有这块屏**读到过**才敢按"没应答=关"判；没到阈值前维持上一次结论，别闪成 unknown
                    if last.get(key) and fails[key] >= _DDC_FAIL_MAX:
                        state = "off"
                    elif last.get(key):
                        state = last[key]
                    else:
                        state = "unknown"
                mons.append({"device": key, "desc": row.get("desc") or "",
                             "cur": cur if ok else None, "state": state,
                             "ok": bool(ok), "primary": bool(row.get("primary"))})
                if state == "on":
                    on_count += 1
                if state != "unknown":
                    known += 1
                if row.get("primary"):
                    primary_state = state
            _screen_set(ddc={"supported": _DDC.get("supported"), "monitors": mons,
                             "onCount": on_count, "knownCount": known,
                             "primaryState": primary_state,
                             "pollAt": now_local()})
        except Exception as e:
            log("DDC 轮询异常：%s" % e)
        time.sleep(2.0)


def start_screen_watcher():
    if os.name != "nt":
        log("屏幕状态：非 Windows，跳过")
        return
    threading.Thread(target=_screen_thread, name="screen-watch", daemon=True).start()
    threading.Thread(target=_lock_thread, name="lock-watch", daemon=True).start()
    threading.Thread(target=_ddc_thread, name="ddc-watch", daemon=True).start()


# --------------------------------------------------------------------------
# 核心：收 / 取
# --------------------------------------------------------------------------
def save_snapshot(body):
    data = body.get("data")
    if not isinstance(data, dict):
        return 400, {"ok": False, "error": "data 必须是对象"}
    clean = {}
    for k, v in data.items():
        if not isinstance(k, str) or not isinstance(v, str):
            continue
        clean[k] = v
    if not clean:
        return 400, {"ok": False, "error": "data 为空"}

    digest = payload_hash(clean)
    shash = structure_hash(clean)
    free = free_mb(DATA_DIR)
    if 0 <= free < MIN_FREE_MB:
        msg = "磁盘剩余空间不足（%dMB < %dMB），已暂停备份" % (free, MIN_FREE_MB)
        _LAST_ERROR.update({"at": now_local(), "msg": msg})
        log("REFUSE " + msg)
        return 507, {"ok": False, "error": msg, "freeMB": free}

    with LOCK:
        latest = read_json(LATEST, {}) or {}
        if latest.get("hash") == digest:
            latest["lastSeenAt"] = now_local()
            latest["lastSeenPage"] = body.get("page") or latest.get("lastSeenPage")
            try:
                atomic_write_json(LATEST, latest)
            except Exception:
                pass
            return 200, {"ok": True, "wrote": False, "hash": digest,
                         "savedAt": latest.get("savedAt"), "counts": latest.get("counts"),
                         "freeMB": free}

        counts = counts_of(clean)
        ts = now_local()
        payload = {
            "app": "m3u8-player-persist",
            "schema": 1,
            "clientId": str(body.get("clientId") or latest.get("clientId") or ""),
            "savedAt": ts,
            "reason": str(body.get("reason") or "auto")[:32],
            "page": str(body.get("page") or "")[:16],
            "href": str(body.get("href") or "")[:300],
            "tzOffset": body.get("tzOffset"),
            "hash": digest,
            "structHash": shash,
            "counts": counts,
            "data": clean,
        }

        # 三档冷热：结构变化 = 温（s），只有进度变化 = 热（p）。两种都落一份文件，
        # 由 prune_snapshots 按「热 20 / 温 10 / 冷 10 天」分别保留，互不挤占。
        struct_new = (latest.get("structHash") != shash)
        name = snap_name(payload["reason"], payload["page"], struct_new)
        payload["snapshotName"] = name
        path = os.path.join(SNAP_DIR, name)
        try:
            atomic_write_json(path, payload)
            atomic_write_json(LATEST, payload)
        except OSError as e:
            _LAST_ERROR.update({"at": now_local(), "msg": str(e)})
            log("WRITE FAIL %s" % e)
            return 500, {"ok": False, "error": str(e)}
        _LAST_ERROR.update({"at": None, "msg": ""})
        try:
            atomic_write_json(META, {
                "version": VERSION,
                "lastWriteAt": ts,
                "lastSnapshot": name,
                "latestCounts": counts,
            })
        except Exception:
            pass
        prune_snapshots()
        log("OK wrote %s keys=%d bytes=%d hist=%d fav=%d (%s)" % (
            name, counts["keys"], counts["bytes"], counts["playHistory"], counts["favorites"],
            "结构" if struct_new else "进度"))
        return 200, {"ok": True, "wrote": True, "hash": digest, "savedAt": ts,
                     "snapshot": name, "counts": counts, "freeMB": free}


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "IEPersist/" + VERSION

    def log_message(self, fmt, *args):
        pass  # 静默访问日志，避免刷屏

    def handle_error(self, *args, **kwargs):
        pass

    # ---------- 输出 ----------
    def _send(self, code, obj, ctype="application/json; charset=utf-8", raw=None):
        body = raw if raw is not None else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except Exception:
            n = 0
        if n <= 0:
            return b""
        if n > MAX_BODY:
            return None
        return self.rfile.read(n)

    # ---------- 路由 ----------
    def do_OPTIONS(self):
        self._send(204, {})

    def do_GET(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path == "/ping":
            return self._send(200, {"ok": True, "version": VERSION, "savedAt": now_local(),
                                    "pid": os.getpid()})
        if path == "/screen":
            # 播放页轮询用：display=0(关)/1(开)/2(变暗)，locked=True 已锁屏
            return self._send(200, screen_snapshot())
        if path == "/status":
            latest = read_json(LATEST, {}) or {}
            meta = read_json(META, {}) or {}
            snaps = snapshot_index()
            return self._send(200, {
                "ok": True,
                "version": VERSION,
                "now": now_local(),
                "dataDir": DATA_DIR,
                "freeMB": free_mb(DATA_DIR),
                "minFreeMB": MIN_FREE_MB,
                "latest": {
                    "hasData": bool(latest.get("data")),
                    "savedAt": latest.get("savedAt"),
                    "lastSeenAt": latest.get("lastSeenAt"),
                    "reason": latest.get("reason"),
                    "page": latest.get("page"),
                    "href": latest.get("href"),
                    "clientId": latest.get("clientId"),
                    "counts": latest.get("counts") or {},
                },
                "snapshots": snaps,
                "snapshotCount": len(snapshots_all()),
                "lastWrite": meta.get("lastWriteAt"),
                "lastError": _LAST_ERROR,
                "screen": screen_snapshot(),
            })
        if path == "/snapshot":
            qs = parse_qs(urlparse(self.path).query)
            name = (qs.get("name") or [""])[0]
            if name:
                name = os.path.basename(name)
                obj = read_json(os.path.join(SNAP_DIR, name))
                if not obj:
                    return self._send(404, {"ok": False, "error": "快照不存在"})
                return self._send(200, obj)
            obj = read_json(LATEST)
            if not obj:
                return self._send(404, {"ok": False, "error": "磁盘上还没有备份"})
            return self._send(200, obj)
        if path in ("/", ""):
            return self._send(200, None, ctype="text/html; charset=utf-8",
                              raw=INDEX_HTML.encode("utf-8"))
        return self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        raw = self._read_body()
        if raw is None:
            return self._send(413, {"ok": False, "error": "请求体过大（>16MB）"})
        body = {}
        if raw:
            try:
                body = json.loads(raw.decode("utf-8", "replace"))
            except Exception:
                return self._send(400, {"ok": False, "error": "body 不是合法 JSON"})
        if path == "/snapshot":
            code, obj = save_snapshot(body)
            return self._send(code, obj)
        if path == "/clear":
            with LOCK:
                latest = read_json(LATEST)
                if latest and latest.get("data"):
                    try:
                        atomic_write_json(os.path.join(
                            SNAP_DIR, snap_name("cleared", latest.get("page") or "", True)), latest)
                    except Exception:
                        pass
                empty = {"app": "m3u8-player-persist", "schema": 1, "savedAt": now_local(),
                         "reason": "cleared", "cleared": True, "hash": "",
                         "counts": {"keys": 0, "bytes": 0}, "data": {}}
                atomic_write_json(LATEST, empty)
            log("CLEAR by user")
            return self._send(200, {"ok": True})
        return self._send(404, {"ok": False, "error": "not found"})


def snapshots_all():
    try:
        return [f for f in os.listdir(SNAP_DIR) if f.endswith(".json")]
    except Exception:
        return []


INDEX_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>落盘备份服务</title></head><body style="font-family:system-ui;background:#111;color:#eee;padding:24px">
<h2>m3u8 播放器 · 落盘备份服务</h2>
<p>服务运行中。请用 <code>/api/persist/status</code> 查看状态，或打开站点根目录的 <code>persist.html</code>。</p>
<pre id="s" style="background:#1b1b1b;padding:12px;border-radius:8px;overflow:auto"></pre>
<script>fetch('/status').then(r=>r.json()).then(j=>{document.getElementById('s').textContent=JSON.stringify(j,null,2)}).catch(e=>{document.getElementById('s').textContent=String(e)})</script>
</body></html>"""


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # 关键：不能开 SO_REUSEADDR。Windows 上它允许两个进程同时绑同一端口，
    # 表现是"服务明明活着，请求却跑到另一个程序上去"（端口被其它程序占用共享时）。
    allow_reuse_address = False


def main():
    os.makedirs(SNAP_DIR, exist_ok=True)
    start_screen_watcher()
    srv = None
    for i in range(6):
        try:
            srv = Server((HOST, PORT), Handler)
            break
        except OSError as e:
            # 端口被占 / 刚重启还在 TIME_WAIT：等一下再试，最后一次直接退出
            if i == 5:
                log("BIND FAIL %s:%d %s" % (HOST, PORT, e))
                return 1
            time.sleep(1)
    log("service start v%s pid=%d port=%d dir=%s" % (VERSION, os.getpid(), PORT, DATA_DIR))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        log("service stop")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log("FATAL " + traceback.format_exc())
        sys.exit(1)