# -*- coding: utf-8 -*-
"""探针：本机显示器是否支持 DDC/CI，能否读到 VCP 0xD6（电源模式）。
    0x01=on 0x02=standby 0x03=suspend 0x04=off(soft) 0x05=off(hard)"""
import ctypes
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
dxva2 = ctypes.WinDLL("dxva2", use_last_error=True)


class PHYSICAL_MONITOR(ctypes.Structure):
    _fields_ = [("hPhysicalMonitor", wintypes.HANDLE), ("szPhysicalMonitorDescription", wintypes.WCHAR * 128)]


MONITORENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
                                     ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)
hmons = []


@MONITORENUMPROC
def _cb(h, hdc, r, lp):
    hmons.append(h)
    return True


user32.EnumDisplayMonitors(None, None, _cb, 0)
print("monitors:", len(hmons))

dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR.argtypes = [wintypes.HMONITOR, ctypes.POINTER(wintypes.DWORD)]
dxva2.GetPhysicalMonitorsFromHMONITOR.argtypes = [wintypes.HMONITOR, wintypes.DWORD,
                                                  ctypes.POINTER(PHYSICAL_MONITOR)]
dxva2.GetVCPFeatureAndVCPFeatureReply.argtypes = [wintypes.HANDLE, ctypes.c_ubyte,
                                                  ctypes.POINTER(wintypes.DWORD),
                                                  ctypes.POINTER(wintypes.DWORD),
                                                  ctypes.POINTER(wintypes.DWORD)]
dxva2.DestroyPhysicalMonitor.argtypes = [wintypes.HANDLE]

for i, hm in enumerate(hmons):
    n = wintypes.DWORD(0)
    if not dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR(hm, ctypes.byref(n)):
        print("  [%d] GetNumberOfPhysicalMonitors failed err=%s" % (i, ctypes.get_last_error()))
        continue
    arr = (PHYSICAL_MONITOR * n.value)()
    if not dxva2.GetPhysicalMonitorsFromHMONITOR(hm, n.value, arr):
        print("  [%d] GetPhysicalMonitors failed err=%s" % (i, ctypes.get_last_error()))
        continue
    for j in range(n.value):
        pm = arr[j]
        print("  [%d.%d] %r handle=%s" % (i, j, pm.szPhysicalMonitorDescription, pm.hPhysicalMonitor))
        for code, label in ((0xD6, "power"), (0x10, "brightness")):
            t = wintypes.DWORD(0)
            cur = wintypes.DWORD(0)
            mx = wintypes.DWORD(0)
            ok = dxva2.GetVCPFeatureAndVCPFeatureReply(pm.hPhysicalMonitor, code,
                                                       ctypes.byref(t), ctypes.byref(cur), ctypes.byref(mx))
            print("      VCP 0x%02X %-10s ok=%s cur=%d max=%d err=%s" % (
                code, label, bool(ok), cur.value, mx.value, ctypes.get_last_error()))
        dxva2.DestroyPhysicalMonitor(pm.hPhysicalMonitor)
