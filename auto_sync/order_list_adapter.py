# -*- coding: utf-8 -*-
"""接口取数适配层（2026-12-19）：把 employee-query order-list 的 JSONL
转换成 gen_dashboard_data.py 期望的 raw/YYYY-MM-DD.parquet（66 列同构）。

为什么做这个
------------
原管道：elephant 导出 xlsx -> DATA_DIR -> sync_raw() -> raw/*.parquet -> gen
接口通道：GET /api/employee-query/v1/international/order-list（app-auth-v1 签名）
          -> 46 字段脱敏 JSONL -> 本模块映射 -> raw/YYYY-MM-DD.parquet -> gen

关键点：**gen 一行都不用改**。sync_raw() 只遍历 DATA_DIR 的 xlsx 做增量转换，
load_all() 直接读 raw 下所有 parquet，且 _file_date 来自文件名。
所以只要本模块产出与原 xlsx 同构的 parquet，整条 `gen -> commit+push -> 锚点`
链路原样复用；某天日后 xlsx 恢复落地，sync_raw() 会按 mtime 自然覆盖接口版
（明文 xlsx 优先），可随时回退到旧通道。

字段契约（务必记住）
--------------------
* `订单号` 必须用 `orderId`（雪花ID，唯一稳定）。**绝不能用 `maskedOrderNo`**：
  脱敏只留后 4 位，12-13 实测 3117 单仅 1551 个唯一值，会让
  dedup_master_orders() 把不同订单误去重掉一半。
* `平台状态` 用 `platformStatus`，其取值（出票完成/已完成/已出票/TICKET_OK/
  ISSUE_FINISH/VALID_TICKET_FAIL/ticket...）本来就在 gen 的 SUCCESS_STATUSES 里，
  不需要额外归一化。
* `最后锁定人` gen 只判空：maskedHandlerId 非空 或 handlingMode=人工处理 -> 非空。
* `第一次失败原因` 优先长文本 firstFailureReasonText（C 路径关键字在其中），
  `失败原因` 优先 failureReasonText。
* `订单拆分` 由接口 `split` bool 映射（原 xlsx 中 1=拆分单父行，约 9.3%），
  `订单拆分号` 取 `parentOrderId`；接口一行一订单、无同日父子行，
  dedup 每组仅一行，等价于不去重（与 1779a5d 口径兼容）。
* 时间统一 "YYYY-MM-DD HH:MM:SS"（接口 ISO 的 T 换空格、截断到秒）。

用法
----
  python -m auto_sync.order_list_adapter --date 2026-12-13
  python -m auto_sync.order_list_adapter --days 10          # 含昨天倒推 N 天
  python -m auto_sync.order_list_adapter --date 2026-12-13 --dry-run
凭据：E:/Work/Documents/凭据/employee_query.yaml 的 order_list_AppKey/AppSecret
      （不硬编码、不入库），也可用环境变量 ORDER_LIST_APP_KEY/SECRET 覆盖。
"""
import os, sys, json, time, hashlib, hmac, secrets, http.client, datetime, argparse

import pandas as pd

# ---------------------------------------------------------------- 配置
CRED_PATH = r"E:\Work\Documents\凭据\employee_query.yaml"
HOST = "open.xiangshangsl.com"
PATH = "/api/employee-query/v1/international/order-list"
SNOWFLAKE_EPOCH = 1288834974657  # orderId 雪花ID纪元；(ts_ms - epoch) << 22 与 createdAt 对齐
PROJ_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW_DIR = os.path.join(PROJ_ROOT, "raw")
JSONL_DIR = os.path.join(r"E:\Work\Tools\_workbench", "order_list_data")
LIMIT = 100  # 接口硬上限，101 起 400

