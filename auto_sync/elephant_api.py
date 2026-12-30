# -*- coding: utf-8 -*-
"""
elephant.xiangshangsl.com API 客户端（v1，2026-08-27）

- 拉取指定日期的 xlsx 文件
- 存到 E:\\Work\\Data\\订单\\出票总订单数据\\2026-XX-XX.xlsx
- Token / Vcode / Cookie 从 E:\\Work\\Documents\\凭据\\elephant_api.yaml 读

后续扩展点：
- token 过期告警（NO_ACCESS 时推送钉钉/飞书）
- 自动续 token（不推荐 - 风控风险）
- 分页（当前 size=16 但实测返回 1 页 = 1 天的全部订单 ~4000 行，不需要翻页）
"""
import re
import os
import sys
import time
import logging
from pathlib import Path
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, asdict

import requests

# 强制 stdout UTF-8 (避免 Windows PowerShell GBK 编码报错)
if sys.platform == 'win32':
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

CRED_PATH = r'E:\Work\Documents\凭据\elephant_api.yaml'
DATA_DIR = r'E:\Work\Data\订单\出票总订单数据'
BASE_URL = 'https://elephant.xiangshangsl.com/gateway/internation-ticket/order/page'

BJ_TZ = timezone(timedelta(hours=8))
log = logging.getLogger("auto_sync.elephant_api")


def _print(msg: str):
    """统一 print, 强制 UTF-8 (避免 PowerShell GBK 编码报错)"""
    try:
        sys.stdout.write(msg + "\n")
        sys.stdout.flush()
    except UnicodeEncodeError:
        # 降级: 用 replace 错误处理
        sys.stdout.write(msg.encode('ascii', 'replace').decode('ascii') + "\n")
        sys.stdout.flush()


@dataclass
class FetchResult:
    """fetch_day() 返回结构"""
    date: str            # '2026-08-27'
    success: bool
    skipped: bool = False    # 文件已存在且未 force
    xlsx_path: str = ''      # 保存路径
    xlsx_size: int = 0
    http_status: int = 0
    error_code: str = ''     # API 业务码, e.g. '-1'
    error_msg: str = ''      # API msg, e.g. 'NO_ACCESS'
    trace_id: str = ''
    duration_sec: float = 0.0
    error: str = ''          # 异常错误信息

    def to_dict(self) -> dict:
        return asdict(self)


def _read_creds() -> dict:
    """读 elephant_api.yaml 凭据。两行一组格式：field 名为行 N, 值行 N+1。"""
    if not os.path.exists(CRED_PATH):
        raise FileNotFoundError(f"凭据文件不存在: {CRED_PATH}")
    headers = {}
    lines = open(CRED_PATH, 'r', encoding='utf-8').read().splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].rstrip()
        m = re.match(r'^\s*([A-Za-z][\w-]*)\s*:\s*$', line)
        if m and i + 1 < len(lines):
            key = m.group(1)
            val = lines[i + 1].rstrip()
            headers[key] = val
            i += 2
        else:
            i += 1
    # requests 会自动处理这几个, 去掉避免冲突
    for k in ['Host', 'Connection', 'Accept-Encoding']:
        headers.pop(k, None)
    return headers


def _is_xlsx_response(content: bytes, content_type: str) -> bool:
    """校验响应是 xlsx（OpenXML = ZIP 格式, magic = PK\\x03\\x04）"""
    if content and content[:4] == b'PK\x03\x04':
        return True
    if 'spreadsheetml' in (content_type or '').lower():
        return True
    return False


def _signed_get(url: str, headers: dict, timeout: int = 30):
    """带网关签名头的 GET。

    2026-09-25：elephant 网关新增 SIGNATURE_REQUIRED 风控层，业务接口必须带
    X-Request-Signature 等头（实现见 gateway_signature.py），静态 header 不再够用。
    403 SIGNATURE_CLIENT_INVALID（clientId 过期/失效）时强制重注册并重试一次。
    """
    from .gateway_signature import signed_headers, ensure_registered
    h = dict(headers)
    h.update(signed_headers(url))
    r = requests.get(url, headers=h, timeout=timeout)
    if r.status_code == 403:
        try:
            if r.json().get('code') == 'SIGNATURE_CLIENT_INVALID':
                ensure_registered(force=True)
                h = dict(headers)
                h.update(signed_headers(url))
                r = requests.get(url, headers=h, timeout=timeout)
        except Exception:
            pass
    return r


