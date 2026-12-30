# -*- coding: utf-8 -*-
"""一次性诊断：隐藏顶层窗口 + 注册 GUID_CONSOLE_DISPLAY_STATE，看看能不能收到
WM_POWERBROADCAST；同时用 SendNotifyMessage（非阻塞广播）模拟 OS 关/开显示器。"""
import ctypes
import threading
import time
import uuid
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]


def mkguid(s):
    u = uuid.UUID(s)
    g = GUID()
    g.Data1, g.Data2, g.Data3 = u.time_low, u.time_mid, u.time_hi_version
    for i, b in enumerate(u.bytes[8:]):
        g.Data4[i] = b
    return g


GD = mkguid("6FE69556-704A-47A0-8F24-C28D936FDA47")
GS = mkguid("2B84C20E-AD23-4ddf-93DB-05FFBD7EFCA5")
GB = bytes(ctypes.string_at(ctypes.byref(GD), 16))
SB = bytes(ctypes.string_at(ctypes.byref(GS), 16))
names = {GB: "CONSOLE_DISPLAY_STATE", SB: "SESSION_DISPLAY_STATUS"}

user32.CreateWindowExW.restype = wintypes.HWND
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
user32.RegisterPowerSettingNotification.restype = wintypes.HANDLE
user32.RegisterPowerSettingNotification.argtypes = [wintypes.HWND, ctypes.POINTER(GUID), wintypes.DWORD]

hwnd = user32.CreateWindowExW(0, "STATIC", "probe", 0x80000000, 0, 0, 0, 0, None, None, None, None)
print("hwnd", hwnd, flush=True)
n1 = user32.RegisterPowerSettingNotification(hwnd, ctypes.byref(GD), 0)
n2 = user32.RegisterPowerSettingNotification(hwnd, ctypes.byref(GS), 0)
print("notify cds=%s sds=%s err=%s" % (bool(n1), bool(n2), ctypes.get_last_error()), flush=True)


def loop():
    msg = wintypes.MSG()
    while True:
        r = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
        if r in (0, -1):
            print("GetMessage end", r, flush=True)
            return
        if msg.message == 0x0218:
            wp = int(msg.wParam)
            info = ""
            try:
                if msg.lParam:
                    head = ctypes.string_at(msg.lParam, 16)
                    val = ctypes.cast(ctypes.c_void_p(int(msg.lParam) + 20),
                                      ctypes.POINTER(ctypes.c_ubyte))[0]
                    info = "guid=%s data=%d" % (names.get(head, head.hex()), val)
            except Exception as e:
                info = "parse err %s" % e
            print("[%s] WM_POWERBROADCAST wParam=0x%x %s" % (
                time.strftime("%H:%M:%S"), wp, info), flush=True)
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))


threading.Thread(target=loop, daemon=True).start()


def send(v):
    user32.SendNotifyMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
    ok = user32.SendNotifyMessageW(ctypes.c_void_p(0xFFFF), 0x0112,
                                   ctypes.c_void_p(0xF170), ctypes.c_void_p(v))
    print("send %d -> %s err=%s" % (v, ok, ctypes.get_last_error()), flush=True)


time.sleep(1)
print("=== 关显示器 ===", flush=True)
send(2)
time.sleep(3)
print("=== 开显示器 ===", flush=True)
send(-1)
time.sleep(3)
print("=== 结束 ===", flush=True)