# 与 raw/2026-11-30.parquet 完全一致的 66 列（顺序也一致）
COLUMNS = [
    "订单ID", "平台", "订单号", "是否重复", "重复订单分类", "订单拆分", "是否合单",
    "订单拆分号", "平台状态", "航程类型", "产品类型", "订单状态", "PNR", "创建时间",
    "支付时间", "支付账号id", "支付简称", "利润", "订单类型", "留单日志", "票号信息",
    "航司编码信息", "最后锁定人", "出票订单号", "订单状态.1", "采购类型", "采购渠道",
    "采购方式", "支付渠道", "订单备注", "辅营订单号", "失败原因", "第一次失败原因",
    "最新截止日期", "出票账号", "出票密码", "总收款", "支付金额", "平台时间", "进单时长",
    "政策代码", "平台产品类型", "最晚处理时限", "是否启用抢票", "客票查询结果",
    "客票查询时间", "上一次获取票号时间", "取票时长", "自动出票规则id", "航空公司列表",
    "出发机场列表", "到达机场列表", "航班号列表", "航班日期列表", "平台舱位列表",
    "进单余位列表", "实时舱位列表", "实时余位列表", "航段序列列表", "乘客信息列表",
    "证件信息", "乘客数量", "起飞时间列表", "到达时间列表", "促销码", "政策留单备注",
]
STR_COLS = [c for c in COLUMNS if c not in (
    "订单ID", "订单拆分", "是否合单", "订单拆分号", "订单状态", "利润", "订单类型",
    "总收款", "支付金额", "是否启用抢票", "自动出票规则id", "乘客数量", "促销码",
)]
INT_COLS = {"订单ID": 0, "订单拆分": 1, "是否合单": 0, "订单拆分号": 0, "乘客数量": 1}
FLOAT_COLS = {"订单状态", "利润", "订单类型", "总收款", "支付金额", "是否启用抢票",
              "自动出票规则id", "促销码"}


# ---------------------------------------------------------------- 凭据与签名
def _read_creds():
    key = os.environ.get("ORDER_LIST_APP_KEY", "")
    sec = os.environ.get("ORDER_LIST_APP_SECRET", "")
    if key and sec:
        return key, sec
    with open(CRED_PATH, encoding="utf-8") as f:
        text = f.read()
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("order_list_AppKey:"):
            key = line.split(":", 1)[1].strip()
        elif line.startswith("order_list_AppSecret:"):
            sec = line.split(":", 1)[1].strip()
    if not key or not sec:
        raise RuntimeError("凭据缺失: %s 中 order_list_AppKey/AppSecret" % CRED_PATH)
    return key, sec


def _parse_http_date(s):
    """把响应头 Date（IMF-fixdate）解析成 epoch 秒；失败返回 None"""
    try:
        from email.utils import parsedate_to_datetime
        return parsedate_to_datetime(s).timestamp()
    except Exception:
        return None


_CLOCK_OFFSET = None  # 服务器时间 - 本机时间（秒），懒加载


def _measure_clock_offset():
    """用网关响应头 Date 估算本机时钟偏差。

    背景（2026-12-29 实测）：本机时钟比服务器快约 36 秒，签名时间戳窗口约 ±30 秒，
    `X-App-Timestamp` 用本机时间会被判 401「应用请求签名无效」，看起来像密钥失效。
    这里量一次偏移，签名时用 `time.time() + offset`，避免受本机时钟漂移影响。
    """
    global _CLOCK_OFFSET
    t0 = time.time()
    try:
        conn = http.client.HTTPSConnection(HOST, timeout=15)
        try:
            conn.request("GET", PATH + "?limit=1")
            r = conn.getresponse()
            r.read()
            server_ts = _parse_http_date(r.getheader("Date"))
        finally:
            conn.close()
    except Exception:
        return 0.0
    if server_ts is None:
        return 0.0
    _CLOCK_OFFSET = server_ts - (t0 + time.time()) / 2.0
    return _CLOCK_OFFSET


def _sign(app_key, secret, method, host, path_query, body=b""):
    offset = _CLOCK_OFFSET if _CLOCK_OFFSET is not None else 0.0
    ts = str(int(time.time() + offset))
    nonce = secrets.token_urlsafe(24)
    body_hash = hashlib.sha256(body).hexdigest()
    canonical = chr(10).join(("app-auth-v1", app_key, method.upper(), host.lower(),
                              path_query, body_hash, "", ts, nonce))
    sig = hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()
    return {"Host": host, "X-App-Key": app_key, "X-App-Timestamp": ts,
            "X-App-Nonce": nonce, "X-App-Signature": sig}