# ============================================================
# v2.1（2026-08-31）：Token 登录轮换自动恢复
#
# 背景：elephant 改为每次登录轮换一对新 Token+Vcode，旧值立即作废，
#   手动从 DevTools 复制凭据注定过期（2026-08-27 起自动拉取连续失败的根因）。
# 方案：NO_ACCESS 时扫描 Chrome localStorage（明文 LevelDB），取页面当前
#   生效的 token/vcode，逐对重放验证，成功后写回凭据文件并继续本次请求。
#   浏览器保持登录 → 自动拉取自愈，不再需要人工抓凭据。
# ============================================================
CHROME_LDB_GLOB = r'C:\Users\admin\AppData\Local\Google\Chrome\User Data\*\Local Storage\leveldb\*'
_ELEPHANT_ORIGIN = 'elephant.xiangshangsl.com'


def _looks_like_token(v: str) -> bool:
    """真 token/vcode 是混合大小写+数字的 base62；过滤 md5(hex)/扩展 id 等纯小写噪声。"""
    return bool(re.search(r'[A-Z]', v) and re.search(r'[a-z]', v) and re.search(r'[0-9]', v))


def _read_chrome_token_pairs() -> list:
    """扫描 Chrome 各 profile 的 localStorage LevelDB，返回 elephant 的 (token, vcode) 候选。

    LevelDB 的 .log 是追加写（文件内越靠后越新），.log 本身比 .ldb（已压实）新，
    按 ".log 优先 + mtime 新者优先" 排序，让最新登录的配对排在前面。
    """
    from glob import glob as _glob
    files = []
    for fp in _glob(CHROME_LDB_GLOB):
        if not os.path.isdir(fp):
            files.append(fp)
    files.sort(key=lambda p: (not p.endswith('.log'), os.path.getmtime(p)))

    pairs = []
    seen = set()
    for fp in files:
        try:
            with open(fp, 'rb') as f:
                text = f.read().decode('utf-8', errors='ignore')
        except OSError:
            continue
        # v2.4（2026-09-22）：.ldb 压实块经 Snappy 压缩后，origin 字符串常被拆碎
        # （实测 origin 完整出现 0 次但 use-token/vcode 键仍可读），导致扫不出
        # 候选。改为 origin 或 use-token 任一命中即入窗；其他网站的 use-token
        # 候选无害——_refresh_creds_from_chrome 会逐对发请求验证，错的自然被淘汰。
        if _ELEPHANT_ORIGIN not in text and 'use-token' not in text:
            continue
        # 锚点取 start()：use-token 自身的 'token' 键也要留在窗口内
        # （否则 token 值在锚点后、vcode 键前，token 键被吞导致配不上对）
        anchors = [m.start() for m in re.finditer(re.escape(_ELEPHANT_ORIGIN), text)]
        anchors += [m.start() for m in re.finditer(r'use-token', text)]
        for aend in anchors:
            window = text[aend:aend + 800]
            toks, vcos, pos = [], [], 0
            while True:
                km = re.search(r'(vcode|token)', window[pos:])
                if not km:
                    break
                seg = window[pos + km.end():pos + km.end() + 120]
                vm = re.search(r'[A-Za-z0-9]{32}', seg)
                if vm:
                    (toks if km.group(1) == 'token' else vcos).append(vm.group(0))
                    pos += km.end() + vm.end()
                else:
                    pos += km.end() + 10
            toks = [t for t in toks if _looks_like_token(t)]
            vcos = [v for v in vcos if _looks_like_token(v)]
            if toks and vcos and toks[0] not in seen:
                seen.add(toks[0])
                pairs.append((toks[0], vcos[0]))
    return pairs


