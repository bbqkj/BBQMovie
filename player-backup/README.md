# 本地落盘备份与熄屏检测服务（player-backup）

`persist_server.py` 是**同一个进程**里的两项服务：

1. **数据落盘保险**：把浏览器 localStorage 镜像到磁盘，防止浏览器存储被清空后收藏/历史丢失；
2. **熄屏 / 锁屏检测**：通过 Windows DDC/CI 直接询问显示器电源状态，配合锁屏与系统通知，给播放页提供「屏幕是否已熄灭」信号，实现熄屏自动暂停。

纯 Python 3 标准库实现，无第三方依赖，仅监听 `127.0.0.1:19998`。

## 这是干什么的

播放页（e.html）和首页（index.html）的收藏、观看历史、剧集缓存、自定义片库、
播放偏好都只存在浏览器的 localStorage 里。2026-11-12 那次事故是磁盘剩余空间不足，
Chrome 写入 leveldb 失败，启动时把整个 `Local Storage\leveldb` 目录删掉重建，
数据全没。

这里放的是**磁盘副本**：页面上任何一次写入都会被自动镜像到这里，
浏览器存储再被清空时，页面下次打开会自动把数据写回去。

## 文件

| 文件 | 说明 |
| --- | --- |
| `persist_server.py` | 落盘备份 + 熄屏检测服务，纯标准库，监听 `127.0.0.1:19998`（只走本机回环） |
| `data\latest.json` | 最新一份完整备份（原子写入） |
| `data\snapshots\` | 历史快照，保留最近 80 份 + 最近 30 天每天一份 |
| `data\service.log` | 服务日志（超过 2MB 自动轮转） |
| `启动备份服务.bat` / `停止备份服务.bat` | Windows 手动启停（也可自行加入开机启动项） |

## 自动的，不需要手动操作

1. 打开 e.html / index.html → 页面 2.5 秒后自动推一次基线到磁盘；
2. 之后每次 `localStorage.setItem` 变化 → 1.2 秒防抖后自动推；
3. 关闭标签页 / 切后台 → `sendBeacon` 补推一次；
4. 每 5 分钟心跳补推（服务端按内容哈希去重，重复推不会写盘）；
5. 页面打开时如果发现 localStorage 是空的 → 同步请求磁盘备份，**在其它脚本之前**
   写回 localStorage，并弹一条“已从磁盘备份恢复”的提示。

## 熄屏 / 锁屏检测服务（完整开源）

播放页每 5 秒请求一次 `GET /api/persist/screen`，返回 `off: true` 时立即暂停并挡住播放（亮屏后不自动恢复）。判定由三条信号共同组成，任一成立即视为熄屏：

1. **显示器电源通知**：Windows 的 `WM_POWERBROADCAST` / 显示通知注册（`RegisterPowerSettingNotification`）；
2. **系统锁屏**：检测会话是否处于锁屏状态；
3. **DDC/CI 直读显示器电源（VCP 0xD6）**：通过 `dxva2.dll` 枚举物理显示器并读取电源状态（1=开，2/3=待机/挂起，4/5=关）。连续 3 次无应答（约 6 秒）也判为关，但要求该显示器此前成功读到过，避免把「不支持 DDC 的环境」误判成熄屏。

双屏判据是「一块都不亮 **或主显示器关了**」——只关掉副屏不算熄屏。若当前机器不支持 DDC/CI，服务会自动降级为仅依赖电源通知与锁屏判定，不会导致播放页一直误暂停。

接口示例：

```json
{
  "available": true, "locked": false, "off": false,
  "ddc": {
    "supported": true,
    "monitors": [{"device": "\\\\.\\DISPLAY1", "cur": 1, "state": "on", "primary": true}],
    "onCount": 2, "knownCount": 2, "primaryState": "on"
  }
}
```

`tools/ddc_probe.py` 与 `tools/screen_probe.py` 是配套的 DDC/CI 与屏幕状态诊断脚本，可用于排查某台显示器是否支持 VCP 0xD6。

## 可视化页面

`http://<你的站点>/persist.html`

看落盘与熄屏状态（DDC 支持情况、几块屏亮着）、立即备份、挑一份历史快照恢复、下载 JSON、清空磁盘备份。

## 注意

- 服务只监听 127.0.0.1，外部访问走 nginx 的 `/api/persist/` 反代（见 `nginx.conf`）。
- 磁盘剩余空间低于 200MB 时服务会拒绝写入并在日志里留记录（避免把盘写满）。
- 无痕模式（`iePlayer_incognito=1`）下不推盘。
- 想临时跳过自动恢复：在地址后加 `?norestore=1`。
- 需要开机自启时，可自行添加计划任务或启动项运行 `pythonw persist_server.py`。