def request(path_query, timeout=60):
    key, sec = _read_creds()
    if _CLOCK_OFFSET is None:
        _measure_clock_offset()
    for attempt in (1, 2):
        conn = http.client.HTTPSConnection(HOST, timeout=timeout)
        try:
            conn.request("GET", path_query, body=b"", headers=_sign(key, sec, "GET", HOST, path_query))
            r = conn.getresponse()
            body = r.read().decode("utf-8", "replace")
        finally:
            conn.close()
        # 401 可能是时钟偏移漂移：重测偏差后再试一次
        if r.status == 401 and attempt == 1:
            _measure_clock_offset()
            continue
        return r.status, body
    return r.status, body


# ---------------------------------------------------------------- 按日拉取
def day_after_id(day):
    """按 GMT+8 自然日 00:00 构造起始 afterId，直接跳到目标日（雪花ID实现细节）"""
    tz = datetime.timezone(datetime.timedelta(hours=8))
    start = datetime.datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=tz)
    return ((int(start.timestamp() * 1000) - SNOWFLAKE_EPOCH) << 22), start.strftime("%Y-%m-%dT00:00:00")


def fetch_day_rows(day, quiet=False, max_pages=200):
    """拉某创建日全天订单，返回 list[dict]（不含本地辅助字段）"""
    after, _ = day_after_id(day)
    next_marker = day_after_id(
        (datetime.datetime.strptime(day, "%Y-%m-%d") + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    )[1]
    rows, pages, errors = [], 0, 0
    t0 = time.time()
    while pages < max_pages:
        # nextAfterId 由接口以字符串返回（雪花ID防JS精度丢失），起始 afterId 是 int，统一用 %s
        q = "%s?limit=%d&afterId=%s" % (PATH, LIMIT, after)
        try:
            st, body = request(q)
        except Exception as e:
            errors += 1
            if errors <= 3:
                time.sleep(5 * errors)
                continue
            raise RuntimeError("%s 请求异常: %s" % (day, e))
        if st != 200:
            errors += 1
            if st in (429, 503) and errors <= 5:
                time.sleep(10 * errors)
                continue
            raise RuntimeError("%s HTTP %d: %s" % (day, st, body[:200]))
        d = json.loads(body)
        data = d.get("data") or {}
        batch = data.get("rows") or []
        nxt = data.get("nextAfterId")
        # 接口无日期参数，靠 createdAt 字符串与次日 00:00 比较裁掉越界页
        keep = [r for r in batch if str(r.get("createdAt", "")) < next_marker]
        overflow = len(keep) < len(batch)
        rows.extend(keep)
        pages += 1
        errors = 0
        after = nxt
        if not quiet and (pages % 20 == 0 or nxt is None):
            print("  [拉] %s 第%d页 / 累计%d单 / %.0fs" % (day, pages, len(rows), time.time() - t0))
        if overflow or nxt is None or not batch:
            break
        time.sleep(0.15)
    if not quiet:
        print("  [拉] %s 完成 %d 单 / %d 页 / %.0fs" % (day, len(rows), pages, time.time() - t0))
    return rows


# ---------------------------------------------------------------- 字段映射
def _fmt_time(x):
    """ISO '2026-12-13T00:00:06' -> '2026-12-13 00:00:06'；空 -> ''"""
    if x is None:
        return ""
    s = str(x).strip()
    if not s:
        return ""
    return s.replace("T", " ")[:19]


def _s(x):
    return "" if x is None else str(x)


def _num(x):
    if x is None or x == "":
        return None
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _join(seq):
    return ",".join(_s(x) for x in seq if x is not None and str(x).strip() != "")


def _seg_list(r, key):
    return [s.get(key) for s in (r.get("segments") or [])]


def to_frame(rows):
    """46 字段接口行 -> 66 列同构 DataFrame"""
    out = []
    for r in rows:
        segs = r.get("segments") or []
        pas = r.get("passengers") or []
        tks = r.get("tickets") or []
        oid = _s(r.get("orderId"))
        carrier = _s(r.get("carrier"))
        # 锁定人：gen 只判空；脱敏锁定人 或 人工处理 均视为"有人锁"
        handler = _s(r.get("maskedHandlerId")).strip()
        lock = handler or ("人工处理" if r.get("handlingMode") == "人工处理" else "")
        # 票号信息 / 航司编码信息：沿用 姓名|序号|值 结构（均为脱敏值）
        names = [_s(p.get("maskedName")) for p in pas]
        ticket_str = _join(["%s|%s|%s" % (names[i] if i < len(names) else "",
                                           _s(t.get("segmentNo") or i + 1),
                                           _s(t.get("maskedTicketNumber")))
                            for i, t in enumerate(tks)])
        record_str = _join(["%s|%s|%s" % (names[i] if i < len(names) else "",
                                           _s(t.get("segmentNo") or i + 1),
                                           _s(t.get("maskedAirlineRecordNo")))
                            for i, t in enumerate(tks)])
        reason = _s(r.get("failureReasonText")) or _s(r.get("failureReason"))
        first_reason = _s(r.get("firstFailureReasonText")) or _s(r.get("firstFailureReason"))
        is_split = bool(r.get("split"))
        d = {
            "订单ID": int(oid) if oid.isdigit() else 0,
            "平台": _s(r.get("platformName")),
            "订单号": oid,                      # ← 必须是 orderId，不能用 maskedOrderNo
            "是否重复": "重复" if r.get("repeated") else "正常",
            "重复订单分类": "",
            # 原 xlsx 中 订单拆分=1 表示拆分单父行(约9.3%)，接口 split bool 与之对应；
            # 若全填 1 会让 order_analysis.split 虚高到 100%
            "订单拆分": 1 if is_split else 0,
            "是否合单": 1 if r.get("merged") else 0,
            "订单拆分号": _s(r.get("parentOrderId")) or "0",
            "平台状态": _s(r.get("platformStatus")),
            "航程类型": _s(r.get("flightType")),
            "产品类型": "",
            "订单状态": None,
            "PNR": _s(r.get("maskedPnr")),
            "创建时间": _fmt_time(r.get("createdAt")),
            "支付时间": _fmt_time(r.get("paidAt")),
            "支付账号id": "",
            "支付简称": "",
            "利润": _num(r.get("profit")),
            "订单类型": None,
            "留单日志": "",
            "票号信息": ticket_str,
            "航司编码信息": record_str,
            "最后锁定人": lock,
            "出票订单号": "",
            "订单状态.1": "留单订单" if r.get("hasRetainLog") else "",
            "采购类型": "",
            "采购渠道": _s(r.get("purchaseChannel")),
            "采购方式": "",
            "支付渠道": _s(r.get("paymentChannel")),
            "订单备注": "",
            "辅营订单号": "",
            "失败原因": reason,
            "第一次失败原因": first_reason,
            "最新截止日期": _fmt_time(r.get("issuingDeadline")),
            "出票账号": "",
            "出票密码": "",
            "总收款": _num(r.get("collection")),
            "支付金额": _num(r.get("paymentAmount")),
            "平台时间": _fmt_time(r.get("platformAt")),
            "进单时长": "",
            "政策代码": _s(r.get("policyCode")),
            "平台产品类型": "",
            "最晚处理时限": "",
            "是否启用抢票": None,
            "客票查询结果": _s(r.get("ticketSearchResult")),
            "客票查询时间": _fmt_time(r.get("ticketSearchAt")),
            "上一次获取票号时间": _fmt_time(r.get("lastTicketAt")),
            "取票时长": "",
            "自动出票规则id": None,
            "航空公司列表": carrier,
            "出发机场列表": _join(_seg_list(r, "departureAirport")),
            "到达机场列表": _join(_seg_list(r, "arrivalAirport")),
            "航班号列表": _join(_seg_list(r, "flightNo")),
            "航班日期列表": _join(_seg_list(r, "flightDate")),
            "平台舱位列表": _join(_seg_list(r, "orderedCabin")),
            "进单余位列表": "",
            "实时舱位列表": _join(_seg_list(r, "currentCabin")),
            "实时余位列表": "",
            "航段序列列表": _join(["去程" if i == 0 else "返程" for i in range(len(segs))]),
            "乘客信息列表": _join(names),
            "证件信息": "",
            "乘客数量": int(r.get("passengerCount") or 0),
            "起飞时间列表": _join([_fmt_time(s.get("departureAt")) for s in segs]),
            "到达时间列表": _join([_fmt_time(s.get("arrivalAt")) for s in segs]),
            "促销码": None,
            "政策留单备注": "",
        }
        # 拆单父ID 仅留作调试线索，不写进 66 列（gen 不消费）
        out.append(d)
    df = pd.DataFrame(out, columns=COLUMNS)
    for c in STR_COLS:
        df[c] = df[c].fillna("").astype(str)
    for c, default in INT_COLS.items():
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(default).astype("int64")
    for c in FLOAT_COLS:
        df[c] = pd.to_numeric(df[c], errors="coerce").astype("float64")
    return df


# ---------------------------------------------------------------- 落地
def write_day_parquet(day, rows=None, force=False, dry_run=False):
    """拉数 -> 映射 -> 写 raw/{day}.parquet；返回 (状态, 行数, 路径)"""
    path = os.path.join(RAW_DIR, "%s.parquet" % day)
    if os.path.exists(path) and not force:
        return "skip", 0, path
    if rows is None:
        rows = fetch_day_rows(day)
    if not rows:
        return "empty", 0, path
    df = to_frame(rows)
    os.makedirs(RAW_DIR, exist_ok=True)
    os.makedirs(JSONL_DIR, exist_ok=True)
    if dry_run:
        return "dry", len(df), path
    # 原子写：先临时文件再替换，避免 gen 并发读到半截文件
    tmp = path + ".tmp"
    df.to_parquet(tmp, index=False)
    os.replace(tmp, path)
    # 同时留一份原始 JSONL 便于回溯/对账（工作台目录，不入库）
    with open(os.path.join(JSONL_DIR, "orders_%s.jsonl" % day), "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return "ok", len(df), path


def fetch_days(days, include_today=False, force=False, dry_run=False, quiet=False):
    """倒推 N 天（默认只到昨天）批量落地"""
    bj = datetime.timezone(datetime.timedelta(hours=8))
    today = datetime.datetime.now(bj).date()
    start = today if include_today else today - datetime.timedelta(days=1)
    targets = [(start - datetime.timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days)]
    results = []
    for day in sorted(targets):
        st, n, p = write_day_parquet(day, force=force, dry_run=dry_run)
        results.append((day, st, n, p))
        if not quiet:
            print("[适配层] %s %s %s" % (day, st, ("%d 单" % n) if n else ""))
    return results


def main():
    ap = argparse.ArgumentParser(description="order-list 接口 -> raw parquet 适配层")
    ap.add_argument("--date", help="指定创建日 YYYY-MM-DD")
    ap.add_argument("--days", type=int, default=0, help="倒推 N 天（默认只到昨天）")
    ap.add_argument("--today", action="store_true", help="--days 时包含今天")
    ap.add_argument("--force", action="store_true", help="覆盖已存在的 parquet")
    ap.add_argument("--dry-run", action="store_true", help="只拉取+映射不落盘")
    a = ap.parse_args()
    if a.date:
        st, n, p = write_day_parquet(a.date, force=a.force, dry_run=a.dry_run)
        print("[适配层] %s %s %s -> %s" % (a.date, st, "%d 单" % n if n else "", p))
    elif a.days:
        fetch_days(a.days, include_today=a.today, force=a.force, dry_run=a.dry_run)
    else:
        ap.error("需指定 --date 或 --days")


if __name__ == "__main__":
    main()