def _save_creds_yaml(token: str, vcode: str):
    """把新的 token/vcode 按两行一组格式写回凭据文件（只动 Token/Vcode/Cookie 三行）。"""
    with open(CRED_PATH, encoding='utf-8') as f:
        lines = f.read().splitlines()
    i = 0
    while i < len(lines):
        m = re.match(r'^\s*([A-Za-z][\w-]*)\s*:\s*$', lines[i])
        if m and i + 1 < len(lines):
            key = m.group(1)
            if key == 'Token':
                lines[i + 1] = token
            elif key == 'Vcode':
                lines[i + 1] = vcode
            elif key == 'Cookie' and 'token=' in lines[i + 1]:
                lines[i + 1] = re.sub(r'token=[^;]*', f'token={token}', lines[i + 1])
        i += 1
    with open(CRED_PATH, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines) + '\n')


def _refresh_creds_from_chrome(url: str, timeout: int = 20):
    """从 Chrome localStorage 找当前 token/vcode，逐对验证，成功者写回凭据文件。

    Returns: 验证通过的新 headers dict；失败返回 None。
    """
    pairs = _read_chrome_token_pairs()
    if not pairs:
        log.info("Chrome localStorage 未找到 elephant token（浏览器可能未登录 elephant）")
        return None
    base = _read_creds()  # 保留 Referer/UA/Regiontype 等其余 header
    for tok, vco in pairs[:4]:
        h = dict(base)
        h['Token'] = tok
        h['Vcode'] = vco
        h['Cookie'] = f'token={tok}'
        try:
            r = _signed_get(url, h, timeout=timeout)
        except Exception:
            continue
        if r.status_code == 200 and _is_xlsx_response(r.content, r.headers.get('Content-Type', '')):
            try:
                _save_creds_yaml(tok, vco)
                log.info(f"凭据自动恢复成功: token={tok[:6]}...{tok[-4:]} vcode={vco[:6]}...{vco[-4:]}（已写回凭据文件）")
            except Exception as e:
                log.warning(f"凭据验证通过但写回文件失败: {e}（本次请求仍用新凭据继续）")
            return h
    log.info(f"Chrome localStorage 的 {min(len(pairs), 4)} 对 token 候选均未通过验证（可能需要重新登录 elephant）")
    return None


def fetch_day(date_str: str, *, force: bool = False, timeout: int = 90) -> FetchResult:
    """拉指定日期的 xlsx 到 DATA_DIR.

    Args:
        date_str: 'YYYY-MM-DD' 格式
        force: True 时即使文件已存在也覆盖

    Returns:
        FetchResult
    """
    # 2026-12-30：xlsx 通道关闭时兜底跳过（防其他脚本直接调 fetch_day）
    from .config import xlsx_channel_enabled
    if not xlsx_channel_enabled():
        return FetchResult(date=date_str, success=True, skipped=True,
                           error="xlsx 通道已关闭")
    t0 = time.time()
    target = Path(DATA_DIR) / f'{date_str}.xlsx'

    # 1. 已存在且不 force → 跳过
    if target.exists() and not force:
        return FetchResult(
            date=date_str,
            success=True,
            skipped=True,
            xlsx_path=str(target),
            xlsx_size=target.stat().st_size,
            duration_sec=time.time() - t0,
        )

    # 2. 读凭据
    try:
        headers = _read_creds()
    except Exception as e:
        return FetchResult(date=date_str, success=False, error=f"读凭据失败: {e}",
                           duration_sec=time.time() - t0)

    # 3. 发请求（v2.1：NO_ACCESS 时自动从 Chrome localStorage 恢复凭据后重试一次）
    url = f'{BASE_URL}?orderTime={date_str}+00:00:00,{date_str}+23:59:59&page=1&size=16&derive=true'
    tried_refresh = False
    # v2.4（2026-10-23）：导出接口早高峰偶发慢（10-23 实测 42s 才返回，30s 超时误报失败），
    # timeout 默认调到 90s；网络类异常（读超时/连接失败）重试一次再放弃
    net_tried = 0

    while True:
        try:
            r = _signed_get(url, headers, timeout=timeout)
        except Exception as e:
            if net_tried < 1 and type(e).__name__ in ('ReadTimeout', 'ConnectTimeout', 'ConnectionError'):
                net_tried += 1
                _print(f"[!] {type(e).__name__} → 网络抖动，重试一次 ...")
                continue
            # 签名层异常（注册失败等）不算网络失败，但也无路可走，原样返回错误
            return FetchResult(date=date_str, success=False, error=f"请求失败: {type(e).__name__}: {e}",
                               duration_sec=time.time() - t0)

        # 4. 校验
        if r.status_code != 200:
            return FetchResult(
                date=date_str, success=False, http_status=r.status_code,
                error=f"HTTP {r.status_code}", duration_sec=time.time() - t0,
            )

        content_type = r.headers.get('Content-Type', '')
        if _is_xlsx_response(r.content, content_type):
            break  # 拿到 xlsx，去写文件

        # 可能是业务错误响应（JSON 格式）
        try:
            j = r.json()
        except Exception:
            return FetchResult(
                date=date_str, success=False, http_status=r.status_code,
                error=f"响应非 xlsx: {r.content[:200]!r}", duration_sec=time.time() - t0,
            )

        error_msg = str(j.get('msg', ''))
        if error_msg == 'NO_ACCESS' and not tried_refresh:
            tried_refresh = True
            _print("[!] NO_ACCESS → 尝试从 Chrome localStorage 自动恢复凭据...")
            refreshed = _refresh_creds_from_chrome(url, timeout=timeout)
            if refreshed:
                headers = refreshed
                continue  # 用新凭据重放本请求
            _print("[!] 自动恢复失败（浏览器可能未登录 elephant，或需人工处理）")

        return FetchResult(
            date=date_str, success=False, http_status=r.status_code,
            error_code=str(j.get('code', '')),
            error_msg=error_msg,
            trace_id=str(j.get('traceId', '')),
            error=f"业务码 {j.get('code')}: {j.get('msg')} (traceId={j.get('traceId')})",
            duration_sec=time.time() - t0,
        )

    # 5. 写文件
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(r.content)
    except Exception as e:
        return FetchResult(date=date_str, success=False,
                           error=f"写文件失败: {e}", duration_sec=time.time() - t0)

    return FetchResult(
        date=date_str, success=True, xlsx_path=str(target),
        xlsx_size=len(r.content), http_status=200,
        duration_sec=time.time() - t0,
    )


