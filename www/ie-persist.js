/* ============================================================
 * ie-persist.js —— localStorage 落盘保险（2026-11-12 事故后加）
 * ------------------------------------------------------------
 * 事故：Chrome 的 Local Storage\leveldb 被整库删除重建（磁盘满触发），
 *       收藏 / 观看历史 / 剧集缓存 / 自定义片库 全部清空。
 *
 * 本脚本做两件事：
 *   1) 开门先查：页面刚加载时若 localStorage 是空的，立刻用同步请求
 *      从磁盘备份（/api/persist/snapshot）拉回来写进 localStorage，
 *      保证后面的脚本初始化时读到的就是恢复后的数据。
 *   2) 随时镜像：拦截 localStorage 的写入，变化后防抖推到本机备份服务，
 *      服务把整份数据原子写到 player-backup/data。
 *
 * 刻意避开的坑：
 *   - 无痕模式（iePlayer_incognito=1）不推盘，避免把「临时不留痕」写进备份；
 *   - 页面正常有数据时不做同步请求，只有 localStorage 空着才查盘，平时零打扰；
 *   - 服务不可用时只在控制台留一行 warn，不弹窗、不阻塞播放。
 * ============================================================ */
(function () {
    'use strict';

    var W = window;
    if (W.__iePersist) return;

    var VERSION = '1.1';
    var API = '/api/persist';
    var META_KEY = 'iePlayer_persistMeta';
    var CLIENT_KEY = 'iePlayer_persistClient';
    var PREFIXES = ['iePlayer_', 'home_'];
    var DEBOUNCE = 1200;          // 变化后多久推一次
    var MIN_GAP = 120 * 1000;     // 自动推送最小间隔（播放时进度每几秒就变，别每次都推全量）
    var HEARTBEAT = 5 * 60 * 1000;
    var RETRY_MAX = 120 * 1000;

    var state = {
        dirty: false,
        timer: 0,
        inflight: false,
        lastOk: 0,
        lastError: '',
        fails: 0,
        serviceOk: null,
        quiet: false,           // 内部写盘（如生成 clientId）不触发推送
        restoring: false,
        restored: null          // 启动时恢复的摘要，用于出提示
    };

    /* ---------------- 基础工具 ---------------- */
    function safeLS() {
        try { return W.localStorage; } catch (e) { return null; }
    }

    function isWatched(key) {
        if (!key || typeof key !== 'string') return false;
        if (key === META_KEY) return false;
        for (var i = 0; i < PREFIXES.length; i++) {
            if (key.indexOf(PREFIXES[i]) === 0) return true;
        }
        return false;
    }

    function watchKeys() {
        var ls = safeLS(), out = [];
        if (!ls) return out;
        try {
            for (var i = 0; i < ls.length; i++) {
                var k = ls.key(i);
                if (isWatched(k)) out.push(k);
            }
        } catch (e) {}
        return out;
    }

    function hasLocalData() {
        var ls = safeLS();
        if (!ls) return false;
        var keys = watchKeys();
        for (var i = 0; i < keys.length; i++) {
            try {
                var v = ls.getItem(keys[i]);
                if (v !== null && v !== '' && v !== '0') return true;
            } catch (e) {}
        }
        return false;
    }

    function isIncognito() {
        var ls = safeLS();
        if (!ls) return false;
        try { return ls.getItem('iePlayer_incognito') === '1'; } catch (e) { return false; }
    }

    function pageTag() {
        try {
            var n = (location.pathname.split('/').pop() || '').toLowerCase();
            if (n === 'e.html') return 'e';
            if (n === 'index.html' || n === '') return 'index';
            return n.replace(/\.html?$/, '') || 'page';
        } catch (e) { return 'page'; }
    }

    function clientId() {
        var ls = safeLS();
        if (!ls) return '';
        var v = null;
        try { v = ls.getItem(CLIENT_KEY); } catch (e) {}
        if (!v) {
            v = 'c' + Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
            state.quiet = true;
            try { ls.setItem(CLIENT_KEY, v); } catch (e) {}
            state.quiet = false;
        }
        return v;
    }

    function syncJson(url) {
        try {
            var x = new XMLHttpRequest();
            x.open('GET', url, false);       // 同步：必须在页面其它脚本跑之前完成
            x.send(null);
            if (x.status >= 200 && x.status < 300) return JSON.parse(x.responseText);
        } catch (e) {
            state.lastError = 'sync:' + (e && e.message ? e.message : e);
        }
        return null;
    }

    function fmtTime(iso) {
        if (!iso) return '未知时间';
        var s = String(iso).replace('T', ' ');
        return s.length >= 16 ? s.slice(0, 16) : s;
    }

    /* ---------------- 启动恢复 ---------------- */
    function bootRestore() {
        if (hasLocalData()) return false;
        if (/[?&]norestore=1/.test(location.search || '')) return false;

        var st = syncJson(API + '/status');
        if (!st || !st.ok) return false;
        state.serviceOk = true;
        if (!st.latest || !st.latest.hasData) return false;
        if (st.freeMB >= 0 && st.minFreeMB && st.freeMB < st.minFreeMB) {
            // 磁盘快满了，服务已停止写入；这里仍允许读回，但记一笔
            state.lastError = 'disk-low';
        }

        var snap = syncJson(API + '/snapshot');
        if (!snap || !snap.data) return false;

        var ls = safeLS();
        if (!ls) return false;

        state.restoring = true;
        var n = 0;
        for (var k in snap.data) {
            if (!Object.prototype.hasOwnProperty.call(snap.data, k)) continue;
            if (!isWatched(k)) continue;
            try { ls.setItem(k, snap.data[k]); n++; } catch (e) {}
        }
        state.restoring = false;
        if (!n) return false;

        if (snap.clientId) { try { ls.setItem(CLIENT_KEY, snap.clientId); } catch (e) {} }
        else { clientId(); }

        state.restored = {
            keys: n,
            counts: snap.counts || {},
            savedAt: snap.savedAt,
            page: snap.page
        };
        try {
            ls.setItem(META_KEY, JSON.stringify({
                lastRestoreAt: new Date().toISOString(),
                keys: n,
                from: snap.savedAt
            }));
        } catch (e) {}
        return true;
    }

    /* ---------------- 组装 / 发送 ---------------- */
    function buildPayload(reason) {
        var ls = safeLS();
        if (!ls) return null;
        var data = {};
        var keys = watchKeys();
        for (var i = 0; i < keys.length; i++) {
            try {
                var v = ls.getItem(keys[i]);
                if (v !== null) data[keys[i]] = v;
            } catch (e) {}
        }
        if (!Object.keys(data).length) return null;
        return {
            app: 'm3u8-player-persist',
            schema: 1,
            clientId: clientId(),
            page: pageTag(),
            reason: reason || 'auto',
            href: location.href,
            tzOffset: new Date().getTimezoneOffset(),
            savedAt: new Date().toISOString(),
            data: data
        };
    }

    function rememberMeta(patch) {
        var ls = safeLS();
        if (!ls) return;
        var cur = {};
        try { cur = JSON.parse(ls.getItem(META_KEY) || '{}') || {}; } catch (e) { cur = {}; }
        for (var k in patch) if (Object.prototype.hasOwnProperty.call(patch, k)) cur[k] = patch[k];
        try { ls.setItem(META_KEY, JSON.stringify(cur)); } catch (e) {}
    }

    function push(reason, useBeacon) {
        if (state.restoring) return;
        if (isIncognito()) {
            state.lastError = 'incognito-skip';
            return;
        }
        // 播放时 localStorage 每几秒就变一次（进度、暂停点…），每次都推全量会把服务端写爆。
        // 关页面 / 切后台 / 手动，这三类属于"要落最后一份"，不受间隔限制。
        var forced = (reason === 'pagehide' || reason === 'beforeunload' || reason === 'manual');
        if (!forced && state.lastOk) {
            var since = Date.now() - state.lastOk;
            if (since < MIN_GAP) {
                state.dirty = true;
                schedule(MIN_GAP - since + 50);
                return;
            }
        }
        var payload = buildPayload(reason);
        if (!payload) return;
        var body = JSON.stringify(payload);

        if (useBeacon && W.navigator && navigator.sendBeacon) {
            try {
                var blob = new Blob([body], { type: 'application/json' });
                var ok = navigator.sendBeacon(API + '/snapshot', blob);
                if (ok) return;
            } catch (e) {}
        }
        if (state.inflight) { state.dirty = true; return; }
        state.inflight = true;

        var done = function (okFlag, info) {
            state.inflight = false;
            if (okFlag) {
                state.serviceOk = true;
                state.lastOk = Date.now();
                state.fails = 0;
                state.lastError = '';
                state.dirty = false;
                rememberMeta({ lastPushAt: new Date().toISOString(), serviceOk: true, lastError: '' });
            } else {
                state.serviceOk = false;
                state.fails++;
                state.lastError = info || 'push-failed';
                state.dirty = true;
                rememberMeta({ serviceOk: false, lastError: state.lastError, pending: true });
                if (W.console) console.warn('[ie-persist] 备份失败：' + state.lastError);
                var wait = Math.min(RETRY_MAX, 5000 * Math.pow(2, Math.min(5, state.fails)));
                schedule(wait);
            }
        };

        if (W.fetch) {
            W.fetch(API + '/snapshot', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: body,
                keepalive: body.length < 60000,
                cache: 'no-store'
            }).then(function (r) {
                return r.json().then(function (j) { return { ok: r.ok, j: j, status: r.status }; },
                    function () { return { ok: r.ok, j: null, status: r.status }; });
            }).then(function (res) {
                if (res.ok && res.j && res.j.ok) done(true);
                else done(false, 'HTTP ' + res.status + (res.j && res.j.error ? ':' + res.j.error : ''));
            }).catch(function (e) {
                done(false, (e && e.message) ? e.message : 'network');
            });
            return;
        }

        try {
            var x = new XMLHttpRequest();
            x.open('POST', API + '/snapshot', true);
            x.setRequestHeader('Content-Type', 'application/json');
            x.onload = function () {
                if (x.status >= 200 && x.status < 300) done(true);
                else done(false, 'HTTP ' + x.status);
            };
            x.onerror = function () { done(false, 'network'); };
            x.send(body);
        } catch (e) {
            done(false, (e && e.message) ? e.message : 'xhr-error');
        }
    }

    function schedule(delay) {
        if (state.restoring || state.quiet) return;
        if (state.timer) clearTimeout(state.timer);
        state.timer = setTimeout(function () {
            state.timer = 0;
            push('change');
        }, delay || DEBOUNCE);
    }

    function markDirty() {
        if (state.restoring) return;
        state.dirty = true;
        schedule(DEBOUNCE);
    }

    /* ---------------- 拦截写入 ---------------- */
    function patchStorage() {
        var proto = W.Storage && W.Storage.prototype;
        if (!proto || proto.__iePersistPatched) return;
        proto.__iePersistPatched = true;

        var rawSet = proto.setItem;
        var rawRemove = proto.removeItem;
        var rawClear = proto.clear;

        proto.setItem = function (k, v) {
            var r = rawSet.apply(this, arguments);
            try { if (this === W.localStorage && isWatched(k)) markDirty(); } catch (e) {}
            return r;
        };
        proto.removeItem = function (k) {
            var r = rawRemove.apply(this, arguments);
            try { if (this === W.localStorage && isWatched(k)) markDirty(); } catch (e) {}
            return r;
        };
        proto.clear = function () {
            var r = rawClear.apply(this, arguments);
            try { if (this === W.localStorage) markDirty(); } catch (e) {}
            return r;
        };
    }

    /* ---------------- 恢复提示 ---------------- */
    function showRestoredTip() {
        var info = state.restored;
        if (!info) return;
        var c = info.counts || {};
        var parts = [];
        if (c.favorites >= 0) parts.push('收藏 ' + c.favorites + ' 条');
        if (c.playHistory >= 0) parts.push('历史 ' + c.playHistory + ' 条');
        if (c.customLibrary > 0) parts.push('片库 ' + c.customLibrary + ' 组');
        if (!parts.length) parts.push(info.keys + ' 项数据');
        var txt = '已从磁盘备份恢复：' + parts.join('、') + '（备份于 ' + fmtTime(info.savedAt) + '）';

        var box = document.createElement('div');
        box.setAttribute('data-ie-persist-tip', '1');
        box.style.cssText = [
            'position:fixed', 'left:50%', 'bottom:26px', 'transform:translateX(-50%)',
            'z-index:2147483000', 'max-width:min(92vw,640px)', 'box-sizing:border-box',
            'padding:12px 16px', 'border-radius:12px', 'font:14px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif',
            'background:rgba(28,28,32,.96)', 'color:#f2f2f5', 'border:1px solid rgba(255,255,255,.14)',
            'box-shadow:0 8px 28px rgba(0,0,0,.45)', 'opacity:0', 'transition:opacity .25s ease'
        ].join(';');
        box.innerHTML = '<span style="color:#4ade80;font-weight:600">●</span> ' + txt;
        (document.body || document.documentElement).appendChild(box);
        requestAnimationFrame(function () { box.style.opacity = '1'; });
        setTimeout(function () {
            box.style.opacity = '0';
            setTimeout(function () { if (box.parentNode) box.parentNode.removeChild(box); }, 300);
        }, 9000);
    }

    /* ---------------- 启动 ---------------- */
    var restoredNow = false;
    try { restoredNow = bootRestore(); } catch (e) { if (W.console) console.warn('[ie-persist] 恢复失败', e); }

    patchStorage();

    try { clientId(); } catch (e) {}

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', function () { if (restoredNow) showRestoredTip(); });
    } else if (restoredNow) {
        setTimeout(showRestoredTip, 0);
    }

    // 首次基线：页面起来后推一次（服务端按内容哈希去重；只有结构变化才落新快照文件）
    setTimeout(function () { push('boot'); }, 2500);

    // 心跳：兜底补推（比如上次推失败、或页面长时间不产生写入）
    setInterval(function () {
        if (state.dirty || !state.lastOk) push('heartbeat');
    }, HEARTBEAT);

    // 离开 / 切后台：用 sendBeacon 保证发得出去
    W.addEventListener('pagehide', function () { push('pagehide', true); }, true);
    W.addEventListener('beforeunload', function () { push('beforeunload', true); }, true);
    document.addEventListener('visibilitychange', function () {
        if (document.visibilityState === 'hidden') push('hidden', true);
    });

    W.IEPersist = {
        version: VERSION,
        isWatched: isWatched,
        hasLocalData: hasLocalData,
        payload: function () { return buildPayload('manual'); },
        push: function (reason) { push(reason || 'manual'); },
        status: function () { return syncJson(API + '/status'); },
        snapshot: function (name, cb) {
            var url = API + '/snapshot' + (name ? '?name=' + encodeURIComponent(name) : '');
            if (typeof cb === 'function' && W.fetch) {
                W.fetch(url, { cache: 'no-store' }).then(function (r) { return r.json(); })
                    .then(cb).catch(function (e) { cb(null, e); });
                return null;
            }
            return syncJson(url);
        },
        state: function () {
            return {
                version: VERSION, dirty: state.dirty, serviceOk: state.serviceOk,
                lastOk: state.lastOk, lastError: state.lastError,
                restored: state.restored
            };
        }
    };
    W.__iePersist = W.IEPersist;
})();