def fetch_recent(days: int = 7, *, force: bool = False, include_today: bool = False) -> list:
    """拉最近 N 天（默认不含今天）的 xlsx.

    v2.3（2026-09-22）：默认从**昨天**往前拉 N 天，**不拉今天**。
    背景：每天 8:30 拉的"今天"只有凌晨几小时的数据（当天订单还没发生完），
    即使次日强制重拉覆盖，看板当天也会先展示一个偏小的数（9/16、9/18、9/21
    实测仅 450~530 行，正常 ~4000 行/天）。业务口径：8:30 只需要昨天的完整数据。
    include_today=True 可恢复旧行为（一般只在手动补数时用）。
    """
    today = datetime.now(BJ_TZ)
    results = []
    start_i = 0 if include_today else 1
    for i in range(start_i, start_i + days):
        # include_today=False: i=1 → 昨天, i=2 → 前天, ...
        d = today - timedelta(days=i)
        # v2.2（2026-09-03，v2.3 后仅对昨天生效）：昨天的文件强制重拉。
        # 背景：昨天若曾被"含今天"模式拉过部分数据（450~530 行），文件已存在
        # 会被 skip 永不更新 → 次日 8:30 用完整版覆盖。更早的天保持不变。
        force_yesterday = force or (i == 1)
        r = fetch_day(d.strftime('%Y-%m-%d'), force=force_yesterday)
        results.append(r)
        _print(f"  {r.date}: {'skip' if r.skipped else 'ok' if r.success else 'FAIL'} "
               f"{r.xlsx_path or r.error}")
    return results


if __name__ == '__main__':
    # 命令行测试: python elephant_api.py 2026-08-26
    import sys
    logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(name)s] %(message)s')
    if len(sys.argv) > 1:
        # 拉指定日期
        r = fetch_day(sys.argv[1], force='--force' in sys.argv)
    else:
        # 默认拉今天
        r = fetch_day(datetime.now(BJ_TZ).strftime('%Y-%m-%d'), force='--force' in sys.argv)
    print('\n=== FetchResult ===')
    for k, v in r.to_dict().items():
        if k in ('xlsx_path',) and v:
            print(f'  {k}: {v}')
        else:
            print(f'  {k}: {v!r}')
