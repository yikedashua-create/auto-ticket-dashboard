# -*- coding: utf-8 -*-
"""
dashboard_v5 数据生成器：按月聚合 + 维度下钻。
输出 dashboard_data.json（前端直接吃），结构：
  {
    "months": {
      "2026-05": { ... 全部聚合数据 ... },
      "2026-06": { ... }
    },
    "available_months": ["2026-05", "2026-06"],
    "current_month": "2026-05"
  }

用法：
  python gen_dashboard_data.py                 # 跑所有月（自动扫）
  python gen_dashboard_data.py --month 2026-06  # 只跑 6 月
  python gen_dashboard_data.py --month all      # 显式跑全部
"""
import os, warnings
# 2026-10-15：锁定 BLAS 单线程。gen 曾每月数次在 numpy _multiarray_umath
# 原生层 0xc0000005 崩溃（事件日志 10-05/06/10/12/15 共 5 次，均在聚合阶段，
# Python 层无异常无日志、任务静默失败），单线程跑后 10-15 复跑成功。
# 必须在 import pandas/numpy 之前设置才生效。
# 2026-11-03：setdefault 改为强制覆盖——11-04 17:25 崩溃复发（事件日志
# APPCRASH _multiarray_umath c0000005），setdefault 在环境变量已存在时不生效，
# 必须无条件单线程。
for _v in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ[_v] = "1"
# 2026-11-03：压掉 openpyxl "Workbook contains no default style" UserWarning——
# 11-04 崩溃时 stderr 末尾 500 字全被该警告占据，真实错误被淹没无法取证
warnings.filterwarnings("ignore", message="Workbook contains no default style")
import pandas as pd
import re, json, glob, argparse, time
from datetime import datetime
from collections import defaultdict, Counter

DATA_DIR = r"E:\Work\Data\订单\出票总订单数据"
# v10（2026-06-22）：输出到脚本所在目录，Streamlit Cloud / 本地都能直接读到
OUT_DIR = os.path.dirname(os.path.abspath(__file__))
# v10.13（2026-06-29）：分层存储架构
# - raw/     不可变 parquet（append-only，xlsx 落地后转一次）
# - monthly/ 按月聚合 json（可重建，改族规则时只重算当月）
# - dashboard_data.json 顶层 KB 级索引（跨月汇总 + 月度索引）
RAW_DIR = os.path.join(OUT_DIR, "raw")
MONTHLY_DIR = os.path.join(OUT_DIR, "monthly")

# 出票成功状态（用于路径切分）
# 关键：VALID_TICKET_FAIL 名字带"FAIL"但实际是"出票完成"（2026-06-13 用户指正）
# 关键：ticket 是航班管家国际的特殊"出票完成"状态码（2026-06-13 排查确认，订单状态.1=已完结，票号齐全）
SUCCESS_STATUSES = {"已出票", "TICKET_OK", "已完成", "出票完成", "ISSUE_FINISH", "VALID_TICKET_FAIL", "ticket"}
MANUAL_KEY = "手工政策转人工并派单"

# 留单状态：v7 起不再单独成 E 路径，直接进 D（兜底）
# 仅留作参照（订单状态.1=留单订单）
HOLD_STATUS = "留单订单"

# ---- 主单去重口径补充（2026-12-30 部门对齐口径，用户拍板） ----
# ① 拆单子单不计入订单总数：接口段（2026-12-09 起）拆出的子单是独立订单号，
#    订单拆分号=父单号且指向现存订单 → 派生单，剔除只留根单；
#    （xlsx 段父子同号、靠既有同号聚合合并；找不到父单的 15 行保留）
# ② 合单结果单不计入订单总数：平台命中合单结果平台 → 剔除，只统计原单；
#    目前唯一平台「国际小象合单」，后续新增平台在此追加；
#    平台名含关键字「合单」兜底（新平台按命名规范自动识别）
# 可用函数参数 exclude_split_children / exclude_merge_results 单独关掉做旧口径对照
MERGE_RESULT_PLATFORMS = ("国际小象合单",)
MERGE_RESULT_KEYWORD = "合单"
DEDUP_EXCLUDE_SPLIT_CHILDREN = True
DEDUP_EXCLUDE_MERGE_RESULTS = True
_EMPTY_XH_TOKENS = {"", "0", "0.0", "nan", "None"}

# ---- 出票总量口径（2026-12-31 部门对齐，用户拍板上线） ----
# 失效总量：平台状态属于「拒绝出票」或取消类（字面 4 态）的原单；待撤回/未出票不算失效。
INVALID_PLATFORM_STATUSES = {"拒绝出票", "订单取消", "已取消", "已取消（已确认取消）", "cancel"}
# 规则配置失败：第一次失败原因含以下任一关键词（限定出票总量内）。
RULE_FAIL_REASON_KEYWORDS = ("未找到出票规则", "初筛没有匹配出票规则")

# 字段标准化
AIRLINE_NAME = {
    "9C": "春秋", "SL": "狮航", "HO": "吉祥", "AQ": "九元",
    "AK": "亚航", "MF": "厦航", "HX": "港航", "VJ": "越捷",
    "FR": "瑞安", "5J": "宿务", "TR": "酷航", "JT": "狮航印尼",
    "PR": "菲航", "D7": "亚航X", "BX": "釜山", "7C": "济州",
    "MM": "乐桃", "NH": "全日空", "JL": "日航", "TR": "酷航",
    "KE": "大韩", "OZ": "韩亚", "TG": "泰航", "FD": "泰亚航",
    "BE": "英伦", "BA": "英航", "AF": "法航", "LH": "汉莎",
    "KL": "荷航", "EY": "阿提哈德", "EK": "阿联酋", "QR": "卡塔尔",
    "SQ": "新航", "CX": "国泰", "BR": "长荣", "CI": "华航",
    "CA": "国航", "CZ": "南航", "MU": "东航", "HU": "海航",
    "FM": "上航", "ZH": "深航", "3U": "川航", "GS": "华夏",
}


# ============================================================
# 第一次失败原因 - 数据清洗规则（v1，2026-06-17）
# ============================================================
# 1. A 全自动成功订单（自动出票成功）不参与失败根因分析
# 2. B/D 订单处理中订单：优先用 第一次失败原因，fallback 到 失败原因
# 3. 文本清洗：去邮箱/时间戳/订单号/null/技术字段/末尾 -xxx-xxx 模式
# 4. 归一化：第N次取票环节 → 取票环节；反采同程ITravel → 反采同程
# 5. 族聚合：按业务族归并（询价/亏损/取票/支付/平台状态/辅营/证件）
# ============================================================

# 文本清洗规则（按顺序：先去噪音，再归一化）
REASON_CLEANUP_RULES = [
    # 1) 去邮箱
    (r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", ""),
    # 2) 去时间戳 (2026-05-30 12:34:56 等)
    (r"\d{4}[-/]\d{1,2}[-/]\d{1,2}([ T]\d{1,2}:\d{2}(:\d{2})?)?", ""),
    # 3) 去 10+ 位订单 ID（纯数字）
    (r"\b\d{10,}\b", ""),
    # 3.5) 去 已生单:XXX{...JSON...} 整段（含 code/msg/data 三件套，允许 JSON 嵌套）
    #       反采同程/携程等渠道经常输出：「已生单:IT7MQV260601INRJ0431{"code":"CASHIER_500_0005" "msg":"订单校验失败 不允许支付" "data":}」
    #       或嵌套：「已生单:XXX{"code":200,"data":{"g":"-82917"}}」
    #       每条订单号一个独立 reason，本质同一类异常，必须折叠
    (r"已生单\s*[:：]\s*[A-Za-z0-9]+\s*\{(?:[^{}]|\{[^{}]*\})*\}", "已生单:XXX{...}"),
    # 3.6) 去 13+ 位字母数字混合的订单号（兜底：IT7MQV260601INRJ0431 这种 14 位带字母前缀的）
    (r"\b[A-Za-z0-9]{13,}\b", ""),
    # 4) 去 trip_cid / user_id / order_id / null / undefined / NaN / nan
    (r"(?:trip_cid|user_id|order_id|userid|orderid|ip_addr|request_id)[:\s]*", ""),
    (r"\b(?:null|undefined|NaN|nan)\b", ""),
    # 5) 去尾部 -xxx-xxx-xxx 模式（如 -null-null, -aabbcc）
    (r"\s*-\s*[a-zA-Z0-9_-]+(?:\s*-\s*[a-zA-Z0-9_-]+)*\s*$", ""),
    # 6.0) 二级相似归一（2026-06-20 用户要求"激进聚合"）
    #      把"看着不同、本质相同"的错误原因合并：
    #      a) @用户名 / 账号ID 独立标记（先去掉，让后续 --xxx 规则更准）
    #      b) --账号后缀：「春秋官网--@sag1416」/「MF官网--hmling33*」/「反采同程-18607325398-yewnk183647」
    #      c) [][]账号前缀：「[][hx200012]用户令牌错误」/「[][hmling33*]ip异常」
    #      d) 价格/亏损系列值归一：「亏损大于:-10.0」/「亏损大于:-5.0」/「亏损大于:0.0」 合并成"亏损大于:XXX"
    #         （注意：保留 -10.0/-5.0/-0.0 系列作为业务信号差异，但展示时统一为"XXX"避免长尾）
    (r"\[\s*\]\s*\[\s*[A-Za-z0-9_*@.-]+\s*\]\s*", ""),   # 去 [][]账号ID 前缀（包含@便于吃 --200308@Lsy 这种）
    (r"[@][A-Za-z][A-Za-z0-9_*.-]*\b", ""),          # 去 @用户名 独立标记
    (r"\s*--\s*[A-Za-z0-9_*@.-]+\s*$", ""),          # 去尾部 --账号（去 @ 之后再跑，能吃掉 --200308）
    (r"\s+--\s*[A-Za-z0-9_*@.-]+(?:\s*-\s*[A-Za-z0-9_*@.-]+)*\s*$", ""),  # 去尾部 --账号-id-id 多段
    (r"\s*--\s*$", ""),                              # 去尾部 孤立 "--"（@ 被去后剩下的）
    (r"亏损大于:\s*-?\d+(\.\d+)?", "亏损大于:XXX"),  # 数值归一
    (r"盈利大于:\s*-?\d+(\.\d+)?", "盈利大于:XXX"),  # 同上
    (r"利润大于:\s*-?\d+(\.\d+)?", "利润大于:XXX"),
    (r"\s*非常抱歉\s+", " "),                        # 「非常抱歉」客气前缀（任意位置）
    (r"^非常抱歉\s+", ""),                            # 句首客气前缀
    # 6) 去残留的 JSON 片段（如 {"code":"X"} 或 {"data":{...}}）—— 3.5 已吃掉大部分，这里兜底
    (r"\{[^{}]*\}", "{...}"),
    # 6.5) 去空 {} 占位
    (r"\{\s*\}", ""),
    (r"\{\.\.\.\}", ""),
    # 6.6) 去 JSON 提取 msg 后残留的空字符串 ""
    (r'""', ""),
    # 7) 归一化：第N次取票失败 → 取票环节（族名变了，reason 文本里的"取票失败"是变体关键词）
    (r"第\s*\d+\s*次取票失败", "取票环节"),
    (r"第\s*null\s*次取票失败", "取票环节"),
    # 8) 归一化：渠道差异（反采同程ITravel → 反采同程）
    # 2026-11-12 用户指正：反采同程 与 反采同程ITravel 是两个不同采购渠道，
    # 必须区分展示——移除此归一化，两者在失败分析页分别成条。
    # 注意：族规则 (r"反采同程.*亏损大于") 仍能同时命中两个变体，9 大环节分组不变。
    # (r"反采同程\s*ITravel", "反采同程"),
    # (r"反采同程ITravel", "反采同程"),
    # 9) 多个连续空格/标点压成一个
    (r"[\s,，;；]+", " "),
    # 10) 去首尾标点
    (r"^[\s,，;：:]+|[\s,，;：:]+$", ""),
]


def clean_reason_text(reason: str) -> str:
    """对单条 reason 文本应用清洗规则。返回清洗后文本；清洗后为空则返回空串。

    流程（2026-06-20 升级）：
      1) 骨架归一（自动识别"变量 token"替换为占位符）  ← 新增：自动适配未知 reason 类型
      2) 正则白名单清洗（极端噪音）
    """
    if reason is None:
        return ""
    s = str(reason).strip()
    if not s or s.lower() in ("nan", "none", "null", ""):
        return ""
    # 第 1 步：骨架归一（自动变量识别 + 业务占位符替换）
    s = skeleton_normalize(s)
    # 第 2 步：正则兜底（极端噪音）
    for pattern, replacement in REASON_CLEANUP_RULES:
        s = re.sub(pattern, replacement, s)
    # 第 3 步：清理被删后残留的孤立符号（- : , . 空格 + 孤立 ? " ' ），让 reason 干净
    s = re.sub(r"^[\s\-_:：,，。.?!\"']+", "", s)
    s = re.sub(r"[\s\-_:：,，。.?!\"']+$", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    # 如果清理后变成空字符串，保留个占位（避免数据丢失）
    if not s:
        s = "(空)"
    return s


# ============================================================
# 骨架归一器（2026-06-20 用户要求"系统自动处理相似类型"）
# ============================================================
# 核心思想：把 reason 文本当成 token 序列，自动识别"变量部分"
# （订单号/账号ID/金额/时间戳/乘客姓名/JSON 片段）替换成占位符。
# 相同骨架的不同变体自动合并，不需要为每种新 reason 写新规则。
#
# 规则按"特异性从高到低"排序：长的、独特的 pattern 先匹配，
# 短的、通用的 pattern 后匹配（避免误吃）。
# ============================================================

# 占位符常量（v8 改成空字符串"激进删除模式"，不要占位符）
# 设计变更（2026-06-21）：
#   之前用【订单号】【数字ID】等占位符 —— 占位符看着杂乱，用户不喜欢
#   现在直接删掉变量 token（替换为空字符串），只保留"业务文本字样"
#   相同业务文本会自动合并成一条
_PLACEHOLDER = {
    "ORDER_FAIL": "",
    "ORDER_ID":   "",
    "PURE_NUM":   "",
    "USER_ID":    "",
    "ACCOUNT":    "",
    "USER":       "",
    "TIME":       "",
    "AMOUNT":     "",
    "PASSENGER":  "",
    "JSON":       "",
    "TICKET":     "",
    "URL":        "",
    "EMAIL":      "",
    "NUM_SHORT":  "",
    "HEX":        "",
}

# 骨架归一规则（按"特异性从高到低"排序）
# v8 改进：所有 replacement 都是空字符串，激进删除变量 token
SKELETON_NORMALIZE_RULES = [
    # === 高优先级：整段复合结构 ===
    # 已生单:XXX{...JSON...} 整段（含嵌套 JSON）—— 提取 msg 字段保留核心业务信息
    # {"code":"CASHIER_500_0005" "msg":"订单校验失败 不允许支付" "data":} → 订单校验失败 不允许支付
    (r'\{[^{}]*"msg"\s*[:：=]\s*"([^"]+)"[^{}]*\}', r"\1"),
    (r"\{[^{}]*'msg'\s*[:：=]\s*'([^']+)'[^{}]*\}", r"\1"),
    # 已生单:XXX{...JSON...} 整段（含嵌套 JSON，没有 msg 字段，整段删）
    (r"已生单\s*[:：]\s*[A-Za-z0-9]+\s*\{(?:[^{}]|\{[^{}]*\})*\}", _PLACEHOLDER["ORDER_FAIL"]),
    # traceId/serialNo JSON 片段
    (r"\{'traceId'[^}]*\}", _PLACEHOLDER["JSON"]),
    (r'\{"traceId"[^}]*\}', _PLACEHOLDER["JSON"]),
    # 一般 JSON 对象（含嵌套）
    (r"\{(?:[^{}]|\{[^{}]*\})*\}", _PLACEHOLDER["JSON"]),
    # [][]账号ID 前缀（含 @、允许空 [])
    (r"\[\s*\]\s*\[\s*[@]?[A-Za-z0-9_*@.\-~]+\s*\]\s*", _PLACEHOLDER["USER_ID"]),
    # 单括号 []账号ID 场景（用户原始 reason 形如 [hmling33*]暂时只支持护照 / [Zhang703~]...）
    (r"\[\s*[@]?[A-Za-z0-9_*@.\-~]+\s*\]\s*", _PLACEHOLDER["USER_ID"]),
    # --账号后缀（账号 + 多个 -xxx 段，如 --sag1416 或 --200308@Lsy）
    (r"\s+--\s*[@]?[A-Za-z0-9_*@.\-]+(?:\s*-\s*[A-Za-z0-9_*@.\-]+)*\s*$", _PLACEHOLDER["ACCOUNT"]),
    # 孤立 -- 后缀
    (r"\s+--\s*$", _PLACEHOLDER["ACCOUNT"]),
    # @用户名（独立标记）
    (r"[@][A-Za-z][A-Za-z0-9_*\-]*\b", _PLACEHOLDER["USER"]),
    # 邮箱
    (r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}", _PLACEHOLDER["EMAIL"]),
    # URL（http/https）
    (r"https?://[^\s,，。；;]+", _PLACEHOLDER["URL"]),

    # === 中优先级：明显的"业务变量"标识 ===
    # 时间戳（2026-05-30 12:34:56 / 2026-05-30）
    (r"\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?", _PLACEHOLDER["TIME"]),
    # 数值（亏损/盈利/利润系列：-10.0 / 20.0 / 0.0）→ 保留业务前缀"亏损大于:"，删除数字
    # 用户要求：保留原始信息中的"相似字样"——亏损大于 是业务字样，保留
    # v10.6 修复：用 XXX 占位符替代裸冒号 —— 裸冒号会被末尾孤立符号清理删掉，导致
    # `亏损大于:-31.0` 被归一成 `亏损大于`（132 种亏损值丢失）
    (r"(亏损大于|盈利大于|利润大于|亏损|盈利|利润)[:：]?\s*-?\d+(?:\.\d+)?", r"\1:XXX"),
    # === v9 新增：HTML 错误页 / Jackson / Dubbo / IP 全局归一 ===
    # 整段 HTML 错误页（500/502/404 + html/head/body + nginx/whitelabel 等）
    (r"<\s*html[^>]*>(?:[^<]|<(?!/\s*html))*?</\s*html\s*>", _PLACEHOLDER["URL"]),
    # HTML 单标签
    (r"<\s*[/!]?\s*[a-zA-Z][^>]*>", _PLACEHOLDER["URL"]),
    # Jackson 错误后续（Unexpected character / Source: ... / line: N column: N）
    # 必须在 Jackson 类名前缀之前（先删详细错误，类名自然断开）
    (r"Unexpected character[^\n,，；;。\"]*", ""),
    (r"at\s+\[Source:[^\n,，；;。\"]*\", line:\s*\d+\s*column:\s*\d+\]", ""),
    (r"line:\s*\d+\s*column:\s*\d+\]", ""),
    # Jackson / 解析错误前缀（com.fasterxml.jackson.core. / com.fasterxml.jackson.databind.）
    # 整段删除，包括后面的详细错误
    (r"com\.fasterxml\.[a-zA-Z0-9_.]+(?::[^\n,，；;。\"<>]+)?", _PLACEHOLDER["JSON"]),
    # Dubbo 调用错误（带 IP + 端口 + consumer IP + 各种 timeout 描述）
    (r"Failed to invoke the method in the service[^,，；;。\n]+", "Dubbo 调用超时"),
    # 内部 IP（10.x.x.x / 192.168.x.x / 172.16-31.x.x）+ 可选端口
    (r"\b(?:10|127|192\.168|172\.(?:1[6-9]|2[0-9]|3[01]))\.\d{1,3}\.\d{1,3}\.\d{1,3}(?::\d{1,5})?\b", _PLACEHOLDER["URL"]),
    # zookeeper 集群名（cloud-zookeeper-xxx）
    (r"cloud-zookeeper[\w\-.]*", _PLACEHOLDER["URL"]),
    # 端口号（独立的 :20880, :443 等，不带 IP）
    (r"(?<![\w.])[:：]\d{4,5}\b", _PLACEHOLDER["URL"]),
    # nginx/jetty/tomcat 错误页 padding 注释
    (r"<!--[^>]*-->", _PLACEHOLDER["URL"]),
    # BKT/PVT/VBX 开头票号（4字母+数字）
    (r"\b[A-Z]{3,4}\d{5,}\b", _PLACEHOLDER["TICKET"]),
    # 乘客姓名（全大写英文 + / + 1+ 大写英文）
    (r"(?<![A-Za-z0-9])[A-Z]{2,}[/.][A-Z]+(?![A-Za-z0-9])", _PLACEHOLDER["PASSENGER"]),
    # 16进制（0x0d, 0xab 等）
    (r"0[xX][0-9a-fA-F]+", _PLACEHOLDER["HEX"]),

    # === 中优先级：订单号类（含前缀字母） ===
    # 14 位带字母前缀订单号（IT7MQV260601INRJ0431, BKTVVGY260601LW0H...）
    (r"(?<![A-Za-z0-9])[A-Z]{1,3}[A-Z0-9]{12,}(?![A-Za-z0-9])", _PLACEHOLDER["ORDER_ID"]),
    # 7-12 位大写字母数字订单号
    (r"(?<![A-Za-z0-9])[A-Z]{2,4}[A-Z0-9]{4,}(?![A-Za-z0-9])", _PLACEHOLDER["ORDER_ID"]),
    # === 中优先级：渠道后跟账号（MF官网-hmling33* / 春秋官网-数字ID-sag1416） ===
    # "渠道名"后跟 "-账号ID" 或 "-账号ID-账号"，如 "MF官网-hmling33*" / "MF官网-Zhang703~"
    # 账号：字母开头 + 字母数字 + 可选尾部特殊字符（* ~ 等）
    (r"\s*[-]\s*[A-Za-z][A-Za-z0-9_*@.\-~]{2,}(?:\s*[-]\s*[A-Za-z0-9_*@.\-~]+)*\s*$", _PLACEHOLDER["ACCOUNT"]),
    # TCWXF_ohmdTt6_mbtLwrSBa_ryUcDpfusk / TCWXF_xxxxx 这种"前缀+下划线+长串"
    # 用 (?<![A-Za-z]) 而不是 \b（\b 在中文边界不可靠）
    (r"(?<![A-Za-z])[A-Z]{2,}_[A-Za-z0-9_]{4,}", _PLACEHOLDER["ORDER_ID"]),
    # 4-8 位纯大写字母订单号（BKVRUGS / BKVLLAF / BKVKRLO / BKVKHCZ 这类）
    # 必须在"特殊前缀"之后：避免 [A-Z]{4,8} 把 TCWXF 这种前缀吃掉
    (r"(?<![A-Za-z0-9])[A-Z]{4,8}(?![A-Za-z0-9])", _PLACEHOLDER["ORDER_ID"]),
    # 13+ 位纯字母数字（兜底）
    (r"(?<![A-Za-z0-9])[A-Za-z0-9]{13,}(?![A-Za-z0-9])", _PLACEHOLDER["ORDER_ID"]),

    # === 中优先级：特殊前缀订单号 ===
    # TCWXF_ohmdTt6_mbtLwrSBa_ryUcDpfusk / TCWXF_xxxxx 这种"前缀+下划线+长串"
    # 用 (?<![A-Za-z]) 而不是 \b（\b 在中文边界不可靠）
    (r"(?<![A-Za-z])[A-Z]{2,}_[A-Za-z0-9_]{4,}", _PLACEHOLDER["ORDER_ID"]),

    # === 低优先级：纯数字 ===
    # 10+ 位纯数字订单 ID
    (r"(?<![A-Za-z0-9])\d{10,}(?![A-Za-z0-9])", _PLACEHOLDER["PURE_NUM"]),
    # 4-9 位短数字（订单号片段、航班号 1234-5678 等）
    (r"(?<=[\s,，:：])\d{4,9}(?=[\s,，:：])", _PLACEHOLDER["NUM_SHORT"]),
]


def skeleton_normalize(reason: str) -> str:
    """骨架归一（v8 激进删除模式）：自动识别 reason 文本中的"变量 token"（订单号/账号ID/金额/时间戳/乘客姓名等），
    直接删除（替换为空字符串）。相同"业务文本字样"的不同变体会被自动归并成同一条。

    优点：
      - 新 reason 进来时不用写新规则，骨架归一器自动处理
      - 避免每种变体（订单号不同、账号不同）都拆成单独一行
      - 把"业务骨架"暴露出来，更容易做族级聚合
      - 不留占位符，看着干净
    """
    if not reason:
        return ""
    s = reason
    for pattern, replacement in SKELETON_NORMALIZE_RULES:
        s = re.sub(pattern, replacement, s)
    # 清理被删后残留的孤立符号（开头/结尾的 - : , . 空格 + 孤立引号）
    s = re.sub(r'^[\s\-_:：,，。."\']+', "", s)
    s = re.sub(r'[\s\-_:：,，。."\']+$', "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def get_root_reason(row) -> str:
    """获取清洗后的根因文本。

    优先级：
      1) 第一次失败原因 字段（清洗后）
      2) fallback 到 失败原因 字段（清洗后）
      3) 仍然为空 → 返回 ""
    """
    r1 = clean_reason_text(row.get("第一次失败原因", ""))
    if r1:
        return r1
    r2 = clean_reason_text(row.get("失败原因", ""))
    return r2


# v10 族聚合规则（按出票环节划分 + 子分类）
# 设计原则：失败根因按出票环节定位问题（预定/支付/取票/回填/验真/平台/人工/系统）
# 命名规则：「环节 - 子分类」，子分类是开放扩展的
# 注：清洗后的 reason 已经去掉了「第N次」前缀和" 渠道名"后缀，所以匹配主要看 reason 主体
REASON_FAMILY_RULES = [
    # === v10.x（2026-07-26）："X环节"前缀匹配（必须在所有具体关键词规则之前）
    # 背景：实际数据里有大量 reason 文本以"取票环节 原因为:xxx" / "取票环节 当前订单状态为:xxx" 开头
    #   之前族规则只匹配"取票失败/支付失败"等具体关键词，957+ 单"取票环节"前缀 reason
    #   全兜底到"其他环节-兜底" → 8 大环节汇总严重失真
    # 修法：先按"X环节"前缀粗归类（覆盖 90% case），再用更具体的关键词规则精化（如"取票失败/验真异常"）
    (r"取票环节", "取票环节-取票异常"),
    (r"支付环节", "支付环节-支付异常"),
    (r"预定环节", "预定环节"),
    (r"验真环节", "验真环节-验真异常"),
    (r"回填环节", "回填环节-主动回填"),
    (r"平台环节", "平台环节-状态监测"),
    (r"系统环节", "系统环节-订单处理超时"),
    (r"人工环节", "人工环节-辅营订单"),

    # === 人工环节（最优先，按 reason 主体关键字匹配） ===
    (r"辅营", "人工环节-辅营订单"),
    # 重复订单（两个变体："重复订单" / "订单存在重复"，归同一族）
    (r"重复订单", "人工环节-重复订单"),
    (r"订单存在重复", "人工环节-重复订单"),
    # 订单取消（D 订单处理中大头）
    (r"订单取消", "人工环节-订单取消"),
    # 补抓单/锁单失败/处理器异常转人工
    (r"补抓单|锁单失败|处理器执行异常转人工", "人工环节-补抓单转人工"),

    # === 系统环节（横切关注点，任何环节超时/系统故障都归这里）===
    # 订单处理超时
    # v10.x（2026-07-26）："开卡"匹配必须在 daily maintenance window 之前
    #   原因：reason 实际长这样"开卡失败 原因:daily maintenance window (23:55-00:05)"
    #   如果 daily maintenance window 先匹配, 这 67 单会归"系统环节-定时维护"——错
    #   实际是"支付环节-虚拟卡失败"（夜间维护导致开卡失败, 是支付前置步骤）
    (r"开卡失败|开卡成功.*查询详情失败|issue card error", "支付环节-虚拟卡失败"),

    (r"订单处理超时", "系统环节-订单处理超时"),
    # Token 失败（接口鉴权失败）
    (r"获取token失败", "系统环节-Token失败"),
    # 定时维护窗口
    (r"daily maintenance window", "系统环节-定时维护"),
    # 卡余额不足（CNH 是卡余额不足的英文, "开卡失败/issue card" 已挪到"支付环节-虚拟卡失败"）
    (r"CNH bal not enough", "系统环节-卡余额不足"),
    # 接口异常（航旅纵横 LY0502）
    (r"LY0502101022|调用接口异常", "系统环节-接口异常"),

    # === 预定环节（v10.11 简化：2026-06-23 用户决定）
    # 合并：预定异常 / 询价异常-* / 询价失败-* / 证件异常 / 验价失败 → 统一归"预定环节"
    # 保留独立族（业务动作指引不同）：亏损过大 / 政策亏损 / 未匹配规则 / 渠道账号为空 / 价格不符 / 利润过大 / 订单已完结
    # 渠道账号为空
    (r"获取.*账号为空", "预定环节-渠道账号为空"),
    # 价格不符（自家价格）
    (r"自家价格", "预定环节-价格不符"),
    # 利润过大（春秋/Atlas等渠道，利润大于阈值，语义同亏损大于）
    (r"利润大于", "预定环节-利润过大"),
    # 订单已完结（无法继续操作）
    (r"订单已完结", "预定环节-订单已完结"),
    # 政策亏损（保留渠道）
    (r"反采同程.*亏损大于", "预定环节-亏损过大-反采同程"),
    (r"反采携程海外.*亏损大于", "预定环节-亏损过大-反采携程海外"),
    (r"反采同程.*亏损", "预定环节-政策亏损-反采同程"),
    (r"反采携程海外.*亏损", "预定环节-政策亏损-反采携程海外"),
    (r".*亏损大于", "预定环节-亏损过大-其他渠道"),
    # 未匹配自动规则（多个变体）
    (r"没有匹配到自动出票规则|未找到出票规则|初筛没有匹配出票规则|未匹配自动规则", "预定环节-未匹配规则"),
    # 兜底：所有"预定失败/预订失败/验价失败/证件异常/询价失败/询价异常"统一归"预定环节"
    # v10.x (2026-07-26): 扩展"证件"类, 覆盖"证件有效期/证件格式/证件类型"等变体
    #   背景: 14 单"同程ITravel解析乘客信息异常证件有效期解析异常" 散在"其他环节-兜底"
    #   实际是预定环节的证件解析异常 (用户反馈)
    (r"预定失败|预订失败|验价失败|证件异常|证件有效期|证件格式|证件类型|询价失败|询价异常", "预定环节"),

    # === 支付环节（细分：通用支付环节 / 订单校验失败）===
    (r"订单校验失败", "支付环节-订单校验失败"),
    (r"支付失败", "支付环节-支付异常"),

    # === 取票环节（细分：通用取票环节，留扩展位）===
    (r"取票失败", "取票环节-取票异常"),

    # === 验真环节（细分：异常/失败，留扩展位）===
    (r"验真异常", "验真环节-验真异常"),
    (r"验真失败", "验真环节-验真失败"),

    # === 回填环节（主动回填动作失败）===
    (r"回填原平台失败", "回填环节-主动回填"),
    (r"回填失败", "回填环节-主动回填"),

    # === 平台环节（回填成功后，下一步操作/监测）===
    # 出票费审核失败（回填成功后的下一步操作）
    (r"出票费审核失败", "平台环节-出票费审核"),
    # 原平台状态监测（监测动作发现问题）
    (r"原平台状态监测", "平台环节-状态监测"),
    (r"原平台状态", "平台环节-状态监测"),

    # v10.x (2026-07-26): 代码报错/内部错误/程序异常 → 系统环节-代码错误 (预防性族规则, 当前 0 单匹配)
    #   用户反馈: "代码报错应该定义成系统环节"
    #   ⚠️ 必须在所有具体环节关键词之后 (预定失败/支付失败/取票失败 等), 否则会先吃掉
    #      "预定失败 原因:内部错误" 这种组合, 把本该归"预定环节"的 reason 错归到"系统环节-代码错误"
    (r"代码报错|代码错误|代码异常|内部错误|内部异常|程序异常|程序错误", "系统环节-代码错误"),
    # v10.x (2026-07-26): 扩展代码错误族, 覆盖 Java 异常/Jackson/数字转换/Dubbo/网络异常
    #   用户反馈: "其他环节中, 这些报错原因是代码的需要定义成系统环节"
    #   覆盖 ~200+ 单系统性错误 (Cannot invoke / Number Array Object / For input string /
    #   Failed to invoke the method / No provider available / Remote host terminated /
    #   Connection refused / Read timed out / Unexpected end of file / apiqae.qunar.com 等)
    #   ⚠️ 同样必须在所有具体族关键词之后, 防止"X 失败 原因:Cannot invoke"误归
    (r"Cannot invoke", "系统环节-代码错误"),
    (r"Number\s*Array\s*Object", "系统环节-代码错误"),
    (r"For input string", "系统环节-代码错误"),
    (r"Failed to invoke the method", "系统环节-代码错误"),
    (r"No provider available from registry", "系统环节-代码错误"),
    (r"argument\s*[\"'].+?[\"']\s*is", "系统环节-代码错误"),
    (r"Remote host terminated", "系统环节-代码错误"),
    (r"Connection\s*(refused|reset)", "系统环节-代码错误"),
    (r"Unexpected end of (file|input|stream)", "系统环节-代码错误"),
    (r"Read\s*timed\s*out", "系统环节-代码错误"),
    (r"apiqae\.qunar\.com", "系统环节-代码错误"),
]


def get_stage_only(family: str) -> str:
    """2026-07-26 修复：把"族-子分类"提取成"8 大环节 + 兜底"，与前端 STAGE_ORDER 对齐。

    例：
      - "预定环节-未匹配规则"        -> "预定环节"
      - "预定环节-亏损过大-反采同程" -> "预定环节"
      - "其他环节-兜底"              -> "其他环节"
      - "其他环节-空原因"            -> "其他环节"
      - "" / None / 未知族            -> "其他环节"（兜底）

    固定 9 族（8 大环节 + 兜底）：
        人工环节 / 系统环节 / 预定环节 / 支付环节 / 取票环节
        / 回填环节 / 验真环节 / 平台环节 / 其他环节
    输出必须含"环节"二字，与前端 dashboard_v5.html STAGE_ORDER + getStageColor 完全对齐。

    历史 bug：之前剥掉"环节"二字返回"预定/支付/取票..."，
    前端 groupByStage() 的 STAGE_ORDER（"X环节"）匹配不上，
    导致所有族归到"其他环节"兜底 → 8 大环节汇总条失效 / 族级色编码全青色。
    """
    if not family:
        return "其他环节"
    # split("-")[0] 直接就是"预定环节/取票环节"等（已含"环节"二字）
    base = family.split("-")[0]
    if base in ("人工环节", "系统环节", "预定环节", "支付环节",
                "取票环节", "回填环节", "验真环节", "平台环节"):
        return base
    return "其他环节"


_AI_FAMILY_MAP = {}
"""v11（2026-09-03）AI 语义归因映射：{清洗后原因: 'X环节-AI:子分类'}。
由 main() 的预 pass 调 auto_sync.ai_classifier.classify_unmatched() 填充；
无 key / API 失败时为空 dict，family_reason 继续走规则兜底（AI 不阻塞管道）。"""


_FINAL_STATUS_LABELS = {}


def final_status_label(row) -> str:
    """v11.2（2026-09-05）：订单最终状态（去重后每行即最新快照，直接读行内字段）。

    映射：已出票白名单→已出票；待出票类→待出票（留单订单单列）；
    其余→其他（取消/作废等）。前端徽标：✅⏳🔴❓
    """
    plat = str(row.get("平台状态", "") or "").strip()
    if plat in SUCCESS_STATUSES:
        return "已出票"
    if plat in {"支付成功等待出票", "待出票", "未出票"}:
        hold = str(row.get("订单状态.1", "") or "").strip()
        return "留单处理中" if hold == HOLD_STATUS else "待出票"
    return "其他"


def add_scope_flags(df):
    """2026-12-31 口径：给去重后的主单明细打标（不删行）。

    输出布尔列：
      _in_order   订单总量（原单口径）：剔跨号拆单子单 + 合单结果单 → 92,302（12 月）
      _in_ticket  出票总量（取反）：剔「有独立子单的拆分原单」+「合单原单」，
                  保留子单与合单结果单；再踢除失效（拒绝出票/取消类）→ 96,832（12 月）
                  过渡规则 B（2026-12-31 用户确认）：拆分原单只在「有独立子单」时剔除；
                  12-08 前 xlsx 段同号拆分的 3,024 个无子单原单保留为业务订单代表单。
      _invalid    失效总量：平台状态∈INVALID_PLATFORM_STATUSES 的原单（剔子单/合单结果单）

    注：_in_ticket 与 _in_order 互不包含（子单/结果单只在出票总量，合单原单只在订单总量）。
    行列保持原样，供 build_month_data 分别取 df_o / df_t。
    """
    out = df.copy()
    if len(out) == 0:
        out["_in_order"] = pd.Series(dtype=bool)
        out["_in_ticket"] = pd.Series(dtype=bool)
        out["_invalid"] = pd.Series(dtype=bool)
        return out
    oid = out["订单号"].astype(str).str.strip()
    all_ids = set(oid)
    if "订单拆分号" in out.columns:
        xh = out["订单拆分号"].fillna("").astype(str).str.strip()
        xh = xh.where(~xh.isin(_EMPTY_XH_TOKENS), "")
    else:
        xh = pd.Series("", index=out.index)
    is_child = (xh != "") & (xh != oid) & xh.isin(all_ids)

    if "平台" in out.columns:
        plat = out["平台"].fillna("").astype(str).str.strip()
        is_merge_result = plat.isin(MERGE_RESULT_PLATFORMS) | plat.str.contains(MERGE_RESULT_KEYWORD, regex=False)
    else:
        is_merge_result = pd.Series(False, index=out.index)
    if "是否合单" in out.columns:
        hb = out["是否合单"].fillna("").astype(str).str.strip().isin(["1", "1.0"])
    else:
        hb = pd.Series(False, index=out.index)
    if "订单拆分" in out.columns:
        split1 = pd.to_numeric(out["订单拆分"], errors="coerce").fillna(0) == 1
    else:
        split1 = pd.Series(False, index=out.index)
    is_merge_orig = hb & (~is_merge_result)

    parent = split1 & (~is_child)
    referenced = parent & oid.isin(set(xh[is_child]))
    if "平台状态" in out.columns:
        st = out["平台状态"].fillna("").astype(str).str.strip()
        invalid = st.isin(INVALID_PLATFORM_STATUSES)
    else:
        invalid = pd.Series(False, index=out.index)

    out["_in_order"] = (~is_child) & (~is_merge_result)
    out["_invalid"] = invalid & (~is_child) & (~is_merge_result)
    ticket_pre = is_child | is_merge_result | (
        (~is_child) & (~is_merge_result) & (~is_merge_orig) & (~referenced)
    )
    out["_in_ticket"] = ticket_pre & (~invalid)
    out.attrs["scope_stats"] = {
        "rows": int(len(out)),
        "order_total": int(out["_in_order"].sum()),
        "ticket_total": int(out["_in_ticket"].sum()),
        "invalid_total": int(out["_invalid"].sum()),
        "split_child": int(is_child.sum()),
        "merge_result": int(is_merge_result.sum()),
        "merge_orig": int(is_merge_orig.sum()),
        "split_parent_ref": int(referenced.sum()),
        "split_parent_noref": int((parent & ~referenced).sum()),
    }
    return out


def dedup_master_orders(df, exclude_split_children=DEDUP_EXCLUDE_SPLIT_CHILDREN,
                        exclude_merge_results=DEDUP_EXCLUDE_MERGE_RESULTS):
    """主单去重：同订单号跨天快照 + 同日拆分父子行 + 派生单剔除，最终只算一张主单。

    用户拍板（2026-09-05，主口径切换 B 方案）：
      - 归属日 = 按「创建时间」首次出现（2026-12-30 细化：最早创建日；缺失/异常时
        回退首次出现日）→ 日/月聚合自然无重复
      - 最终状态 = 最新一天快照的行（含平台状态/锁定人/平台/航司）
      - 失败原因 = 最早非空快照回填（保住"第一次失败"语义）
    拆单修正（2026-11-27，11-26 数据实证）：
      - 拆单物理行序是"子行在前、父行在最后"，旧 tail(1) 100% 取到父行；
        父行锁定人/失败原因几乎全空 → 子行的转人工痕迹被整行丢弃。
      - 修正：同一天内先按订单号聚合父子行——
          * 最后锁定人：任一子行非空即非空（曾转人工优先）
          * 第一次失败原因 / 失败原因：取全组最早非空（C 路径信号不丢）
          * 平台状态 / 订单状态.1 等代表字段：取父行（订单拆分=1，无父行取组内末行）
      - 聚合后再按"最新一天快照"取代表行（保留跨天口径）。
      - 聚合后 path 需要重算：把重算逻辑交给调用方（见 _main_inner：dedup 后再 classify）。
    派生单剔除（2026-12-30 部门口径，接口段 12-09 起）：
      - 拆单子单（订单拆分号→现存父单）不计；合单结果单（平台含"合单"）不计。
      - 可用 exclude_split_children / exclude_merge_results 传 False 回归旧口径对照。
    副作用（口径说明）：航司/平台分布按主单归属行计，拆分单不再按航段重复计。
    """
    if "订单号" not in df.columns:
        return df
    df = df.copy()
    df["_oid"] = df["订单号"].astype(str).str.strip()
    df = df.sort_values(["_oid", "_file_date"], kind="mergesort")

    # 归属日基准（2026-12-30 用户确认「按创建时间首次出现」）
    first_seen = df.groupby("_oid")["_file_date"].min()
    data_min_date = df["_file_date"].min()
    created_first = None
    if "创建时间" in df.columns:
        _cd = pd.to_datetime(df["创建时间"], errors="coerce").dt.strftime("%Y-%m-%d")
        created_first = _cd.groupby(df["_oid"]).min()

    def _first_nonempty(s):
        s = s.fillna("").astype(str).str.strip()
        s = s[s != ""]
        return s.iloc[0] if len(s) else ""

    # --- 拆单修正：同一天(订单号, _file_date)内先把父子行聚合成一行 ---
    if "订单拆分号" in df.columns:
        # 子行 = 订单拆分≠1（含 0 与 NaN），父行 = 订单拆分==1
        # 用 key 标记：父行排在组内最前，保证代表字段优先取父行
        split_flag = df["订单拆分"].fillna(0).astype(str).str.strip() if "订单拆分" in df.columns else pd.Series("0", index=df.index)
        is_parent = split_flag.isin(["1", "1.0"])
        df["_parent_rank"] = (~is_parent).astype(int)  # 父行=0 排前

        # 锁定人 OR：组内任一非空即非空
        lock = df["最后锁定人"].fillna("").astype(str).str.strip() if "最后锁定人" in df.columns else pd.Series("", index=df.index)
        df["_lock_v"] = lock
        # 失败原因取最早非空（组内，按物理行序）
        for col in ("第一次失败原因", "失败原因"):
            if col in df.columns:
                s = df[col].fillna("").astype(str).str.strip()
                s = s.where(s != "", None)
                df[col] = s.groupby([df["_oid"], df["_file_date"]]).transform(_first_nonempty)

        # 代表行 = 组内父行优先（_parent_rank=0 的第一行），其余字段沿用该行
        df = df.sort_values(["_oid", "_file_date", "_parent_rank"], kind="mergesort")
        grp = df.groupby(["_oid", "_file_date"], sort=False)
        rep_idx = grp.head(1).index
        rep = df.loc[rep_idx].copy()
        # 锁定人：OR 覆盖（先回填到每个代表行）
        lock_or = df.groupby(["_oid", "_file_date"])["_lock_v"].transform(
            lambda s: next((x for x in s if x != ""), "")
        )
        rep["最后锁定人"] = lock_or.loc[rep_idx].values
        df = rep
    else:
        # 老数据没有拆分号列：沿用旧的失败原因最早非空回填
        for col in ("第一次失败原因", "失败原因"):
            if col in df.columns:
                s = df[col].fillna("").astype(str).str.strip()
                s = s.where(s != "", None)
                df[col] = s.groupby(df["_oid"]).transform(_first_nonempty)

    # --- 跨天：按订单号取最新一天的代表行；归属日 = 最早创建日（异常回退首次出现日） ---
    dedup = df.groupby("_oid").tail(1).copy()
    own_date = first_seen.reindex(dedup["_oid"]).astype(str)
    if created_first is not None:
        cf = created_first.reindex(dedup["_oid"])
        # 仅在「创建日更早、且在数据覆盖起点之后」时采用（补数漏数场景修正归属）；
        # 创建日晚于首次出现日（5 月 2044 单，创建日=出现日+1）视为数据异常，不推后归属。
        ok = cf.notna() & (cf >= data_min_date) & (cf < own_date)
        own_date = own_date.where(~ok, cf)
    dedup["_file_date"] = own_date.values

    # --- 2026-12-31 口径：不删行，改打标（订单总量 / 出票总量 / 失效）---
    # 旧实现会直接剔除拆单子单/合单结果单 → 只能得到订单总量；
    # 出票总量需保留子单与合单结果单，故改为打标，由 build_month_data 分口径取数。
    dedup = add_scope_flags(dedup)
    st = dedup.attrs.get("scope_stats", {})
    if st:
        print(f"[去重·口径] 明细 {st['rows']:,} 行 | 订单总量(原单) {st['order_total']:,} | "
              f"出票总量(取反) {st['ticket_total']:,} | 失效 {st['invalid_total']:,} | "
              f"拆单子单 {st['split_child']:,} / 合单结果单 {st['merge_result']:,} / "
              f"合单原单 {st['merge_orig']:,} / 拆分原单(有子单) {st['split_parent_ref']:,} "
              f"/ 拆分原单(无子单保留) {st['split_parent_noref']:,}")

    drop_cols = [c for c in ("_oid", "_parent_rank", "_lock_v") if c in dedup.columns]
    return (dedup.drop(columns=drop_cols)
            .sort_values("_file_date", kind="mergesort")
            .reset_index(drop=True))


def snapshot_summary(df_snap):
    """v11.2：快照口径（旧口径）并行保留——同订单多日快照/拆分行各计一次。"""
    out = {}
    if "_month" not in df_snap.columns:
        return out
    for m, g in df_snap.groupby("_month"):
        A = int((g["path"] == "A").sum()); B = int((g["path"] == "B").sum())
        C = int((g["path"] == "C").sum()); D = int((g["path"] == "D").sum())
        total = int(len(g))
        out[str(m)] = {
            "total_orders": total, "A": A, "B": B, "C": C, "D": D,
            "auto_succ_rate": round(A / total * 100, 2) if total else 0,
            "auto_coverage_rate": round((A + B) / total * 100, 2) if total else 0,
        }
    return out


def family_reason(reason: str) -> str:
    """v11：把单条清洗后的 reason 归到「环节 - 子分类」。
    优先级：REASON_FAMILY_RULES 正则 → AI 语义归类（_AI_FAMILY_MAP）→ '其他环节-兜底'。
    空 reason 在 D 订单处理中很常见（票已出但无失败原因记录），归'其他环节-空原因'。"""
    if not reason or reason == "(无)":
        return "其他环节-空原因"
    for pattern, family in REASON_FAMILY_RULES:
        if re.search(pattern, reason):
            return family
    ai = _AI_FAMILY_MAP.get(reason)
    if ai:
        return ai
    return "其他环节-兜底"


# ============================================================
# 族内二级归一（2026-06-21 用户要求"环节内合并相似"）
# ============================================================
# 设计原则：
#   - 只能把同一族内的"业务子描述变体"归一，不能跨族合并
#   - 族内 reason 字符串里如果只是子描述词不同（如"不足" vs "没有匹配航班"），
#     应该归一为统一的【子分类】占位符
#   - 不影响族级聚合（family_reason 返回的族名不变），只影响族内 reason 字符串
# ============================================================

# 族 → 子归一规则列表（每族一组；只匹配同一族内的子描述变体）
# v9 激进删除：占位符全改成空字符串或短业务字样
FAMILY_SUB_NORMALIZE_RULES = {
    # === 预定环节 - 询价异常族 ===
    "预定环节-询价异常-反采同程": [
        # 业务子描述变体直接删（不足 / 没有匹配航班 / 账号为空 / 价格详情查询失败 / 不支持证件类型）
        (r"(不足|没有匹配到对应航班|没有匹配到航班|没有匹配的航班|未匹配到对应航班|未匹配到航班|账号为空|价格详情查询失败|该渠道暂不支持此证件类型)", ""),
    ],
    "预定环节-询价异常-反采携程海外": [
        (r"(不足|没有匹配到对应航班|没有匹配到航班|没有匹配的航班|未匹配到对应航班|未匹配到航班|账号为空|价格详情查询失败|该渠道暂不支持此证件类型)", ""),
    ],
    "预定环节-询价异常-航班管家": [
        (r"(不足|没有匹配到对应航班|没有匹配到航班|没有匹配的航班|未匹配到对应航班|未匹配到航班|账号为空|价格详情查询失败|该渠道暂不支持此证件类型)", ""),
    ],
    "预定环节-询价失败-反采同程": [
        (r"(不足|没有匹配到对应航班|没有匹配到航班|账号为空|价格详情查询失败)", ""),
    ],
    "预定环节-询价失败-反采携程海外": [
        (r"(不足|没有匹配到对应航班|没有匹配到航班|账号为空|价格详情查询失败)", ""),
    ],
    "预定环节-询价失败-航班管家": [
        # 5 变体（82+46+2+1+1）："航班管家接口询价失败 无对应产品" / "询价失败:未获取到价格航班管家接口 询价失败" / "无对应行李价格"
        # 归一为 "航班管家接口 询价失败" + 子描述
        (r"航班管家接口询价失败\s*无对应(产品|行李价格)[:：]?\s*航班管家接口", "航班管家接口 询价失败 无对应产品"),
        (r"询价失败[:：]未获取到价格航班管家接口\s*询价失败[:：]?", "航班管家接口 询价失败"),
    ],

    # === 预定环节 - 预定异常族 ===
    # v10（2026-06-22）：压缩 115 → 30 变体
    # 三大头：
    #   - `预定环节 原因为:` 前缀（光 594 单变体一个）→ 删
    #   - `预定环节 ` 短前缀（"未找到预定服务:xxx"/"无有效预留号码:xxx"）→ 删
    #   - 末尾渠道名（反采同程/春秋官网/MF官网...）→ 删
    "预定环节-预定异常": [
        # === 既有规则（v9.1）保留 ===
        # "已生单:" 前缀——JSON msg 已提取后，"已生单:"是冗余前缀
        (r"^已生单\s*[:：]\s*", ""),
        # "内部程序异常/Internal system error" 归一
        (r"内部程序异常/Internal system error", "内部程序异常"),
        # Java 数组越界 / 反射异常 归一
        (r"Index \d+ out of bounds for length \d+", "Java 数组越界"),
        (r"Cannot invoke\s+\"[^\"]+\"\s+because\s+[^\",，；;。]+", "Java 反射异常"),
        # 客气前缀/业务子描述
        (r"(航班筛选异常|Connection\s*timed out|Connection\s*refused|Read\s*timed\s*out|Unexpected\s*end\s*of\s*file|IOException[^,，]*)", "网络异常"),
        (r"(当前航班已存在姓名、证件号相同的旅客|当前会员已存在两个尚未支付的订单|当前设备操作存在异常)", "业务前置检查异常"),
        (r"(下单成功\s*查询订单详情失败|下单成功\s*获取TradeId失败|下单成功\s*金额获取失败)", "下单成功 查询订单失败"),
        # "已生单[：:].*【已生单失败】.*?(?=反采|春秋|港版|MF|agoda)" 整段
        (r"已生单\s*[：:].*?(?=反采|春秋|港版|MF|agoda|航班管家|飞猪|淘宝|瑞安|九元)", ""),
        # "参数无效" 归一
        (r"参数无效", ""),
        # "生单失败:..." 整段
        (r"生单失败[:：][^\n]+", "生单失败"),

        # === v10 新增（2026-06-22）===
        # 1) 删 `预定环节 原因为:` 长前缀（覆盖绝大多数变体，最大头）
        (r"^预定环节\s*原因为[:：]\s*", ""),
        # 2) 删 `预定环节 ` 短前缀（覆盖 "未找到预定服务:xxx" / "无有效预留号码:xxx" 等不带"原因为:"的变体）
        (r"^预定环节\s+", ""),
        # 3) 删末尾渠道名（白名单，15 个渠道）+ 可选 `--账号ID` 后缀
        # v10.3 修复：合并渠道名 + `--账号` 后缀，避免 `MF官网--200308LSY` 漏网
        # 2026-11-12：渠道名白名单加 反采同程ITravel（区别于 反采同程，放前面优先匹配）
        (r"\s+(反采同程ITravel|反采同程APP|反采同程|春秋官网|MF官网|香港港版APP|港版APP|agoda|航班管家接口|反采携程海外|九元官网|飞猪|淘宝|瑞安|反采携程)(?:\s*--\s*[A-Za-z0-9_!*@.-]+)?\s*$", ""),
        # 4) 删客气前缀 `非常抱歉 ` `您好 `
        (r"^(非常抱歉|您好)\s+", ""),

        # 5) 中英双描述归一为中文
        (r"舱位已售完\s*/\s*The cabin class has been sold out", "舱位已售完"),
        (r"姓名不合法\s*/\s*last name or first name parameter invalid", "姓名不合法"),
        (r"乘客为失信人\s*/\s*Discredited passenger", "乘客为失信人"),
        (r"乘客重复预定\s*/\s*Duplicate passenger reservation", "乘客重复预定"),

        # 6) 业务子类合并
        # 业务前置检查异常 各种子描述（"或者..."/"不可再预定"/"请稍后再试"）→ 统一
        (r"业务前置检查异常\s+或者根据规则当前旅客不可预定当前航班", "业务前置检查异常"),
        (r"业务前置检查异常\s+不可再预定", "业务前置检查异常"),
        (r"业务前置检查异常\s+请稍后再试", "业务前置检查异常"),
        # 价格售完 / 机票售完（去 "请重新查询 或致电专属客服" 尾巴）
        (r"您预订的价格已售完.*", "您预订的价格已售完"),
        (r"您本次机票预订失败.*", "机票预订失败"),
        # ip 异常
        (r"ip异常\s+请重试", "ip异常"),
        # 业务异常 验证已超时
        (r"业务异常\s*[-—]\s*验证已超时.*", "业务异常 验证已超时"),
        # 失信人（多渠道统一为一个标签）
        (r"乘客被国家机关列入失信人名单.*?(?:暂时无法预订机票|若已解除.*)?", "乘客为失信人"),
        (r"限制失信人在乘坐交通工具时选择飞机.*", "乘客为失信人"),
        # 重复预定（英文 + 中文统一）
        (r"Duplicate booking:[^\n]+", "重复预定"),
        # 占限额失败 / 0 <a href> 噪声
        (r"占限额失败\s*<[^>]*>", "占限额失败"),
        (r"^\s*0\s*<[^>]*>\s*$", ""),

        # === v10.1（2026-06-22）新增：账号标记 + 后缀 + 杂项 ===
        # 7) `[账号ID!]` 前缀（如 `[200308LSY!]`），不是 `[回调消息]`（中文业务前缀）才删
        # v10.2 修复：账号 ID 首字符可能是数字（200308LSY），首字符改成 `[A-Za-z0-9]`
        # 注：`--账号` 后缀已合并进规则 3 渠道白名单处理
        (r"^\s*\[[A-Za-z0-9][A-Za-z0-9_!*@.-]{2,}!?\]\s*", ""),
        # 9) agoda `[回调消息]...` 数值/子描述归一
        (r"\[回调消息\]\s*亏损拦截！拦截金额[:：]\s*[\d.]+", "亏损拦截 (回调消息)"),
        (r"\[回调消息\]\s*暂不支持多人单", "暂不支持多人单 (回调消息)"),
        (r"\[回调消息\]\s*未匹配到对应航班", "未匹配到对应航班 (回调消息)"),
        (r"\[回调消息\]\s*获取货币汇率失败", "获取货币汇率失败 (回调消息)"),
        (r"\[回调消息\]\s*该渠道暂不支持该乘机人类型", "该渠道暂不支持该乘机人类型 (回调消息)"),
        (r"\[回调消息\]\s*起飞时间不匹配", "起飞时间不匹配 (回调消息)"),
        (r"\[回调消息\]\s*预定环节[:：]该订单需要护照号", "需要护照号 (回调消息)"),
        (r"\[回调消息\]\s*航班搜索超时未找到匹配航班", "航班搜索超时 (回调消息)"),
        (r"\[回调消息\]\s*Target page context or browser has been closed", "Target page context closed (回调消息)"),
        (r"\[回调消息\]\s*预订失败\s*人工核实[:：]\s*此预订似乎是重复预订。?", "预订失败 重复预订 (回调消息)"),
        (r"\[回调消息\]\s*支付环节\s*考虑银行卡问题\s*人工核实[:：]\s*支付未完成", "支付环节 银行卡问题 (回调消息)"),
        (r"\[回调消息\]\s*未知错误\s*请重试", "未知错误 (回调消息)"),
        (r"\[回调消息\]\s*航线查询异常", "航线查询异常 (回调消息)"),
        (r"\[回调消息\]\s*请人工检查支付结果", "请人工检查支付结果 (回调消息)"),
        (r"\[回调消息\]\s*\[娟婷中行\d+\]\s*页面文字[:：].+", "页面文字异常 (回调消息)"),
        # 10) 到达/起飞时间不一致（数值归一）
        (r"到达时间不一致[:：]\s*\d{1,2}[:：]\d{2}", "到达时间不一致"),
        (r"起飞时间不一致[:：]\s*\d{1,2}[:：]\d{2}", "起飞时间不一致"),
        # 11) An unknown error / Connection reset / 5004 错误码前缀
        (r"An unknown error occurred\.?", "未知错误"),
        (r"Connection reset", "网络异常"),
        (r"^5004\|", ""),
        (r"^500$", "HTTP 500"),
        (r"^_086$", "086"),
        # 12) 业务子类合并
        (r"key获取失败", "Key 获取失败"),
        (r"生成临时订单异常", "生单失败"),
        (r"确认订单失败[:：]创建订单失败[:：]预订PNR失败", "预订PNR失败"),
        (r"确认舱位失败\s*请重试", "确认舱位失败"),
        (r"组合产品信息已变化.*?下单", "组合产品信息已变化"),
        (r"在售舱位发生变换.*?查询", "在售舱位发生变换"),
        (r"匹配到多个订单\s*请人工处理", "匹配到多个订单"),
        (r"取消保险优惠失败\s*请重试", "取消保险优惠失败"),
        (r"当前手机号码存在安全风险.*?修改", "手机号码存在安全风险"),
        (r"联系人姓名输入过长.*?字", "联系人姓名过长"),
        (r"航线查询失败\s*请重订", "航线查询失败"),
        (r"获取失败\s*请重订", "获取失败"),
        (r"添加到产品.*?数量为\d+\s*实际数量为\d+。?", "乘客数量无效"),
        (r"获取bookingId异常", "获取 bookingId 异常"),
        (r"获取s6\s*cookie失败\s*请重试", "获取 s6 cookie 失败"),
        (r"乘机人已存在或乘机人数量已满", "乘机人已存在或满"),
        (r"参数certNo不能为空", "证件号不能为空"),
        (r"抱歉\s*管家为您占座失败.*?舱位预订。?", "管家占座失败"),
        (r"登录ip异常\s*请重试", "ip异常"),
        (r"登陆失败请重试", "登录失败"),
        # 13) `[回调消息]xxx` 通用 fallback：剩余未匹配的具体业务，统一保留 "(回调消息)" 标识
        (r"^\[回调消息\]\s*", "(回调消息) "),

        # === v10.2（2026-06-22）第二轮精准修复 ===
        # 14) 5020 失信人法条
        (r"^5020\|.*", "乘客为失信人"),
        # 15) 失信人长尾巴
        (r"乘客为失信人\s+暂时无法预订机票.*", "乘客为失信人"),
        # 16) 下单时异常尾部子描述
        (r"下单时异常\s+请人工核\S+", "下单时异常 请人工查询"),
        # 17) 乘机人已预订相同行程
        (r"乘机人已预订相同行程订单.*", "乘机人已预订相同行程"),
        # 18) 起飞时间不一致数值归一
        (r"起飞时间不一致[:：]\s*\d{1,2}[:：]\d{2}", "起飞时间不一致"),
        # 19) 暂无价格 / 边缘
        (r"暂无价格!?", "暂无价格"),
        # 20) `__` / `__003` 乱码（多个下划线开头）
        (r"^_{2,}\s*\d*$", "(无)"),
        # 21) 当前航班已售完
        (r"当前航班已售完", "当前航班已售完"),
        # 22) 年龄限制购票（双语）
        (r"年龄被限制购票/Age-restricted", "年龄被限制购票"),
        # 23) 起飞时间不一致
        (r"起飞时间不一致[:：]\s*\d{1,2}[:：]\d{2}", "起飞时间不一致"),
        # agoda 回调消息（统一加 "(回调消息)" 后缀区分）
        (r"\[回调消息\]\s*未知错误\s*请重试", "未知错误 (回调消息)"),
        (r"\[回调消息\]\s*航线查询异常", "航线查询异常 (回调消息)"),
        (r"\[回调消息\]\s*请人工检查支付结果", "请人工检查支付结果 (回调消息)"),
        # ERR_ (未知错误)
        (r"^ERR_?\s*$", "ERR"),
        # 页面停留超时（去 "请刷新后获取最新页面。" 尾巴）
        (r"您在此页面停留超过20分钟.*?页面。?", "页面停留超过20分钟"),
        # Proxy tunnel 整段（前面不管剩什么，统一成一个标签）
        (r"Unable to tunnel through proxy[^\n]+", "Unable to tunnel through proxy"),
        # JSON 解析错误 / Python 空引用
        (r"Number Array Object or token[^\n]+", "JSON 解析异常"),
        (r"NoneType[^\n]+", "Python 对象空引用"),
        # 下单异常
        (r"下单时异常\s+请人工查询是否下单成功", "下单时异常 请人工查询"),
        (r"下单失败\s+此账号没有匹配到订单", "此账号没有匹配到订单"),
        # 护照 / 实名 / 证件
        (r"请填写正确的护照号码", "护照号码不正确"),
        (r"暂时只支持护照", "仅支持护照"),
        (r"此单需要实名认证", "需要实名认证"),
        (r"该渠道暂不支持该证件类型", "渠道不支持该证件类型"),
        # 询价数据失效
        (r"询价数据失效.*", "询价数据失效"),
        # 登录状态
        (r"登录状态失效\s+请维护", "登录状态失效"),
        # 繁体 → 简体
        (r"請重新搜尋以獲取最新結果", "请重新搜索获取最新结果"),
        # 占限额失败（去 HTML 尾巴；和上面那条合并）
        (r"占限额失败\s*<[^>]*>", "占限额失败"),
    ],

    # === 预定环节 - 未匹配规则族 ===
    "预定环节-未匹配规则": [
        # 3 个变体 153 单：没有匹配到自动出票规则 / 未找到出票规则 / 初筛没有匹配出票规则
        (r"(没有匹配到自动出票规则|未找到出票规则|初筛没有匹配出票规则)", "未匹配到出票规则"),
    ],

    # === 预定环节 - 订单已完结族 ===
    "预定环节-订单已完结": [
        # 2 个变体 16 单："原平台状态检测失败 原因:订单已完结..." vs "订单已完结..."
        (r"^原平台状态检测失败\s*原因[:：]\s*", ""),
    ],

    # === 预定环节 - 渠道账号为空族 ===
    "预定环节-渠道账号为空": [
        # 7 变体 93 单
        # 1) 短文本 "获取反采同程APP账号为空" / "获取反采同程账号为空" / "获取反采飞猪官网账号为空" / "获取春秋官网账号为空"
        # 归一为 "账号为空"（去掉渠道名差异）
        (r"获取[^\s]+账号为空", "账号为空"),
        # 2) 长文本 "预定环节 原因为:询价失败:未获取到价格反采同程APP 反采同程询价异常 获取反采同程APP账号为空 反采同程APP"
        # 删空冗余前缀，剩 "账号为空 [渠道名]"
        (r"^预定环节\s*原因为[:：]\s*询价失败[:：]\s*未获取到价格[^\s]+\s*[^\s]+询价异常\s*", ""),
    ],

    # === 取票环节族 ===
    "取票环节-取票异常": [
        # "取票环节 当前状态为:" (191+32) vs "取票环节 当前订单状态为:" vs "当前订单状态为:" 归一
        # 注意：原 cleaned 字符串可能以"取票环节 原因为:"开头，"取票环节 当前状态为:"在中间
        (r"取票环节\s*当前(订单)?状态为[:：]\s*", "当前订单状态为: "),
        # 各种子状态归一
        (r"暂时没有票号", ""),
        (r"订单状态为空", ""),
        (r"请求错误未查询到订单信息", ""),
        (r"取消订单失败", ""),
        (r"(已取消|待支付|待出票|已支付\s*出票中)", ""),
        (r"未匹配到邮件或匹配到多条邮件\s*请人工核实", ""),
        (r"\bip异常\b", "ip异常"),
        (r"用户令牌错误或用户登录已过期", ""),
    ],

    # === 验真环节族 ===
    # v10.x（2026-07-26）：验真异常 99 单变体太多（"-:9C 客票验真 乘客 · 报错: Read timed out" 等），
    #   跨航司同类错误（Read timed out / Server disconnected / 未知错误）应该合并。
    #   用户反馈"航司一致+报错一致的可以归类到一起" → 启用族内归一
    #   注意: 仅"验真环节-验真异常"族启用, 其他族保持 v10.5 行为 (不归一, 保留变体)
    "验真环节-验真异常": [
        # 1) 主要 pattern: "验真异常 -:航司 客票验真 乘客 · 报错: 原因" / "验真异常 -:航司 客票验真 乘客: 报错: 原因"
        #    例: "验真异常 -:MF 客票验真 乘客: 报错: Read timed out" → "验真异常 报错: Read timed out"
        #    航司支持数字+字母 (9C/7C) / 纯字母 (VJ/MF/HX) / 数字-字母 (731-MF)
        #    注: "乘客" 和 "报错" 中间可能是 " · " / ": " / " " 等任意分隔
        #    注: 还有 "验真异常 -731-:MF 客票验真" (数字+冒号+航司) 的变体
        (r"^验真异常\s+-:?(\d+-:)?(\d*-)?[A-Z0-9]{1,3}[:：]?\s*客票验真\s*·?\s*乘客[\s:：·]*·?\s*报错[:：]?\s*", "验真异常 报错: "),
        # 2) 没航司的变体: "验真异常 客票验真 乘客 · 报错: 原因" / "验真异常 客票验真 乘客: 报错: 原因"
        (r"^验真异常\s+客票验真\s*·?\s*乘客[\s:：·]*·?\s*报错[:：]?\s*", "验真异常 报错: "),
        # 3) 带订单号的变体: "验真异常 -5CF4S2: 客票验真 乘客 · 报错: 原因"
        (r"^验真异常\s+-[\w]+:[\w]*\s*客票验真\s*·?\s*乘客[\s:：·]*·?\s*报错[:：]?\s*", "验真异常 报错: "),
        # 4) 兜底: "验真异常 -:航司 客票验真 乘客: 原因" (没"· 报错:"中间段)
        (r"^验真异常\s+-:?(\d+-:)?(\d*-)?[A-Z0-9]{1,3}[:：]?\s*客票验真\s*·?\s*乘客[:：]?\s*", "验真异常 "),
        # 5) 订单号+直接报错: "验真异常 -5CF4S2: 证件号不符" / "验真异常 -731-:xxx"
        (r"^验真异常\s+-[\w]+:[\w]*[:：]?\s*", "验真异常 "),
        # 6) 兜底: 删"-:航司"或"-: " (如 "验真异常 -: 未知错误" → "验真异常 未知错误")
        (r"^验真异常\s+-:?\s*[A-Z0-9]{1,3}[:：]?\s*", "验真异常 "),
        # 7) 没"-"但有航司的: "验真异常 MF 客票验真 乘客 · 报错: 原因" / "验真异常 客票验真 乘客: 报错: 原因"
        (r"^验真异常\s+[A-Z0-9]{1,3}\s*客票验真\s*·?\s*乘客[\s:：·]*·?\s*报错[:：]?\s*", "验真异常 报错: "),
        # 8) 兜底: 删"-: "或"-:" 任何非字母数字前缀 (兜底, 上面规则匹配不到时)
        (r"^验真异常\s+-:?\s*", "验真异常 "),
    ],

    # === 支付环节族 ===
    "支付环节-虚拟卡失败": [
        # "开卡成功 查询详情失败 卡号:原因:卡详情获取为空,请重试" → "开卡成功 查询详情失败"
        (r"开卡成功\s*查询详情失败\s*卡号[:：]\s*原因[:：][^,，]+", "开卡成功 查询详情失败"),
        # "开卡成功 查询详情失败 卡号:xxx" → "开卡成功 查询详情失败"（卡号噪音删空）
        (r"开卡成功\s*查询详情失败\s*卡号[:：][^\s,，:：]+", "开卡成功 查询详情失败"),
        # "开卡失败 原因:Cannot invoke..." / "开卡失败 原因:system error" → 统一归"开卡失败"
        (r"开卡失败\s*原因[:：].*", "开卡失败"),
        # "开卡失败" + daily maintenance window 整段归一
        (r"开卡失败\s*原因[:：]daily maintenance window[^,，]*", "开卡失败"),
    ],
    "支付环节-支付异常": [
        # "获取支付结果失败人工核实" 删空
        (r"获取支付结果失败人工核实", ""),
        # "请重试" 删空
        (r"\s*请重试", ""),
        # "未知异常" 删空
        (r"\s*未知异常", ""),
        # "余额不足" 删空
        (r"\s*余额不足", ""),
        # "自动扫码未成功" 删空
        (r"\s*自动扫码未成功", ""),
        # "支付前校验失败..." 删空
        (r"\s*支付前校验失败[\w/\s]*", ""),
        # "打开网页失败 报错原因..." 删空
        (r"打开网页失败\s*报错原因[^,，:：]+", ""),
        # "支付环节:insufficient balance" 删空
        (r"支付环节[:：]?insufficient balance", ""),
        # "请人工核实支付宝6039" 数字删空
        (r"请人工核实支付宝\d+", "请人工核实支付宝"),
        # "请人工核实ITrave余额支付" 删空
        (r"请人工核实ITrave余额支付", "请人工核实"),
        # 网络错误
        (r"\s*Read\s*timed\s*out", ""),
        (r"(CHECK_LOGIN_CITY_ERROR|登录失败|未知错误|获取支付金额失败|SSL handshake\s*failed|certificate verify\s*failed)", ""),
        # "支付时超时" 删空
        (r"\s*支付时超时", ""),
        # "支付异常" 删空
        (r"\s*支付异常", ""),
        # "请人工核实:已预订 请人工核实" 整段归一
        (r"请人工核实[:：]已预订\s*请人工核实", "请人工核实"),
    ],

    # === 系统环节 - Token失败族 ===
    "系统环节-Token失败": [
        # "原平台状态检测失败 原因:获取token失败:..." vs "获取token失败:..."
        (r"^原平台状态检测失败\s*原因[:：]\s*", ""),
        # ":: gateway.xiangshangsl.com" 末尾域名删空
        (r"::\s*[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}", ""),
        # Jackson 错误细节："Number Array Object or token '' 'true' or 'false') at [Source: ..."
        (r"\s*Number\s*Array\s*Object\s*or\s*token[^\n]*", ""),
        # 末尾 ": " 删空
        (r"[:：]\s*$", ""),
    ],

    # === 系统环节 - 订单处理超时族 ===
    "系统环节-订单处理超时": [
        # 只有 1 种文本，不需要规则
    ],

    # === 平台环节 - 状态监测族 ===
    "平台环节-状态监测": [
        # 末尾 `-` 差异——已经被 clean_reason_text 末尾清理处理
    ],

    # === 平台环节 - 出票费审核族 ===
    "平台环节-出票费审核": [
        # 25 单只有 1 种文本，不需要规则
    ],

    # === 人工环节 - 重复订单族 ===
    "人工环节-重复订单": [
        # 247 + 82 都是 "订单存在重复"——Counter 已经去重（之前 JSON 看到 2 条是 v7 旧数据）
    ],

    # === 人工环节 - 辅营订单族 ===
    "人工环节-辅营订单": [
        # 只有 1 种文本
    ],

    # === 人工环节 - 订单取消族 ===
    "人工环节-订单取消": [
        # 只有 1 种文本
    ],

    # === 其他环节 - 兜底族 ===
    "其他环节-兜底": [
        # "请人工核实:已预订 请人工核实" 归一
        (r"^请人工核实[:：]已预订\s*请人工核实\s*", "请人工核实 "),
        (r"\s*请人工核实支付宝", " 请人工核实支付宝"),
        # 各种 IP 错误已在全局骨架归一器处理（IP+端口+Jackson+Dubbo）
        # "Index 0 out of bounds for length 0" 归一
        (r"Index 0 out of bounds for length 0", "Java 数组越界"),
        # "Cannot invoke..." 归一
        (r"Cannot invoke\s+\"[^\"]+\"\s+because\s+[^\",，；;。]+", "Java 反射异常"),
        # "argument 'content' is..." 删空
        (r"argument\s+\"[^\"]+\"\s+is[^,，:：]*", ""),
        # "开卡成功 查询详情失败 卡号: 原因:..." 删空
        (r"开卡成功\s*查询详情失败\s*卡号[:：]\s*[^,，:：]*", ""),
        # Dubbo 错误详细："Failed to invoke the method in the service com.xxx Tried 3 times of the providers [] (1/1) from the registry on the consumer using the dubbo version 3.2.10. Last error is: Invoke remote method timeout. method: provider: service cause: Timeout after 3000ms waiting for result"
        # IP/端口 已被全局骨架归一器吃掉，剩余归一
        (r"Failed to invoke the method in the service\s+[\w.]+\s+Tried\s+\d+\s+times\s+of\s+the\s+providers\s+\[\]\s*\(\d+/\d+\)\s+from\s+the\s+registry[^,，：:]*", "Dubbo 调用超时"),
        (r"on the consumer using the dubbo version[^\n,，；;。]*", ""),
        (r"Last error is:\s*Invoke remote method timeout\.[^\n,，；;。]*", "Dubbo 调用超时"),
        (r"method:\s*provider:\s*service\s*cause:\s*[^,，；;。\n]*", ""),
        # Jackson 错误："Number Array Object or token 'true' or 'false') at [Source: ..."
        (r"Number\s*Array\s*Object\s*or\s*token[^\n,，；;。]*", ""),
        (r"\)\s*at\s*\[Source:[^\n,，；;。]*line:\s*\d+\s*column:\s*\d+\]?", ""),
        # 单纯 IP 残留
        (r"^\s*[\w\-]+\s*$", ""),
    ],

    # === 其他环节 - 空原因族 ===
    "其他环节-空原因": [
        # "(无)" / "(空)" 归一
        (r"\(无\)|\(空\)", "(无)"),
    ],

    # === 回填环节 - 主动回填族 ===
    "回填环节-主动回填": [
        # 37+1 都是 "回填原平台环节"——Counter 已去重
    ],

    # === 预定环节 - 亏损过大 - 其他渠道族 ===
    "预定环节-亏损过大-其他渠道": [
        # 6 个不同渠道的"亏损大于"——保留渠道差异（按用户期望，渠道不同不合并）
    ],

    # === 预定环节 - 证件异常族 ===
    "预定环节-证件异常": [
        # 147 单只有 1 种文本
    ],

    # === 预定环节 - 利润过大族 ===
    "预定环节-利润过大": [
        # 4 个不同渠道的"利润大于"——保留渠道差异
    ],

    # === 预定环节 - 价格不符族 ===
    "预定环节-价格不符": [
        # 60 单只有 1 种文本
    ],

    # === 系统环节 - 定时维护族 ===
    "系统环节-定时维护": [
        # 11 单只有 1 种文本
    ],

    # === 系统环节 - 卡余额不足族 ===
    "系统环节-卡余额不足": [
        # 10 单只有 1 种文本
    ],

    # === 人工环节 - 补抓单转人工族 ===
    "人工环节-补抓单转人工": [
        # 5 变体 13 单："补抓单订单转人工" / "处理订单: 有处理器执行异常转人工 原因列表:[:java.lang.Exception: 锁单失败 订单状态异常 请谨慎处理!]" / "[:cn.hutool.core.io.: : elephant.xiangshangsl.com]" / "[:cn.hutool.http.: Read timed out]"
        # 归一为 "补抓单订单转人工"（按触发时机同族）
        (r"^处理订单[:：]\s*有处理器执行异常转人工\s*原因列表[:：]\[?", "补抓单订单转人工 "),
        # 详细错误 [error] 整段删空
        (r"\s*[:：][a-zA-Z0-9_.]+(?::\s*[^,，；;。\]]+)?\]?\s*$", ""),
    ],

    # === 预定环节 - 询价失败-其他渠道族 ===
    "预定环节-询价失败-其他渠道": [
        # 15 变体 79 单（淘宝国际 / 飞猪 / 同程 / 瑞安 / 航班管家）
        # 1) 飞猪类："反采淘宝国际价格细则异常" / "反采飞猪接口" → 归一为 "飞猪接口 询价失败"
        (r"反采淘宝国际价格细则异常[:：][^,，]+", "飞猪接口 询价失败"),
        # 2) 同程类："航班筛选异常..." → "航班筛选异常"
        (r"^询价失败[:：]未获取到价格反采同程\s*航班筛选异常[^,，]*", "同程 询价失败 航班筛选异常"),
        # 3) 瑞安类
        (r"^询价失败[:：]未获取到价格瑞安官网\s*\[FR官网\]", "瑞安官网 询价失败"),
    ],
}


def family_sub_normalize(reason: str, family: str) -> str:
    """族内二级归一。

    设计变更（2026-07-26）：
    - v10.5（2026-06-22）起族内归一被禁用（保留变体原始信息，让业务看清全貌）
    - v10.x（2026-07-26）部分恢复族内归一：仅"验真环节-验真异常"族启用
      原因: 99 单验真异常变体太多（"-:9C 客票验真 乘客 · 报错: Read timed out" 跨航司同类重复），
           用户反馈"航司一致+报错一致的可以归类到一起"
    - 其他族保持 v10.5 行为: 不归一, 保留变体原始信息

    含义：
    - 族聚合（REASON_FAMILY_RULES）已经把"相似的字样"归到同一族（如"预定环节-预定异常"），
      这是用户要的"合并"。
    - 族内的具体变体（如"预定环节 原因为:反采同程" / "预定环节 原因为:内部程序异常 反采同程"）
      要保留原始 cleaned 文本，让业务能看清全貌。
    - 例外: 验真环节变体太多（"航司+客票验真+乘客+报错"组合），族内归一让"Read timed out"跨航司合并
    """
    s = reason.strip()
    # 仅"验真环节-验真异常"族启用族内归一
    if family == "验真环节-验真异常":
        rules = FAMILY_SUB_NORMALIZE_RULES.get(family, [])
        for pattern, replacement in rules:
            s = re.sub(pattern, replacement, s)
        # 清理冗余空白
        s = re.sub(r"\s+", " ", s).strip()
    return s


def sync_raw(force=False):
    """v10.13（2026-06-29）：把 DATA_DIR 的新 xlsx 增量同步到 RAW_DIR（不可变 parquet）。

    v10.14.4（2026-07-02）：加 force 参数
    - 默认增量：mtime 变化或 parquet 不存在时才重转
    - force=True：忽略 mtime 检查，强制全转（xlsx 重新上传但 mtime 顺序倒挂时用）
    """
    os.makedirs(RAW_DIR, exist_ok=True)
    # 2026-12-30：elephant xlsx 通道关闭开关（与 auto_sync/config.py 同一开关文件）
    # 关闭后不再把 DATA_DIR 的 xlsx 转成 parquet，raw 只由接口适配层生成。
    _xlsx_flag = os.path.join(OUT_DIR, "auto_sync", "data", "xlsx_channel.disabled")
    if os.path.exists(_xlsx_flag) or os.environ.get("AUTO_SYNC_XLSX_CHANNEL", "").strip().lower() in (
            "off", "0", "false", "no", "disabled"):
        print("[sync] xlsx 通道已关闭，跳过 xlsx → parquet 转换（raw 仅来自接口）")
        return sorted([f.replace(".parquet", "") for f in os.listdir(RAW_DIR)
                       if re.match(r"\d{4}-\d{2}-\d{2}\.parquet", f)])
    xlsx_files = sorted([f for f in os.listdir(DATA_DIR)
                        if re.match(r"\d{4}-\d{2}-\d{2}\.xlsx", f) and not f.startswith("~$")])
    converted = 0
    skipped = 0
    if force:
        print(f"[sync] --force 模式：强制全转 {len(xlsx_files)} 个 xlsx")
    for f in xlsx_files:
        date = f.replace(".xlsx", "")
        xlsx_path = os.path.join(DATA_DIR, f)
        parquet_path = os.path.join(RAW_DIR, f"{date}.parquet")
        if not force:
            xlsx_mtime = os.path.getmtime(xlsx_path)
            if os.path.exists(parquet_path) and os.path.getmtime(parquet_path) >= xlsx_mtime:
                skipped += 1
                continue
        try:
            df = pd.read_excel(xlsx_path, sheet_name=0, engine="openpyxl")
            df.to_parquet(parquet_path, index=False)
            converted += 1
            print(f"  [sync] {f} -> {date}.parquet ({len(df)} 单)")
        except Exception as e:
            print(f"  [sync] {f} 失败: {e}")
    print(f"[sync] xlsx={len(xlsx_files)}, 新转={converted}, 跳过={skipped}")
    # 返回 raw 目录所有 parquet 的 dates
    parquet_files = sorted([f.replace(".parquet", "") for f in os.listdir(RAW_DIR)
                            if re.match(r"\d{4}-\d{2}-\d{2}\.parquet", f)])
    return parquet_files


def load_all():
    """v10.13：改为从 RAW_DIR 读 parquet（比 xlsx 快 20 倍）。
    保留函数名 + 接口不变，main() 不感知差异。
    """
    parquet_files = sorted(glob.glob(os.path.join(RAW_DIR, "*.parquet")))
    print(f"[加载] {len(parquet_files)} 个 parquet")
    dfs = []
    for f in parquet_files:
        bn = os.path.basename(f)
        m = re.match(r"(\d{4}-\d{2}-\d{2})\.parquet", bn)
        if not m:
            continue
        try:
            df = pd.read_parquet(f)
            df["_file_date"] = m.group(1)
            dfs.append(df)
        except Exception as e:
            print(f"  [{bn}] 失败: {e}")
    df_all = pd.concat(dfs, ignore_index=True)
    print(f"[加载] 总计 {len(df_all)} 单")
    return df_all


def classify(df):
    """v9 业务定义切分（用户 2026-06-14 修正）

    4 路径定义（v9）：
      C 最高优先级（且**绝对优先**，不计入自动化分析）：
          第一次失败原因含"手工政策转人工并派单" → 一律归 C
          （不管最终有没有被救回来、平台有没有出票，都不算自动化救场）
      A = OR
          (1) 平台状态 ∈ SUCCESS_STATUSES  AND  最后锁定人 = 空
          (2) 平台状态 ∈ {支付成功等待出票, 待出票, 未出票}
              AND  订单状态.1 ≠ 留单订单  AND  最后锁定人 = 空
      B = OR
          (1) 平台状态 ∈ SUCCESS_STATUSES  AND  最后锁定人 ≠ 空
          (2) 平台状态 ∈ {支付成功等待出票, 待出票, 未出票}
              AND  最后锁定人 ≠ 空
      D = 兜底（以上 A/B/C 都不满足的全部进 D，含留单订单）

    v9 vs v8 关键差异：C 订单转人工不再被 A/B 抢走。
    v8 里"手工政策但被救回来"的订单会被算成 B，v9 全部强制归 C。
    """
    plat = df["平台状态"].fillna("").astype(str).str.strip()
    is_succ = plat.isin(SUCCESS_STATUSES)
    plat_pending = plat.isin({"支付成功等待出票", "待出票", "未出票"})
    lock = df["最后锁定人"].fillna("").astype(str).str.strip()
    lock_empty = lock == ""
    first_reason = df["第一次失败原因"].fillna("").astype(str).str.strip()
    # 2026-07-29: 辅营订单也归 C 路径 (政策强制人工), 不算"自动失败救场"
    #   之前辅营 685 单/月 算 B 路径, 让 B 路径 KPI 虚高 + 自动分析 Top 20 列"修了能提升 A 成功率"误导
    #   实际: 辅营订单是业务上人工处理, 不是"自动失败后人工救场"
    is_pure_manual = first_reason.str.contains(MANUAL_KEY, regex=False) | first_reason.str.contains("辅营", regex=False)

    # 订单状态.1（区分留单订单）
    hold_status = df["订单状态.1"].fillna("").astype(str).str.strip() if "订单状态.1" in df.columns else pd.Series("", index=df.index)
    is_hold = hold_status == HOLD_STATUS

    path = pd.Series("D", index=df.index)  # 默认 D（兜底）

    # C：政策强制人工（最高优先级，**不计入自动化分析**，不参与 A/B 抢单）
    path[is_pure_manual] = "C"

    # A：OR 条件（**排除掉 C**，避免 C 被覆盖）
    not_c = ~is_pure_manual
    path[is_succ & lock_empty & not_c] = "A"                                       # (1) 成功 + 没人锁
    path[plat_pending & (~is_hold) & lock_empty & not_c] = "A"                     # (2) 等待出票 + 不是留单 + 没人锁

    # B：OR 条件（**排除掉 C**）
    path[is_succ & (~lock_empty) & not_c] = "B"                                    # (1) 成功 + 有人锁
    path[plat_pending & (~lock_empty) & not_c] = "B"                              # (2) 等待出票 + 有人锁

    # D：剩下的（兜底，含留单订单、真烂尾）
    # 留单订单会进 D 因为 plat_pending 命中但 is_hold=True 被 A 排除，B 也没有匹配
    # C 已经守住，不会被 A/B 抢

    df["path"] = path
    return df


def safe_num(series):
    # 2026-07-28: 过滤 control character 防止 xlsx 脏数据 (利润字段含 \x12 等) 写进 JSON
    # 之前 dashboard_data.json 有 1 个 \x12 字符在 airline "TO" 的 profit_sum 里, 触发 jsDelivr 解析失败
    if series.dtype == object:
        # 数字字符串 + 数字 + NaN, to_numeric errors="coerce" 全部转数字 (非数字含 \x12 等 → NaN)
        return pd.to_numeric(series.astype(str).str.replace(r"[\x00-\x1f\x7f]", "", regex=True), errors="coerce").dropna()
    return pd.to_numeric(series, errors="coerce").dropna()


# 2026-07-22 新增: 订单分析（拆分/重复/往返/中转/多人）
# 业务规则:
#   - 拆分订单: 订单拆分 = 1
#   - 重复订单: 是否重复 = "重复" (非"正常")
#   - 往返订单: 航段=2 且 seg1.from == seg2.to AND seg1.to == seg2.from
#               例: PVG-CJU / CJU-PVG
#   - 中转订单: 航段=2 且 seg1.to == seg2.from AND seg1.from != seg2.to
#               例: PVG-CJU / CJU-NRT (中转点 = CJU)
#   - 多人订单: 乘客数量 >= 2
#   - 儿童订单: 暂不分析
def compute_fuying_luggage(df):
    """辅营行李订单明细 (2026-07-29 新增)
    - 数据源: 第一次失败原因 = "辅营行李订单,人工处理" 的订单 (path=C 下的子分类)
    - 输出: count + by_platform + by_airline + cross_platform_airline (热力图)
    - 跟"订单分析"5 维度平行, 但只输出"平台 × 航司"热力图
    """
    FUYING_KEY = "辅营行李订单"
    mask = df["第一次失败原因"].fillna("").astype(str).str.contains(FUYING_KEY, regex=False, na=False)
    sub = df[mask]
    out = {"count": int(len(sub))}
    if len(sub) == 0:
        return out

    platform = sub["平台"].fillna("").astype(str).str.strip().replace("", "未知")
    airline = sub["航空公司列表"].fillna("").astype(str).str.strip().replace("", "未知")

    out["by_platform"] = {str(k): int(v) for k, v in platform.value_counts().items()}
    out["by_airline"] = {str(k): int(v) for k, v in airline.value_counts().head(15).items()}

    # 平台 × 航司 交叉矩阵（用于热力图）
    cross = (
        sub.assign(_platform=platform, _airline=airline)
            .groupby(["_platform", "_airline"])
            .size()
            .unstack(fill_value=0)
    )
    # 平台按总数降序, 航司按总数降序, 都取 top 15
    top_platforms = platform.value_counts().head(15).index.tolist()
    top_airlines = airline.value_counts().head(15).index.tolist()
    cross_top = cross.loc[cross.index.isin(top_platforms), cross.columns.isin(top_airlines)]

    out["cross_platform_airline"] = {
        "platforms": [str(x) for x in cross_top.index.tolist()],
        "airlines": [str(x) for x in cross_top.columns.tolist()],
        "matrix": cross_top.values.astype(int).tolist(),
    }
    return out


def compute_deadline(df):
    """产品时限分析 (2026-07-30 新增)
    - 公式: 产品时限(分钟) = 最新截止日期 - 平台时间
    - 业务含义: 还剩多少时间出票 (越小越紧迫)
    - 输出:
      - summary: 总数 / 中位 / P10 / 7 档分布
      - by_platform: 各平台 中位 + P10 + n
      - by_airline:  各航司 中位 + n (top 30)
      - matrix:      平台 × 航司 中位分钟
    """
    out = {"count": 0}
    # 1. 算 产品时限
    plat_t = pd.to_datetime(df["平台时间"], errors="coerce")
    deadline = pd.to_datetime(df["最新截止日期"], errors="coerce")
    valid_mask = plat_t.notna() & deadline.notna()
    if valid_mask.sum() == 0:
        return out

    df_v = df.loc[valid_mask].copy()
    df_v["_deadline_min"] = (deadline[valid_mask] - plat_t[valid_mask]).dt.total_seconds() / 60
    # 过滤掉负值（数据异常）
    df_v = df_v[df_v["_deadline_min"] >= 0]

    series = df_v["_deadline_min"]
    n = int(len(df_v))
    if n == 0:
        return out

    # 2. 整体分布
    def q(p): return round(float(series.quantile(p)), 1)
    dist = {
        "under_15min":  int((series < 15).sum()),
        "under_30min":  int((series < 30).sum()),
        "under_1h":     int((series < 60).sum()),
        "1_3h":         int(((series >= 60)  & (series < 180)).sum()),
        "3_12h":        int(((series >= 180) & (series < 720)).sum()),
        "12_24h":       int(((series >= 720) & (series < 1440)).sum()),
        "over_24h":     int((series >= 1440).sum()),
    }
    out["count"] = n
    out["avg_min"]   = round(float(series.mean()), 1)
    out["median_min"] = round(float(series.median()), 1)
    out["p10_min"]    = q(0.10)
    out["p25_min"]    = q(0.25)
    out["p75_min"]    = q(0.75)
    out["p90_min"]    = q(0.90)
    out["min_min"]    = round(float(series.min()), 1)
    out["max_min"]    = round(float(series.max()), 1)
    out["distribution"] = dist
    out["under_1h_pct"] = round(dist["under_1h"] / n * 100, 2)

    # 3. 各平台聚合
    plat_series = df_v.groupby("平台")["_deadline_min"]
    plat_rows = []
    for plat, s in plat_series:
        if s.empty:
            continue
        plat_rows.append({
            "platform": str(plat) if pd.notna(plat) else "未知",
            "n": int(len(s)),
            "median_min": round(float(s.median()), 1),
            "p10_min": round(float(s.quantile(0.10)), 1),
            "avg_min": round(float(s.mean()), 1),
        })
    plat_rows.sort(key=lambda x: x["median_min"])
    out["by_platform"] = plat_rows

    # 4. 各航司聚合（拆分多航司）
    air_raw = df_v["航空公司列表"].fillna("").astype(str).str.strip()
    valid_air = air_raw != ""
    air_split = air_raw[valid_air].str.split(r"[,,;；\s]+", regex=True)
    air_exploded = air_split.explode()
    air_exploded = air_exploded[air_exploded.str.strip() != ""]
    df_air = df_v.loc[air_exploded.index].copy()
    df_air["_airline"] = air_exploded.values
    air_rows = []
    for air, g in df_air.groupby("_airline"):
        if not air:
            continue
        s = g["_deadline_min"]
        air_rows.append({
            "airline": str(air),
            "n": int(len(s)),
            "median_min": round(float(s.median()), 1),
        })
    air_rows.sort(key=lambda x: x["median_min"])
    out["by_airline"] = air_rows[:30]  # top 30

    # 5. 平台 × 航司 中位矩阵 (热力图)
    df_v["_platform"] = df_v["平台"].fillna("").astype(str).str.strip().replace("", "未知")
    # 复用上一步的 explode 结果
    df_matrix = df_air.copy()
    df_matrix["_platform"] = df_matrix["平台"].fillna("").astype(str).str.strip().replace("", "未知")

    # 只统计 ≥3 单的格子（避免噪音）
    cross = df_matrix.groupby(["_platform", "_airline"])["_deadline_min"].agg(
        n="count", median="median"
    ).reset_index()
    cross = cross[cross["n"] >= 3]

    # 平台按时限短→长 (median 升序)
    plat_order = sorted(cross["_platform"].unique(),
                        key=lambda p: cross[cross["_platform"] == p]["median"].min())
    # 航司按时限短→长
    air_order = sorted(cross["_airline"].unique(),
                       key=lambda a: cross[cross["_airline"] == a]["median"].min())

    matrix = []
    for plat in plat_order:
        row = []
        for air in air_order:
            sub = cross[(cross["_platform"] == plat) & (cross["_airline"] == air)]
            if len(sub) == 0:
                row.append(None)
            else:
                row.append(int(round(sub["median"].iloc[0])))
        matrix.append(row)

    out["matrix"] = {
        "platforms": plat_order,
        "airlines": air_order,
        "data": matrix,
    }

    return out


def compute_order_analysis(df):
    out = {"total": len(df)}
    n = len(df)
    if n == 0:
        return out

    # 1. 拆分订单
    split = df[df["订单拆分"] == 1]
    split_airline = split["航空公司列表"].fillna("").astype(str).str.strip().replace("", "未知").value_counts()
    # 航司 × 平台 交叉矩阵（用于热力图）
    split_airline_clean = split["航空公司列表"].fillna("").astype(str).str.strip().replace("", "未知")
    split_cross = (
        split.assign(_airline=split_airline_clean)
            .groupby(["_airline", "平台"])
            .size()
            .unstack(fill_value=0)
    )
    # 截断：航司 top 15 × 全量平台（按航司总数倒序）
    top_split_airlines = split_airline.head(15).index.tolist()
    split_cross_top = split_cross.loc[split_cross.index.isin(top_split_airlines)]
    cross_ap = {
        "airlines": [str(x) for x in split_cross_top.index.tolist()],
        "platforms": [str(x) for x in split_cross_top.columns.tolist()],
        "matrix": split_cross_top.values.astype(int).tolist(),
    }
    out["split"] = {
        "count": int(len(split)),
        "ratio": round(len(split) / n * 100, 2),
        "by_platform": {str(k): int(v) for k, v in split["平台"].value_counts().items()},
        "by_airline": {str(k): int(v) for k, v in split_airline.head(15).items()},
        "cross_airline_platform": cross_ap,
    }

    # 2. 重复订单（7 种子类全部展示）
    repeat = df[df["是否重复"] == "重复"]
    repeat_by_cat = repeat["重复订单分类"].fillna("未知").value_counts()
    # 重复分类 × 平台 交叉矩阵（用于热力图）
    repeat_cross = (
        repeat.assign(_cat=repeat["重复订单分类"].fillna("未知"))
            .groupby(["_cat", "平台"])
            .size()
            .unstack(fill_value=0)
    )
    cross_cp = {
        "categories": [str(x) for x in repeat_cross.index.tolist()],
        "platforms": [str(x) for x in repeat_cross.columns.tolist()],
        "matrix": repeat_cross.values.astype(int).tolist(),
    }
    out["repeat"] = {
        "count": int(len(repeat)),
        "ratio": round(len(repeat) / n * 100, 2),
        "by_category": {str(k): int(v) for k, v in repeat_by_cat.items()},  # 7 种子类全展示
        "by_platform": {str(k): int(v) for k, v in repeat["平台"].value_counts().items()},
        "cross_category_platform": cross_cp,
    }

    # 3/4. 往返 + 中转（航段=2）
    def parse_list(s):
        s = str(s or "").strip()
        if not s: return []
        return [x for x in __import__("re").split(r"[,,;；\s]+", s) if x]

    df2 = df.copy()
    df2["_from_list"] = df2["出发机场列表"].fillna("").apply(parse_list)
    df2["_to_list"] = df2["到达机场列表"].fillna("").apply(parse_list)

    def classify_route(r):
        f = r["_from_list"]
        t = r["_to_list"]
        if len(f) != 2 or len(t) != 2:
            return None
        if f[0] == t[1] and f[1] == t[0]:
            return "round_trip"  # 往返
        if f[1] == t[0] and f[0] != t[1]:
            return "transfer"   # 中转
        return None

    df2["_route_type"] = df2.apply(classify_route, axis=1)
    rt = df2[df2["_route_type"] == "round_trip"]
    tr = df2[df2["_route_type"] == "transfer"]

    def route_str(r):
        return f"{r['_from_list'][0]}-{r['_from_list'][1]} / {r['_to_list'][0]}-{r['_to_list'][1]}"

    out["round_trip"] = {
        "count": int(len(rt)),
        "ratio": round(len(rt) / n * 100, 2),
        "samples": [route_str(r) for _, r in rt.head(50).iterrows()],
        "by_airline": {str(k): int(v) for k, v in
                       rt["航空公司列表"].fillna("").astype(str).str.strip().replace("", "未知").value_counts().head(10).items()},
    }
    out["transfer"] = {
        "count": int(len(tr)),
        "ratio": round(len(tr) / n * 100, 2),
        "samples": [route_str(r) for _, r in tr.head(50).iterrows()],
        "by_airline": {str(k): int(v) for k, v in
                       tr["航空公司列表"].fillna("").astype(str).str.strip().replace("", "未知").value_counts().head(10).items()},
    }

    # 5. 多人订单（按乘客数分桶）
    pax = df["乘客数量"].fillna(0).astype(int)
    pax_dist = pax.value_counts().sort_index()
    out["multi_pax"] = {
        "count": int((pax >= 2).sum()),
        "ratio": round((pax >= 2).sum() / n * 100, 2),
        "by_pax_count": {int(k): int(v) for k, v in pax_dist.items() if k >= 2},
    }

    return out


def atomic_write_json(path, data):
    """原子写入 JSON 文件（写 tmp + fsync + os.replace 原子重命名）。

    防止脚本中途挂掉（磁盘满 / 系统崩 / 断电）留半截 JSON：
      - 先写到 <path>.tmp
      - flush + os.fsync 强制刷盘（避免 OS 缓存层丢数据）
      - os.replace 原子重命名（POSIX rename + Windows MoveFileEx 等价语义）

    失败时清理 tmp 文件，避免下次再写到坏 tmp。

    v10.16.1（2026-09-01）：内容无实质变化（仅 generated_at 等时间戳字段不同）时
    跳过写入。否则每次 gen 都刷新 generated_at → git 永远有 diff → 30 分钟兜底
    任务每半小时产生一对无意义的 data+chore 空 commit（~1400 个/月）。
    跳过写入后 trigger.py 的 git_skip_no_changes 分支自然生效。
    """
    tmp_path = path + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            # 2026-07-28: 改 minified 写 (no indent + 紧凑分隔符) 防 jsDelivr 20MB 单文件限制
            # 之前 indent=2 pretty print, 20.22MB 超 20MB 触发 403
            # minified 后约 13-15MB, 留出 5-7MB 余量给后续加字段
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())  # 强制刷盘
        # v10.16.1: 与旧文件比较（mask 掉时间戳字段），无实质变化则不落盘
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as fo:
                    old = fo.read()
                with open(tmp_path, encoding="utf-8") as fn:
                    new = fn.read()
                mask = lambda s: re.sub(r'("generated_at":")[^"]*(")', r'\1\2', s)
                if mask(old) == mask(new):
                    os.remove(tmp_path)
                    print(f"[输出] {os.path.basename(path)} 无实质变化，跳过写入")
                    return
            except Exception:
                pass  # 比较失败 → 照常原子替换
        os.replace(tmp_path, path)  # 原子重命名
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


# ============================================================
# 流程归类规则（v4 定版）
# 5 阶段：预定/支付/取票/回填/验真 + 1 兜底（流程未走完）
# 关键原则：取票包含中间态（出票中/待出票）
# 失信人/证件问题归到预定
# 验真只留"真验真异常"
# ============================================================
STAGE_RULES = [
    # ============ 预定（包含失信/证件/实名） ============
    (lambda s: "预定环节" in s or "预订失败" in s
              or "限制高消费" in s or "失信" in s
              or "5020" in s or "证件类型" in s
              or "证件有效期" in s or "实名认证" in s
              or "联系法院" in s, "预定-预订失败"),
    (lambda s: "询价" in s or "反采" in s, "预定-询价失败"),
    (lambda s: "停留超过20分钟" in s or "ERR803" in s or "ERR_RISK" in s, "预定-航司官网异常"),
    (lambda s: "锁单" in s or "锁定失败" in s, "预定-锁单失败"),
    (lambda s: "重复的行程" in s or "占座" in s, "预定-重复占座"),

    # ============ 支付 ============
    (lambda s: "支付环节" in s or "支付超时" in s or "支付时超时" in s
              or "支付时" in s, "支付-支付环节"),
    (lambda s: "Read timed out" in s or "SocketTimeout" in s
              or "Timeout connecting" in s or "502 Bad Gateway" in s
              or "Unexpected end of file" in s, "支付-网络超时"),
    (lambda s: "获取支付结果失败" in s, "支付-结果获取失败"),
    (lambda s: "issue card" in s.lower() or "bal not enough" in s.lower(), "支付-余额不足"),
    (lambda s: "支付验证" in s, "支付-验证失败"),

    # ============ 取票（全量：含中间态） ============
    (lambda s: "已支付,出票中" in s or "订单状态异常:出票中" in s
              or "出票中" in s, "取票-出票中"),
    (lambda s: "待出票" in s or "VALIDATING" in s
              or "验证中" in s, "取票-待出票"),
    (lambda s: "取票环节" in s and "订单已支付" in s, "取票-状态异常"),
    (lambda s: "取票环节" in s and "订单关闭" in s, "取票-订单已关闭"),
    (lambda s: "取票环节" in s and "订单状态为空" in s, "取票-状态为空"),
    (lambda s: "取票环节" in s and "ip异常" in s, "取票-IP异常"),
    (lambda s: "取票环节" in s and ("令牌" in s or "登录已过期" in s), "取票-凭证异常"),
    (lambda s: "取票环节" in s and ("JsonParseException" in s or "Unexpected char" in s), "取票-请求异常"),
    (lambda s: "取票环节" in s and "取消订单失败" in s, "取票-取消失败"),
    (lambda s: "取票环节" in s and "退票中" in s, "取票-退票中"),
    (lambda s: "取票环节" in s and "未查询到订单信息" in s, "取票-未查到订单"),
    (lambda s: "取票环节" in s, "取票-其他环节"),  # 兜底
    (lambda s: "暂时没有票号" in s or "无合法票号" in s, "取票-无票号"),
    (lambda s: "出票失败已退款" in s, "取票-已退款"),

    # ============ 回填 ============
    (lambda s: "原平台状态" in s or ("原平台" in s and "状态" in s), "回填-状态检测失败"),
    (lambda s: "状态校验失败" in s, "回填-状态校验失败"),
    (lambda s: "回填" in s, "回填-回填环节"),
    (lambda s: "出票费审核" in s, "回填-审核失败"),

    # ============ 验真（只留真验真） ============
    (lambda s: "验真" in s, "验真-验真异常"),

    # ============ 流程未走完（兜底大筐） ============
    (lambda s: "订单取消" in s, "未走完-订单取消"),
    (lambda s: "处理超时" in s and "订单" in s, "未走完-订单超时"),
    (lambda s: "辅营" in s, "未走完-辅营订单"),
    (lambda s: "订单已完结" in s, "未走完-订单已完结"),
    (lambda s: "未找到" in s and "出票规则" in s, "未走完-无出票规则"),
    (lambda s: s.strip() == "" or s.strip().lower() == "nan", "未走完-无文本"),
]

STAGE_META = {
    "预定": ("#5b8def", "🟦"),
    "支付": ("#f5a623", "🟧"),
    "取票": ("#ff5e5e", "🟥"),
    "回填": ("#00b894", "🟩"),
    "验真": ("#a259ff", "🟪"),
    "未走完": ("#7a8ba0", "⬜"),
}


def classify_stage(s):
    """按 5 阶段 + 兜底 归类失败原因，返回 (阶段, 子类)"""
    s = str(s or "").strip()
    for fn, cat in STAGE_RULES:
        if fn(s):
            stage = cat.split("-")[0]
            return stage, cat
    return "未走完", "未走完-未归类"


def build_month_data(df, month_label, is_daily=False):
    """对单月数据跑所有聚合，返回该月的 dict。
    v10.15（2026-08-17）：is_daily=True 时不归并"其他"长尾桶（用户拍板：单日数据全展开）
    """
    out = {"month": month_label}

    # ========== 1. summary ==========
    # 2026-12-31 口径：订单总量（原单口径）与出票总量（取反口径）双口径并行
    if "_in_order" not in df.columns or "_in_ticket" not in df.columns:
        df = add_scope_flags(df)
    df_o = df[df["_in_order"]].copy()          # 订单总量：原单口径
    df_t = df[df["_in_ticket"]].copy()         # 出票总量：取反 + 剔失效（以下全部分析主口径）
    n_order = len(df_o)
    n_ticket = len(df_t)
    invalid_total = int(df["_invalid"].sum())

    A_o = int((df_o["path"] == "A").sum()); B_o = int((df_o["path"] == "B").sum())
    C_o = int((df_o["path"] == "C").sum()); D_o = int((df_o["path"] == "D").sum())
    A = int((df_t["path"] == "A").sum())
    B = int((df_t["path"] == "B").sum())
    C = int((df_t["path"] == "C").sum())
    D = int((df_t["path"] == "D").sum())
    actual_total = n_ticket - C

    profit_all = safe_num(df_t["利润"])
    profit_pos = (profit_all > 0).sum()
    # 2026-07-20 新增：航段总数（订单总量口径：和订单总数同一主单集合）
    # 业务定义：航段数 = 段数 × 乘客数
    #   段数 = 航段序列列表 逗号分隔数（如 "去程"=1，"去程, 返程"=2）
    #   乘客数 = 乘客数量 字段
    #   1 单 1 人 1 段 = 1 航段；1 单 2 人 1 段 = 2 航段；
    #   1 单 1 人往返 = 2 航段；1 单 2 人往返 = 4 航段
    if "航段序列列表" in df_o.columns:
        legs_per_order = df_o["航段序列列表"].fillna("").astype(str).apply(
            lambda x: len([s for s in x.split(",") if s.strip()])
        )
    else:
        legs_per_order = pd.Series(1, index=df_o.index)  # fallback: 1 段
    if "乘客数量" in df_o.columns:
        pax_per_order = pd.to_numeric(df_o["乘客数量"], errors="coerce").fillna(1).astype(int)
    else:
        pax_per_order = pd.Series(1, index=df_o.index)  # fallback: 1 人
    n_segments = int((legs_per_order * pax_per_order).sum())

    # 规则配置失败总量（出票总量内，第一次失败原因含关键词）
    if "第一次失败原因" in df_t.columns:
        _fr = df_t["第一次失败原因"].fillna("").astype(str)
        _rf_mask = pd.Series(False, index=df_t.index)
        for kw in RULE_FAIL_REASON_KEYWORDS:
            _rf_mask |= _fr.str.contains(kw, regex=False)
        rule_fail_total = int(_rf_mask.sum())
    else:
        rule_fail_total = 0

    out["summary"] = {
        "month": month_label,
        "total_days": int(df["_file_date"].nunique()),
        "total_orders": int(n_order),             # 订单总量（原单口径）
        "total_segments": n_segments,             # 航段总数（订单总量口径）
        "ticket_total": int(n_ticket),            # 出票总量（取反 + 剔失效）
        "invalid_total": invalid_total,           # 失效总量（拒绝出票+取消类原单）
        "actual_total": int(actual_total),        # 实际总量 = 出票总量 - 订单转人工
        "rule_fail_total": int(rule_fail_total),  # 规则配置失败总量（出票总量内）
        "full_rule_coverage_rate": round((1 - rule_fail_total / actual_total) * 100, 2) if actual_total else 0,  # 全规则覆盖率 = 1 - 规则配置失败总量/实际总量
        "A": A, "B": B, "C": C, "D": D,          # 4 路径：出票总量口径
        "A_ratio": round(A/n_ticket*100, 2) if n_ticket else 0,
        "B_ratio": round(B/n_ticket*100, 2) if n_ticket else 0,
        "C_ratio": round(C/n_ticket*100, 2) if n_ticket else 0,
        "D_ratio": round(D/n_ticket*100, 2) if n_ticket else 0,
        # 全自动覆盖率不调整：仍为订单总量口径 (A+B)/订单总数
        "auto_coverage_rate": round((A_o + B_o)/n_order*100, 2) if n_order else 0,
        "auto_succ_rate": round(A/n_ticket*100, 2) if n_ticket else 0,                     # 成功率① = A/出票总量
        "auto_succ_rate_2": round(A/actual_total*100, 2) if actual_total else 0,           # 成功率② = A/实际总量
        "auto_fail_rate": round(B/n_ticket*100, 2) if n_ticket else 0,                     # 失败率① = B/出票总量
        "auto_fail_rate_2": round(B/actual_total*100, 2) if actual_total else 0,           # 失败率② = B/实际总量
        "c_rate": round(C/n_ticket*100, 2) if n_ticket else 0,                             # 订单转人工率
        "B_to_manual_rate": round(B/n_ticket*100, 2) if n_ticket else 0,
        "order_scope": {  # 订单总量口径备份（覆盖率的分子/对照/回滚用）
            "total_orders": int(n_order),
            "A": A_o, "B": B_o, "C": C_o, "D": D_o,
            "auto_coverage_rate": round((A_o + B_o)/n_order*100, 2) if n_order else 0,
            "auto_succ_rate": round(A_o/n_order*100, 2) if n_order else 0,
        },
        "total_profit": round(float(profit_all.sum()), 2),
        "avg_profit": round(float(profit_all.mean()), 2) if len(profit_all) else 0,
        "profit_pos": int(profit_pos),
        "profit_pos_rate": round(profit_pos/len(profit_all)*100, 2) if len(profit_all) else 0,
    }

    # 2026-07-22 新增: 订单分析（拆分/重复/往返/中转/多人）— 订单结构特征，走订单总量口径
    out["summary"]["order_analysis"] = compute_order_analysis(df_o)
    # 2026-07-29 新增: 辅营行李订单明细（path=C 子分类, 平台×航司热力图）— 走出票总量口径
    out["summary"]["fuying_luggage"] = compute_fuying_luggage(df_t)
    # 2026-07-30 新增: 产品时限分析（最新截止日期 - 平台时间, 平台×航司矩阵）— 订单结构特征，走订单总量口径
    out["summary"]["deadline"] = compute_deadline(df_o)
    # 后续所有 A/B/C/D 派生分析（daily/weekly/airline/platform/channel/staff/失败分析/环节/利润…）
    # 统一使用出票总量明细 df_t
    df_full = df
    df = df_t

    # 2026-07-18 新增：今日各小时分桶（取该月最后一天，dashboard 折线图用）
    if "_file_date" in df.columns and not df.empty:
        last_date = df["_file_date"].max()
        last_day_df = df[df["_file_date"] == last_date].copy()
        last_day_df["hour"] = pd.to_datetime(last_day_df["创建时间"], errors="coerce").dt.hour
        hourly_rows = []
        for h in range(24):
            g = last_day_df[last_day_df["hour"] == h]
            nh = len(g)
            Ah = int((g["path"] == "A").sum())
            Bh = int((g["path"] == "B").sum())
            Ch = int((g["path"] == "C").sum())
            Dh = int((g["path"] == "D").sum())
            auto_h = Ah + Bh
            hourly_rows.append({
                "hour": h,
                "total": nh,
                "A": Ah, "B": Bh, "C": Ch, "D": Dh,
                "auto_coverage_rate": round(auto_h / nh * 100, 2) if nh > 0 else 0,
                "auto_succ_rate": round(Ah / nh * 100, 2) if nh > 0 else 0,
            })
        out["summary"]["hourly_today"] = {
            "date": str(last_date),
            "data": hourly_rows,
        }

    print(f"  [{month_label} summary] {out['summary']}")

    # ========== 2. daily ==========
    daily = []
    for date in sorted(df_o["_file_date"].dropna().unique()):
        g = df[df["_file_date"] == date]          # 出票总量明细
        go = df_o[df_o["_file_date"] == date]     # 订单总量明细（原单）
        n = len(g)
        n_ord = len(go)
        a = int((g["path"] == "A").sum())
        b = int((g["path"] == "B").sum())
        c = int((g["path"] == "C").sum())
        d = int((g["path"] == "D").sum())
        oa = int((go["path"] == "A").sum())
        ob = int((go["path"] == "B").sum())
        inv_day = int((df_full["_invalid"] & (df_full["_file_date"] == date)).sum())
        if "第一次失败原因" in g.columns:
            _frg = g["第一次失败原因"].fillna("").astype(str)
            _rfm = pd.Series(False, index=g.index)
            for kw in RULE_FAIL_REASON_KEYWORDS:
                _rfm |= _frg.str.contains(kw, regex=False)
            rf_day = int(_rfm.sum())
        else:
            rf_day = 0
        actual_day = n - c
        p = safe_num(g["利润"])
        psum = float(p.sum()) if len(p) else 0
        pavg = float(p.mean()) if len(p) else 0
        ppos = int((p > 0).sum()) if len(p) else 0
        # 2026-07-20 新增：单日航段数（航段 = 段数 × 乘客数，订单总量口径）
        if "航段序列列表" in go.columns:
            legs = go["航段序列列表"].fillna("").astype(str).apply(
                lambda x: len([s for s in x.split(",") if s.strip()])
            )
        else:
            legs = pd.Series(1, index=go.index)
        if "乘客数量" in go.columns:
            pax = pd.to_numeric(go["乘客数量"], errors="coerce").fillna(1).astype(int)
        else:
            pax = pd.Series(1, index=go.index)
        seg_sum = int((legs * pax).sum())
        daily.append({
            "date": date,
            "total": int(n), "order_total": int(n_ord),
            "invalid_total": inv_day, "actual_total": int(actual_day),
            "rule_fail_total": int(rf_day),
            "A": a, "B": b, "C": c, "D": d,
            "order_A": oa, "order_B": ob,
            "total_segments": seg_sum,  # 2026-07-20 新增：单日航段总数（订单总量口径）
            "auto_coverage_rate": round((oa + ob) / n_ord * 100, 2) if n_ord else 0,
            "auto_succ_rate": round(a / n * 100, 2) if n else 0,
            "auto_succ_rate_2": round(a / actual_day * 100, 2) if actual_day else 0,
            "auto_fail_rate": round(b / n * 100, 2) if n else 0,
            "auto_fail_rate_2": round(b / actual_day * 100, 2) if actual_day else 0,
            "c_rate": round(c / n * 100, 2) if n else 0,
            "full_rule_coverage_rate": round((1 - rf_day / actual_day) * 100, 2) if actual_day else 0,
            "B_ratio": round(b / n * 100, 2) if n else 0,
            "C_ratio": round(c / n * 100, 2) if n else 0,
            "D_ratio": round(d / n * 100, 2) if n else 0,
            "profit_sum": round(psum, 2),
            "avg_profit": round(pavg, 2),
            "profit_pos": ppos,
            "profit_pos_rate": round(ppos/len(p)*100, 2) if len(p) else 0,
        })
    daily.sort(key=lambda x: x["date"])
    out["daily"] = daily

    # 2026-07-20 修复：自然周聚合（移到 out["daily"] = daily 之后，之前位置 out["daily"] 还没赋值，整段被跳过）
    # 每月 1-7 号=W1，8-14=W2，15-21=W3，22-28=W4，29+=W5
    if daily:
        natural_weekly_def = {}
        for r in daily:
            dt = datetime.strptime(r["date"], "%Y-%m-%d")
            day = dt.day
            wn = (day - 1) // 7 + 1
            wk = f"W{wn}"
            if wk not in natural_weekly_def:
                natural_weekly_def[wk] = {
                    "week": wk, "days": [],
                    "A": 0, "B": 0, "C": 0, "D": 0, "total": 0,
                    "order_A": 0, "order_B": 0, "order_total": 0,
                    "profit_sum": 0.0,
                }
            w = natural_weekly_def[wk]
            w["A"] += r["A"]; w["B"] += r["B"]; w["C"] += r["C"]; w["D"] += r["D"]
            w["order_A"] += r.get("order_A", 0); w["order_B"] += r.get("order_B", 0)
            w["order_total"] += r.get("order_total", r["total"])
            w["total"] += r["total"]; w["profit_sum"] += r["profit_sum"]
            w["days"].append(r["date"])

        natural_weekly = []
        for wk in sorted(natural_weekly_def.keys()):
            w = natural_weekly_def[wk]
            ord_tot = w["order_total"] or w["total"]
            natural_weekly.append({
                "week": wk,
                "date_range": f"{min(w['days'])}~{max(w['days'])}",
                "days": w["days"],
                "total": w["total"], "A": w["A"], "B": w["B"], "C": w["C"], "D": w["D"],
                "order_total": w["order_total"],
                "auto_coverage_rate": round((w["order_A"] + w["order_B"]) / ord_tot * 100, 2) if ord_tot else 0,
                "auto_succ_rate": round(w["A"] / w["total"] * 100, 2) if w["total"] else 0,
                "A_ratio": round(w["A"] / w["total"] * 100, 2) if w["total"] else 0,
                "B_ratio": round(w["B"] / w["total"] * 100, 2) if w["total"] else 0,
                "profit_sum": round(w["profit_sum"], 2),
                "avg_profit": round(w["profit_sum"] / w["total"], 2) if w["total"] else 0,
            })
        out["summary"]["natural_weekly"] = natural_weekly

    # ========== 3. weekly ==========
    weekly_def = defaultdict(lambda: {"A": 0, "B": 0, "C": 0, "D": 0, "total": 0,
                                      "order_A": 0, "order_B": 0, "order_total": 0,
                                      "profit_sum": 0.0, "profit_cnt": 0, "days": []})
    for r in daily:
        dt = datetime.strptime(r["date"], "%Y-%m-%d")
        monday = dt - __import__("datetime").timedelta(days=dt.weekday())
        wk = monday.strftime("%Y-W%W")
        w = weekly_def[wk]
        w["A"] += r["A"]; w["B"] += r["B"]; w["C"] += r["C"]; w["D"] += r["D"]
        w["order_A"] += r.get("order_A", 0); w["order_B"] += r.get("order_B", 0)
        w["order_total"] += r.get("order_total", r["total"])
        w["total"] += r["total"]; w["profit_sum"] += r["profit_sum"]
        w["days"].append(r["date"])
    weekly = []
    for wk in sorted(weekly_def.keys()):
        w = weekly_def[wk]
        ord_tot = w["order_total"] or w["total"]
        weekly.append({
            "week": wk,
            "date_range": f"{min(w['days'])}~{max(w['days'])}",
            "total": w["total"], "A": w["A"], "B": w["B"], "C": w["C"], "D": w["D"],
            "order_total": w["order_total"],
            "auto_coverage_rate": round((w["order_A"] + w["order_B"]) / ord_tot * 100, 2) if ord_tot else 0,
            "auto_succ_rate": round(w["A"]/w["total"]*100, 2) if w["total"] else 0,
            "A_ratio": round(w["A"]/w["total"]*100, 2) if w["total"] else 0,
            "B_ratio": round(w["B"]/w["total"]*100, 2) if w["total"] else 0,
            "profit_sum": round(w["profit_sum"], 2),
            "avg_profit": round(w["profit_sum"]/w["total"], 2) if w["total"] else 0,
        })
    out["weekly"] = weekly

    # ========== 4. 航司 维度 ==========
    airline = []
    if "航空公司列表" in df.columns:
        # 2026-07-21 修复: 拆分多航司合并订单 (如 "AQ, 9C" → 拆成 2 行)
        # 之前没 explode 导致 1 单被算成独立"航司"，X 轴出现 9C 第二次
        air_raw = df["航空公司列表"].fillna("").astype(str).str.strip()
        valid_mask = air_raw != ""
        air_split = air_raw[valid_mask].str.split(r"[,,;；\s]+", regex=True)
        air_exploded = air_split.explode()
        air_exploded = air_exploded[air_exploded.str.strip() != ""]
        # 用 air_exploded 的 index 去 df 拿对应行（保持对齐）
        df_air = df.loc[air_exploded.index].copy()
        df_air["_airline"] = air_exploded.values
        for air, g in df_air.groupby("_airline"):
            if not air:
                continue
            n = len(g)
            a = int((g["path"] == "A").sum())
            b = int((g["path"] == "B").sum())
            c = int((g["path"] == "C").sum())
            d = int((g["path"] == "D").sum())
            p = safe_num(g["利润"])
            psum = float(p.sum()) if len(p) else 0
            pavg = float(p.mean()) if len(p) else 0
            # 2026-07-21: 加 tier 分层（用于前端按段着色）
            # core: ≥1000 单（主力）, mid: 100-999（中等）, tail: 1-99（长尾）
            tier = "core" if n >= 1000 else ("mid" if n >= 100 else "tail")
            airline.append({
                "airline": air,
                "name": AIRLINE_NAME.get(air, air),
                "total": n, "A": a, "B": b, "C": c, "D": d,
                "auto_coverage_rate": round((a+b)/n*100, 2) if n else 0,
                "auto_succ_rate": round(a/n*100, 2) if n else 0,
                "B_ratio": round(b/n*100, 2) if n else 0,
                "D_ratio": round(d/n*100, 2) if n else 0,
                "profit_sum": round(psum, 2),
                "avg_profit": round(pavg, 2),
                "tier": tier,
            })
        airline.sort(key=lambda x: -x["total"])
        # 2026-07-21: 长尾过滤（total < 5 归"其他"），避免 1 单 2 单的航司占位
        # v10.15（2026-08-17）：用户拍板"月顶层也全展开"——所有模式都不再归并"其他"桶
        # 原因：归并会让"dashboard 数字 vs Excel 数字"对不上，月度也避免同样问题
        # 单日 20-30 / 月度 35-40 都不多，全展示视觉密度可控
        main_airlines = airline
        main_airlines.sort(key=lambda x: (-x["total"], x["airline"]))
        airline = main_airlines
    out["airline"] = airline

    # ========== 5. 平台 维度 ==========
    platform = []
    if "平台" in df.columns:
        df["_platform"] = df["平台"].fillna("").astype(str).str.strip()
        for pf, g in df.groupby("_platform"):
            if not pf:
                continue
            n = len(g)
            a = int((g["path"] == "A").sum())
            b = int((g["path"] == "B").sum())
            c = int((g["path"] == "C").sum())
            d = int((g["path"] == "D").sum())
            p = safe_num(g["利润"])
            psum = float(p.sum()) if len(p) else 0
            pavg = float(p.mean()) if len(p) else 0
            platform.append({
                "platform": pf, "total": n,
                "A": a, "B": b, "C": c, "D": d,
                "auto_coverage_rate": round((a+b)/n*100, 2) if n else 0,
                "auto_succ_rate": round(a/n*100, 2) if n else 0,
                "profit_sum": round(psum, 2),
                "avg_profit": round(pavg, 2),
            })
        platform.sort(key=lambda x: -x["total"])
    out["platform"] = platform

    # ========== 6. 采购渠道 维度 ==========
    channel = []
    if "采购渠道" in df.columns:
        df["_channel"] = df["采购渠道"].fillna("").astype(str).str.strip()
        # 2026-07-26: 出票时长预计算 (A 路径 + 同时有支付时间/票号时间 + diff > 0)
        # 口径: 上一次获取票号时间 - 支付时间 (分钟)
        if "支付时间" in df.columns and "上一次获取票号时间" in df.columns:
            _pay = pd.to_datetime(df["支付时间"], errors="coerce")
            _ticket = pd.to_datetime(df["上一次获取票号时间"], errors="coerce")
            df["_ticket_min"] = (_ticket - _pay).dt.total_seconds() / 60
        else:
            df["_ticket_min"] = float("nan")
        for ch, g in df.groupby("_channel"):
            if not ch:
                continue
            n = len(g)
            a = int((g["path"] == "A").sum())
            b = int((g["path"] == "B").sum())
            c = int((g["path"] == "C").sum())
            d = int((g["path"] == "D").sum())
            p = safe_num(g["利润"])
            psum = float(p.sum()) if len(p) else 0
            pavg = float(p.mean()) if len(p) else 0
            # 出票时长 (A 路径 only, 排除负值/缺失)
            gA = g[g["path"] == "A"]
            t = gA["_ticket_min"].dropna()
            t = t[(t >= 0) & (t < 10000)]  # 排除负值/超大异常 (>7天算数据错误)
            tt = {}
            if len(t) >= 5:  # 样本太少不展示
                tt = {
                    "n": int(len(t)),
                    "p50": round(float(t.quantile(0.5)), 2),
                    "p90": round(float(t.quantile(0.9)), 2),
                    "p99": round(float(t.quantile(0.99)), 2),
                    "avg": round(float(t.mean()), 2),
                    "abnormal_rate": round(float((t > 30).sum()) / len(t) * 100, 2),
                }
            channel.append({
                "channel": ch, "total": n,
                "A": a, "B": b, "C": c, "D": d,
                "auto_coverage_rate": round((a+b)/n*100, 2) if n else 0,
                "auto_succ_rate": round(a/n*100, 2) if n else 0,
                "profit_sum": round(psum, 2),
                "avg_profit": round(pavg, 2),
                "ticket_time": tt,
            })
        channel.sort(key=lambda x: -x["total"])
    out["channel"] = channel

    # ========== 7. 锁定人（员工）绩效 ==========
    staff = []
    lock_col = df["最后锁定人"].fillna("").astype(str).str.strip()
    locked_df = df[lock_col != ""].copy()
    locked_df["_staff"] = lock_col[lock_col != ""]
    for staff_name, g in locked_df.groupby("_staff"):
        n = len(g)
        b = int((g["path"] == "B").sum())
        c = int((g["path"] == "C").sum())
        d = int((g["path"] == "D").sum())
        # v11.7（2026-09-07，绩效口径，用户拍板）：
        #   救回成功 = B 单中"最终状态=已出票"的量（旧 succ_rate=B/total 把 C 政策转人工
        #   混进分母，接 C 单多的员工被系统性低估——考核场景误导，废弃）
        gB = g[g["path"] == "B"]
        rescued = int(gB["平台状态"].isin(SUCCESS_STATUSES).sum()) if len(gB) else 0
        days = int(g["_file_date"].nunique()) if "_file_date" in g.columns else 1
        p = safe_num(g["利润"])
        psum = float(p.sum()) if len(p) else 0
        pavg = float(p.mean()) if len(p) else 0
        ppos = int((p > 0).sum()) if len(p) else 0
        staff.append({
            "name": staff_name, "total": n, "days": days,
            "B": b, "C": c, "D": d,
            "rescued": rescued,
            "rescue_ok_rate": round(rescued / b * 100, 2) if b else None,
            "profit_sum": round(psum, 2),
            "avg_profit": round(pavg, 2),
            "profit_pos_rate": round(ppos / len(p) * 100, 2) if len(p) else 0,
            # 旧字段保留（兼容已有消费方；succ_rate 语义已废弃勿再用于考核）
            "succ": b, "succ_rate": round(b / n * 100, 2) if n else 0,
        })
    staff.sort(key=lambda x: -x["total"])
    out["staff"] = staff

    # ========== 8. 失败原因（路径B + 路径D 合并） ==========
    # v6 更新（2026-06-17）：
    #   1) A 全自动成功订单不参与失败根因分析（它们没失败）
    #   2) B/D 订单处理中：先 第一次失败原因，fallback 到 失败原因
    #   3) 应用文本清洗规则（去邮箱/时间戳/订单号/null/技术字段）
    #   4) 族聚合：把相似根因归到业务族（"取票环节"/"询价失败"/"亏损"等）
    # v10.4 修复（2026-06-22）：用 (cleaned_after, fam) 复合 key 累加，
    #   避免 `(无)` / `Java 数组越界` 这类 cleaned_after 在多个族都出现时
    #   pre_fam 字典被覆盖导致 reason family 字段错算（族级 vs reason 累加不一致）
    # 2026-07-27: 加 sample_orders (前 3 个订单号) 让前端展示案例
    reason_counter_b = {}  # (cleaned_after, fam) -> {"count": N, "orders": [...]}
    reason_counter_d = {}
    fail_families_b = Counter()
    fail_families_d = Counter()
    for _, r in df.iterrows():
        p = r["path"]
        if p == "A":
            continue
        cleaned = get_root_reason(r)
        if not cleaned:
            cleaned = "(无)"
        # fam 用族内归一前的 cleaned 算（族内归一改后可能不再匹配关键字）
        fam = family_reason(cleaned) or "(无)"
        cleaned_after = family_sub_normalize(cleaned, fam)
        if not cleaned_after or not cleaned_after.strip():
            cleaned_after = "(无)"
        # 收集订单号样本 (前 3 个；v11.2 起带最终状态 dict)
        oid_raw = r.get("订单号", None)
        oid_str = ""
        if oid_raw is not None and pd.notna(oid_raw):
            oid_str = str(int(oid_raw)) if isinstance(oid_raw, (int, float)) else str(oid_raw)
        oid_obj = {"o": oid_str, "s": final_status_label(r)} if oid_str else None
        if p == "B":
            key = (cleaned_after, fam)
            if key not in reason_counter_b:
                reason_counter_b[key] = {"count": 0, "orders": []}
            reason_counter_b[key]["count"] += 1
            if oid_obj and len(reason_counter_b[key]["orders"]) < 3:
                reason_counter_b[key]["orders"].append(oid_obj)
            fail_families_b[get_stage_only(fam)] += 1
        elif p == "D":
            key = (cleaned_after, fam)
            if key not in reason_counter_d:
                reason_counter_d[key] = {"count": 0, "orders": []}
            reason_counter_d[key]["count"] += 1
            if oid_obj and len(reason_counter_d[key]["orders"]) < 3:
                reason_counter_d[key]["orders"].append(oid_obj)
            fail_families_d[get_stage_only(fam)] += 1

    # 简化：取前 60 字
    def short(s, n=60):
        s = s.replace("\n", " ").replace("\r", " ")
        return s[:n] + ("..." if len(s) > n else "")

    # 输出：family 字段直接来自复合 key 的 fam，不再查 pre_fam 字典
    out["fail_reasons_B"] = [
        {"reason": short(k[0], 80), "full": k[0], "count": v["count"], "family": k[1], "orders": v["orders"]}
        for k, v in sorted(reason_counter_b.items(), key=lambda kv: -kv[1]["count"])
    ]
    out["fail_reasons_D"] = [
        {"reason": short(k[0], 80), "full": k[0], "count": v["count"], "family": k[1], "orders": v["orders"]}
        for k, v in sorted(reason_counter_d.items(), key=lambda kv: -kv[1]["count"])
    ]

    # 2026-08-11 v8.x: 给每个 reason 附加全量 platform/airline/channel 下钻
    # 复用 build_drilldown 内部逻辑，但不限 top_n=10
    # 在 build_month_data 内部调用：月调用和日调用都会自动加，daily_detail 也覆盖
    # 关键：必须用跟 fail_reasons_B 构造**完全一致**的 pipeline：
    #   cleaned = get_root_reason(r)
    #   fam = family_reason(cleaned)
    #   cleaned_after = family_sub_normalize(cleaned, fam)  ← 这一步把"验真异常 报错:xxx"归一到"验真异常"
    # 否则 daily_detail 的 fail_reasons_B 的 full 字段（=cleaned_after）匹配不上
    def _compute_extras_for_reasons(reason_list, path_df):
        extras = {}
        if path_df.empty or not reason_list:
            return extras
        # 完全对齐 fail_reasons_B 构造的 pipeline
        cleaned = path_df.apply(lambda r: get_root_reason(r), axis=1)
        cleaned = cleaned.fillna("").astype(str).str.strip()
        # 算 cleaned_after（族内归一）
        cleaned_after_list = []
        for c in cleaned:
            c2 = c if c else "(无)"
            fam = family_reason(c2) or "(无)"
            after = family_sub_normalize(c2, fam)
            if not after or not after.strip():
                after = "(无)"
            cleaned_after_list.append(after)
        cleaned_after_series = pd.Series(cleaned_after_list, index=path_df.index)

        for r in reason_list:
            full = r.get("full", "")
            if not full:
                continue
            sub_mask = cleaned_after_series == full
            if not sub_mask.any():
                sub_mask = cleaned_after_series.str.contains(full, regex=False, na=False)
            if not sub_mask.any():
                continue
            sub = path_df[sub_mask]
            # 平台
            plat_dist = sub["平台"].value_counts().head(10)
            platform_dist = [{"name": k, "count": int(v)} for k, v in plat_dist.items()]
            # 航司（explode 多航司）
            air_col = "航空公司列表" if "航空公司列表" in sub.columns else ("航司编码信息" if "航司编码信息" in sub.columns else "航司")
            air_exploded = sub[air_col].fillna("").astype(str).str.strip()
            air_exploded = air_exploded[air_exploded != ""].str.split(r"[,,;；\s]+", regex=True).explode()
            air_exploded = air_exploded[air_exploded.str.strip() != ""]
            air_dist = air_exploded.value_counts().head(10)
            airline_dist = []
            for k, v in air_dist.items():
                k_str = str(k).strip()
                cn = AIRLINE_NAME.get(k_str, k_str)
                airline_dist.append({"code": k_str, "name": cn, "count": int(v)})
            # 渠道
            chan_series = sub["_channel"].fillna("").astype(str).str.strip()
            chan_series = chan_series[chan_series != ""]
            chan_counts = chan_series.value_counts().head(10)
            channel_dist = [{"name": k, "count": int(v)} for k, v in chan_counts.items()]
            extras[full] = {
                "platform_dist": platform_dist,
                "airline_dist": airline_dist,
                "channel_dist": channel_dist,
            }
        return extras

    path_df_b = df[df["path"] == "B"]
    path_df_d = df[df["path"] == "D"]
    extras_b = _compute_extras_for_reasons(out["fail_reasons_B"], path_df_b)
    extras_d = _compute_extras_for_reasons(out["fail_reasons_D"], path_df_d)
    for r in out["fail_reasons_B"]:
        full_key = r.get("full", "")
        extra = extras_b.get(full_key, {})
        r["platform_dist"] = extra.get("platform_dist", [])
        r["airline_dist"] = extra.get("airline_dist", [])
        r["channel_dist"] = extra.get("channel_dist", [])
    for r in out["fail_reasons_D"]:
        full_key = r.get("full", "")
        extra = extras_d.get(full_key, {})
        r["platform_dist"] = extra.get("platform_dist", [])
        r["airline_dist"] = extra.get("airline_dist", [])
        r["channel_dist"] = extra.get("channel_dist", [])
    # 族级 Top（看板默认展示，Top 15 足够，前端限制显示 Top 10）
    out["fail_families_B"] = [
        {"family": k, "count": v}
        for k, v in fail_families_b.most_common()
    ]
    out["fail_families_D"] = [
        {"family": k, "count": v}
        for k, v in fail_families_d.most_common()
    ]
    # 简化：取前 60 字
    def short(s, n=60):
        s = s.replace("\n", " ").replace("\r", " ")
        return s[:n] + ("..." if len(s) > n else "")




    # ========== Top 10 失败根因下钻数据（5 维度）==========
    # 为 Top 10 根因预计算：平台分布 / 航司分布 / 航司×平台交叉 / 日期趋势 / 员工救场
    # 用 groupby 按 reason 一次性 group 出所有数据，避免再二次匹配
    def build_drilldown(target_path, top_n=10):
        """为 Top N 失败根因生成 5 维度下钻数据。

        v10.7 修复（2026-06-23）：改用 cleaned reason（经过骨架归一 + 清洗），
        跟 fail_reasons_B 索引对齐。之前用 raw `第一次失败原因` 字段，
        导致 cleaned idx=N 对应的 drilldown 数据是 raw reason idx=N 的（错位）。

        不用 reason_counter 二次匹配（可能因 strip/类型问题导致 0 匹配），
        直接从 df 拿该 path 的所有订单，按 cleaned reason groupby 后
        按 counter 排序取 Top N。
        """
        # 该路径的所有订单
        path_df = df[df["path"] == target_path].copy()
        if path_df.empty:
            return []
        # v10.15.1（2026-10-02）修复下钻错位：改用与 fail_reasons **完全一致**的
        # (cleaned_after, fam) 复合 key 分组（cleaned → "(无)" → fam → family_sub_normalize），
        # 并直接取 out["fail_reasons_X"] 排序后的前 top_n 条作为钻取对象。
        # 旧实现用未归一的 cleaned reason 且剔除空值后统计 Top 10，
        # 与 fail_reasons（含"(无)"、经 family_sub_normalize 归一）的序列不一致，
        # 前端按 fail_drill 数组索引取数 → B 路径错 3 位 / D 路径错 8 位
        # （症状：点"内部程序异常"显示"反采同程"的数据；点验真显示取票的数据）。
        def _row_key(r):
            c = get_root_reason(r)
            if not c:
                c = "(无)"
            f_ = family_reason(c) or "(无)"
            ca = family_sub_normalize(c, f_)
            if not ca or not ca.strip():
                ca = "(无)"
            return (ca, f_)

        keys = path_df.apply(lambda r: _row_key(r), axis=1)
        # v11.9.13（2026-10-17）：top_n=None → 全量根因都生成下钻（用户要求每个环节
        # 所有异常都能五维度下钻，不再限 Top 10）。体积控制：orders 明细 20→3 条。
        target_list = (out[f"fail_reasons_{target_path}"] if top_n is None
                       else out[f"fail_reasons_{target_path}"][:top_n])
        drills = []
        for entry in target_list:
            want = (entry["full"], entry["family"])
            sub = path_df[keys == want]
            n_sub = len(sub)
            if n_sub == 0:
                continue
            reason_text = entry["full"]
            top_count = entry["count"]

            # 1. 平台分布
            plat_dist = sub["平台"].value_counts().head(10)
            platform_dist = [{"name": k, "count": int(v)} for k, v in plat_dist.items()]

            # 2. 航司分布（注意：真正的航司代码在"航空公司列表"列，"航司编码信息"是乘客名）
            # "航空公司列表"是逗号分隔的字符串（如 "9C, HO"），需要 explode 拆分
            air_col = "航空公司列表" if "航空公司列表" in sub.columns else ("航司编码信息" if "航司编码信息" in sub.columns else "航司")
            # 拆分多航司 + 统计
            air_exploded = sub[air_col].fillna("").astype(str).str.strip()
            air_exploded = air_exploded[air_exploded != ""].str.split(r"[,,;；\s]+", regex=True).explode()
            air_exploded = air_exploded[air_exploded.str.strip() != ""]
            air_dist = air_exploded.value_counts().head(10)
            airline_dist = []
            for k, v in air_dist.items():
                k_str = str(k).strip()
                cn = AIRLINE_NAME.get(k_str, k_str)
                airline_dist.append({"code": k_str, "name": cn, "count": int(v)})

            # 3. 航司 × 平台 交叉（同样需要拆分多航司）
            # v11.9.13：改 explode+groupby 向量化——全量下钻后 iterrows 逐行构造
            # 会让 gen 多花 1-2 分钟；语义与旧 iterrows 完全一致
            # （空航司/空 split → "未识别"，空平台 → "未识别"，航司过 AIRLINE_NAME 映射）
            air_raw_s = sub[air_col].fillna("").astype(str).str.strip()
            plat_s = sub["平台"].fillna("").astype(str).str.strip()
            air_split = air_raw_s.str.split(r"[,,;；\s]+", regex=True)
            has_air = air_raw_s != ""
            has_valid = has_air & air_split.apply(
                lambda lst: any(s.strip() for s in lst if s), )
            # 有航司的行：explode 拆多航司
            dfx = pd.DataFrame({"air": air_split[has_valid], "plat": plat_s[has_valid]})
            dfx = dfx.explode("air")
            dfx["air"] = dfx["air"].fillna("").astype(str).str.strip()
            dfx = dfx[dfx["air"] != ""]
            # 无航司（或 split 后全空）的行：计一笔"未识别"
            no_air = pd.DataFrame({
                "air": "未识别",
                "plat": plat_s[~has_valid].where(plat_s[~has_valid] != "", "未识别"),
            })
            dfx = pd.concat([dfx, no_air], ignore_index=True)
            dfx["air"] = dfx["air"].map(lambda a: AIRLINE_NAME.get(a, a))
            dfx["plat"] = dfx["plat"].where(dfx["plat"] != "", "未识别")
            cross_counts = dfx.groupby(["air", "plat"]).size()
            cross_dict = {k: int(v) for k, v in cross_counts.items()}
            airlines_set = sorted({k[0] for k in cross_dict.keys()})
            platforms_set = sorted({k[1] for k in cross_dict.keys()})
            cross = {
                "airlines": airlines_set,
                "platforms": platforms_set,
                "data": [[cross_dict.get((a, p), 0) for p in platforms_set] for a in airlines_set],
            }

            # 4. 日期趋势
            daily_count = sub["_file_date"].value_counts().sort_index()
            date_trend = [{"date": str(d), "count": int(c)} for d, c in daily_count.items()]

            # 5. 员工救场
            staff_series = sub["最后锁定人"].fillna("").astype(str).str.strip()
            staff_series = staff_series[staff_series != ""]
            staff_counts = staff_series.value_counts().head(10)
            staff_dist = [{"name": k, "count": int(v)} for k, v in staff_counts.items()]
            # v11.2：rescued 改"最终状态=已出票"口径（旧口径=有人锁定≈恒100%，无区分度）
            status_series = sub.apply(final_status_label, axis=1)
            rescued_count = int((status_series == "已出票").sum())
            rescue_rate = round(rescued_count / n_sub * 100, 2) if n_sub else 0

            # 5.5 订单明细（案例订单号：业务员行动清单）
            # v11.9.13：20→3 条——全量根因都有下钻后每条都要带明细，
            # 20 条会把 dashboard_data.json 撑爆（详见 build_drilldown 头部注释）
            orders_detail = []
            for _, rr in sub.head(3).iterrows():
                o_raw = rr.get("订单号", None)
                if o_raw is None or pd.isna(o_raw):
                    continue
                o_str = str(int(o_raw)) if isinstance(o_raw, (int, float)) else str(o_raw)
                orders_detail.append({
                    "o": o_str,
                    "p": str(rr.get("平台", "") or "")[:10],
                    "a": str(rr.get(air_col, "") or "")[:14],
                    "s": final_status_label(rr),
                    "l": str(rr.get("最后锁定人", "") or "").strip()[:12],
                })

            # 6. 采购渠道分布（2026-08-11 新增，日报需要）
            chan_series = sub["_channel"].fillna("").astype(str).str.strip()
            chan_series = chan_series[chan_series != ""]
            chan_counts = chan_series.value_counts().head(10)
            channel_dist = [{"name": k, "count": int(v)} for k, v in chan_counts.items()]

            drills.append({
                "reason": entry["reason"],  # = short(cleaned_after, 80)，与 fail_reasons 的 reason 逐字一致
                "family": entry["family"],  # v11.9.12（2026-10-17）：前端文本+族双重校验，防 80 字截断撞车跨族错配
                "total": int(n_sub),
                "top_count": int(top_count),
                "platform_dist": platform_dist,
                "airline_dist": airline_dist,
                "cross": cross,
                "date_trend": date_trend,
                "staff_dist": staff_dist,
                "channel_dist": channel_dist,  # 2026-08-11 新增
                "rescued_count": rescued_count,
                "rescue_rate": rescue_rate,
                "orders": orders_detail,  # v11.2 订单明细 Top20
            })
        return drills

    # v11.9.13（2026-10-17）：全量根因都生成下钻（用户要求每个环节所有异常都能
    # 五维度下钻，不再限 Top 10）。体积：全量 B+D 单月约 +1.5-2MB，
    # 历史月的全量 drill 在 Step B 从 dashboard_data.json 剥离（只留当月），
    # 由前端 ensureMonthDetail 从 monthly/{ym}.json 懒加载，主文件只涨约 2MB。
    out["fail_drill_B"] = build_drilldown("B", top_n=None)
    out["fail_drill_D"] = build_drilldown("D", top_n=None)

    # ========== 8.5 流程归因（v4 定版）==========
    # 阶段分布、子类分布、每日阶段堆叠
    stage_counter = Counter()      # 阶段 -> 单数
    sub_counter = Counter()        # 阶段-子类 -> 单数
    stage_path_counter = Counter() # (阶段, path) -> 单数
    daily_stage = defaultdict(Counter)  # date -> {阶段 -> 单数}
    daily_sub = defaultdict(Counter)    # date -> {子类 -> 单数}
    hourly_stage = defaultdict(Counter)  # 2026-11-21 新增: hour -> {8 大环节 -> 单数}，供日报 24h×环节交叉（B+D 合计）
    hourly_stage_B = defaultdict(Counter)  # 2026-11-22 新增: 同上但仅 B（全自动失败），供日报 06 章与看板 B 口径一致

    for _, r in df.iterrows():
        if r["path"] not in ("B", "D"):
            continue
        stage, sub = classify_stage(r.get("第一次失败原因", "") or r.get("失败原因", ""))
        stage_counter[stage] += 1
        sub_counter[sub] += 1
        stage_path_counter[(stage, r["path"])] += 1
        d = r.get("_file_date", "")
        if d:
            daily_stage[d][stage] += 1
            daily_sub[d][sub] += 1
        # 2026-11-21 新增: 按创建时间小时 × 8 大环节交叉（仅 B/D 报错单）
        # 环节口径用 family_reason+get_stage_only，与看板 8 大环节及日报 05/07 章一致
        ht = pd.to_datetime(r.get("创建时间"), errors="coerce")
        if pd.notna(ht):
            fam8 = get_stage_only(family_reason(get_root_reason(r)))
            hourly_stage[int(ht.hour)][fam8] += 1
            # 2026-11-22: 纯 B 口径（全自动失败），与看板「失败原因排行 占比(B路径)」一致
            if r["path"] == "B":
                hourly_stage_B[int(ht.hour)][fam8] += 1

    # 阶段汇总（按定义顺序）
    stage_list = ["预定", "支付", "取票", "回填", "验真", "未走完"]
    stage_distribution = []
    total_fail = sum(stage_counter.values())
    for st in stage_list:
        n = stage_counter.get(st, 0)
        pct = round(n / total_fail * 100, 2) if total_fail else 0
        color, _ = STAGE_META.get(st, ("#7a8ba0", ""))
        # 按路径拆
        b_n = stage_path_counter.get((st, "B"), 0)
        d_n = stage_path_counter.get((st, "D"), 0)
        stage_distribution.append({
            "stage": st,
            "total": n,
            "B": b_n,
            "D": d_n,
            "pct": pct,
            "color": color,
        })

    # 子类明细（按阶段排序）
    sub_list = []
    # 阶段内排序：B+D 总量倒序
    for st in stage_list:
        for sub, n in sub_counter.most_common():
            if sub.startswith(st + "-"):
                color, _ = STAGE_META.get(st, ("#7a8ba0", ""))
                pct = round(n / total_fail * 100, 2) if total_fail else 0
                sub_list.append({
                    "category": sub,
                    "stage": st,
                    "count": n,
                    "pct": pct,
                    "color": color,
                })

    # 每日阶段堆叠
    daily_stage_list = []
    for d in sorted(daily_stage.keys()):
        row = {"date": d, "total": sum(daily_stage[d].values())}
        for st in stage_list:
            row[st] = daily_stage[d].get(st, 0)
        daily_stage_list.append(row)

    # 每日子类堆叠（用于"取票环节每天分布"）
    daily_sub_list = []
    for d in sorted(daily_sub.keys()):
        row = {"date": d}
        for sub, n in daily_sub[d].most_common():
            row[sub] = n
        daily_sub_list.append(row)

    # 24 小时 × 8 大环节交叉（2026-11-21 新增：日报 24h 各环节报错条数用）
    hourly_stage_list = []
    stage8_order = ["人工环节", "系统环节", "预定环节", "支付环节",
                    "取票环节", "验真环节", "回填环节", "平台环节", "其他环节"]
    hourly_stage_B_list = []  # 2026-11-22: 纯 B 口径（全自动失败），供日报 06 章与看板一致
    for h in range(24):
        row = {"hour": h}
        for st in stage8_order:
            row[st] = hourly_stage[h].get(st, 0)
        row["total"] = sum(hourly_stage[h].values())
        hourly_stage_list.append(row)
        row_b = {"hour": h}
        for st in stage8_order:
            row_b[st] = hourly_stage_B[h].get(st, 0)
        row_b["total"] = sum(hourly_stage_B[h].values())
        hourly_stage_B_list.append(row_b)
    out["hourly_stage"] = hourly_stage_list
    out["hourly_stage_B"] = hourly_stage_B_list

    out["stage_distribution"] = stage_distribution
    out["stage_subcategory"] = sub_list
    out["daily_stage"] = daily_stage_list
    out["daily_subcategory"] = daily_sub_list
    out["total_fail_orders"] = total_fail

    # ========== 9. 平台状态分布（D 订单处理中细节） ==========
    plat_status_dist = Counter()
    for _, r in df.iterrows():
        if r["path"] == "D":
            ps = str(r.get("平台状态", "") or "").strip()
            plat_status_dist[ps] += 1
    out["plat_status_D"] = [{"status": k, "count": v} for k, v in plat_status_dist.most_common()]

    # ========== 9.5. 4 路径全月利润（精确） ==========
    profit_path = {"A": [], "B": [], "C": [], "D": []}
    for _, r in df.iterrows():
        p = r.get("利润")
        if pd.isna(p):
            continue
        try:
            v = float(p)
            if v != v:  # NaN check
                continue
            profit_path[r["path"]].append(v)
        except (ValueError, TypeError):
            pass
    out["path_profit"] = []
    for p in ["A", "B", "C", "D"]:
        arr = profit_path[p]
        s_sum = float(sum(arr)) if arr else 0
        s_avg = float(sum(arr) / len(arr)) if arr else 0
        out["path_profit"].append({
            "name": p, "sum": round(s_sum, 2),
            "avg": round(s_avg, 2),
            "count": len(arr),
        })

    # ========== 10. 关键洞察 ==========
    insights = []
    # 第一周 vs 最后一周
    first7 = daily[:7]
    last7 = daily[-7:]
    if first7 and last7:
        cov_first = sum(d["auto_coverage_rate"] for d in first7) / len(first7)
        cov_last = sum(d["auto_coverage_rate"] for d in last7) / len(last7)
        b_first = sum(d["B_ratio"] for d in first7) / len(first7)
        b_last = sum(d["B_ratio"] for d in last7) / len(last7)
        insights.append({
            "title": "📉 自动覆盖率持续下滑",
            "level": "danger",
            "text": f"第一周 {cov_first:.1f}% → 最后一周 {cov_last:.1f}%（{cov_last-cov_first:+.1f}%），自动流程覆盖在恶化。",
        })
        insights.append({
            "title": "📈 B 全自动失败占比飙升",
            "level": "warning",
            "text": f"第一周 {b_first:.1f}% → 最后一周 {b_last:.1f}%（{b_last-b_first:+.1f}%），更多订单需要人工救场。",
        })
        insights.append({
            "title": "💸 月度累计亏损",
            "level": "danger",
            "text": f"{month_label} 累计利润 {out['summary']['total_profit']:+,.0f} 元（单均 {out['summary']['avg_profit']:+.2f}），整体亏损。",
        })
    # 9C 异常
    nine_c = next((a for a in airline if a["airline"] == "9C"), None)
    if nine_c:
        insights.append({
            "title": "🚨 9C 航司异常集中",
            "level": "danger",
            "text": f"9C 单量 {nine_c['total']:,}（占 {nine_c['total']/out['summary']['ticket_total']*100:.1f}%），D 订单处理中 {nine_c['D']} 单，D 占比 {nine_c['D_ratio']:.1f}%。",
        })
    out["insights"] = insights

    return out


def _acquire_gen_lock(max_age_sec: int = 2400) -> bool:
    """v10.16.1（2026-09-01）：gen 互斥锁。

    背景：watcher 事件触发的 gen 和 30 分钟兜底任务的 gen 会并发跑，
    同时写 monthly/*.json 和 dashboard_data.json（最后写者胜出 + git 竞争）。
    锁文件在 auto_sync/data/（已 gitignore）；持有者 pid 存活则拒绝，
    pid 死亡或锁超龄（40 分钟，单次 gen 上限 ~15 分钟）则接管。
    """
    import subprocess as _sp
    lock_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "auto_sync", "data")
    os.makedirs(lock_dir, exist_ok=True)
    lock_path = os.path.join(lock_dir, "gen.lock")
    if os.path.exists(lock_path):
        try:
            with open(lock_path) as f:
                old_pid = int(f.read().strip().split("|")[0])
            r = _sp.run(["tasklist", "/FI", f"PID eq {old_pid}", "/NH"],
                        capture_output=True, text=True,
                        encoding="utf-8", errors="replace",
                        creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0)
            age = time.time() - os.path.getmtime(lock_path)
            if str(old_pid) in (r.stdout or "") and age < max_age_sec:
                print(f"[锁] 另一个 gen 正在运行 (PID {old_pid}, age {age/60:.0f}min)，本次跳过")
                return False
        except (ValueError, OSError):
            pass
        try:
            os.remove(lock_path)
        except OSError:
            pass
    with open(lock_path, "w") as f:
        f.write(str(os.getpid()))
    return True


def _release_gen_lock():
    lock_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "auto_sync", "data", "gen.lock")
    try:
        with open(lock_path) as f:
            owner = f.read().strip().split("|")[0]
        if owner == str(os.getpid()):  # Windows: 先关句柄再删
            os.remove(lock_path)
    except (OSError, ValueError):
        pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--month", default="all",
                        help="指定月份 2026-05 / 2026-06，或 'all' 跑全部")
    parser.add_argument("--force", action="store_true",
                        help="强制全转所有 xlsx → parquet（xlsx 重新上传但 mtime 顺序倒挂时用）")
    args = parser.parse_args()

    # v10.16.1：并发互斥（拿不到锁 = 已有 gen 在跑，本次直接退出）
    if not _acquire_gen_lock():
        return
    try:
        _main_inner(args)
    finally:
        _release_gen_lock()


def _main_inner(args):

    # v10.13：先 sync raw（xlsx → parquet 增量），再 load_all
    print("[Step 1] 同步 xlsx → raw parquet（增量）")
    sync_raw(force=args.force)
    print()

    df_all = load_all()
    df_all = classify(df_all)

    # v11.2（2026-09-05，用户拍板 B 方案）：主口径切换为独立订单口径（主单去重）。
    # 快照口径（旧口径）并行保留在 summary.snapshot，供双口径对照。
    df_snap = df_all
    df_all = dedup_master_orders(df_all)
    # 2026-11-27：拆单聚合改写了锁定人/失败原因，path 必须按聚合后的字段重判
    # （否则沿用父行的空锁定人 → 拆单仍被判 A）
    df_all = classify(df_all)
    df_snap = df_snap.copy()
    df_snap["_month"] = df_snap["_file_date"].str[:7]
    snap_sum = snapshot_summary(df_snap)
    print(f"[切分·快照口径] 总={len(df_snap):,} 行 | "
          f"A={(df_snap['path']=='A').sum():,}, B={(df_snap['path']=='B').sum():,}, "
          f"C={(df_snap['path']=='C').sum():,}, D={(df_snap['path']=='D').sum():,}")
    _o = df_all[df_all["_in_order"]] if "_in_order" in df_all.columns else df_all
    _t = df_all[df_all["_in_ticket"]] if "_in_ticket" in df_all.columns else df_all
    print(f"[切分·订单总量(原单)] 总={len(_o):,} | "
          f"A={(_o['path']=='A').sum():,}, B={(_o['path']=='B').sum():,}, "
          f"C={(_o['path']=='C').sum():,}, D={(_o['path']=='D').sum():,}")
    print(f"[切分·出票总量(取反)] 总={len(_t):,} | "
          f"A={(_t['path']=='A').sum():,}, B={(_t['path']=='B').sum():,}, "
          f"C={(_t['path']=='C').sum():,}, D={(_t['path']=='D').sum():,} | "
          f"失效={int(df_all['_invalid'].sum()) if '_invalid' in df_all.columns else 0:,}\n")

    # v11（2026-09-03）：AI 语义归因预 pass
    # 规则未命中的 unique 原因交给智谱 GLM 归类（带全量缓存 + 失败降级），
    # 结果填进 _AI_FAMILY_MAP 供 family_reason 使用。AI 挂了不影响主流程。
    try:
        from auto_sync.ai_classifier import classify_unmatched
        uniq = set()
        for col in ("第一次失败原因", "失败原因"):
            if col in df_all.columns:
                uniq.update(x.strip() for x in df_all[col].fillna("").astype(str).unique() if x.strip())
        cleaned_uniq = {clean_reason_text(u) for u in uniq}
        cleaned_uniq.discard("")
        unmatched = [u for u in cleaned_uniq
                     if not any(re.search(p, u) for p, _ in REASON_FAMILY_RULES)
                     and u != "(无)"]
        print(f"[AI 归因] unique 原因 {len(cleaned_uniq)} 条，规则未命中 {len(unmatched)} 条，"
              f"开始语义归类（缓存命中部分零调用）...")
        _AI_FAMILY_MAP.update(classify_unmatched(unmatched))
        print(f"[AI 归因] 新增归类 {len(_AI_FAMILY_MAP)} 条")
    except Exception as e:
        print(f"[AI 归因] 预 pass 异常（继续走规则兜底）: {type(e).__name__}: {e}")

    # 按月分桶
    df_all["_month"] = df_all["_file_date"].str[:7]  # "2026-05-01" -> "2026-05"
    available_months = sorted(df_all["_month"].unique().tolist())
    print(f"[月份] 发现 {len(available_months)} 个月份：{available_months}")

    # 决定跑哪些月
    if args.month == "all":
        target_months = available_months
    else:
        if args.month not in available_months:
            print(f"[错误] 月份 {args.month} 在数据中不存在（已有：{available_months}）")
            return
        target_months = [args.month]

    # 逐月聚合
    months_data = {}
    # D30（2026-07-18）：跨月跟踪前一日 platform 数据（让 7-1 vs 6-30 也能对比）
    # 结构：{ platform_name: {"total": n, "A": a, "B": b, "C": c, "D": d} }
    prev_day_platform = {}
    for m in target_months:
        df_m = df_all[df_all["_month"] == m].copy()
        print(f"\n[跑] {m} · {len(df_m):,} 单 · {df_m['_file_date'].nunique()} 天")
        months_data[m] = build_month_data(df_m, m)

        # 按日再聚合一次（v6 增强：日份切换时所有详细数据可用）
        # 单日数据精简版：只保留前 5 维度 + 失败原因 + 平台状态 + 阶段分布
        daily_detail = {}
        prev_day_reasons_b = {}  # v10.14.6: 前一天 fail_reasons_B reason->count
        prev_day_reasons_d = {}  # 同上 D 订单处理中
        prev_date_str = None  # D30：前一天的日期（跨月也正确，因为 prev_day_platform 跨月持久化）
        for date in sorted(df_m["_file_date"].unique()):
            df_day = df_m[df_m["_file_date"] == date].copy()
            if len(df_day) == 0:
                continue
            day_data = build_month_data(df_day, date, is_daily=True)  # v10.15 单日不归并"其他"
            # 精简：去掉单日用不到的字段
            day_data.pop("weekly", None)
            day_data.pop("insights", None)
            # D30：先抓当天的完整 platform list（截断前），用于明天 prev 基准
            today_platform_full = {p['platform']: {k: p[k] for k in ('total', 'A', 'B', 'C', 'D')}
                                    for p in day_data.get('platform', [])}
            # 2026-07-20: airline / platform / channel / staff 全部全量展示
            # 之前航司/平台/渠道/员工 Top 5 截断 → 用户要求"和 airline 一样全量展示"
            # 单日最多 ~20-30 个, 体量可控, 不再截断
            if "airline" in day_data and isinstance(day_data["airline"], list):
                pass  # 全量展示
            else:
                day_data["airline"] = day_data.get("airline", [])
            # D30：给 platform 数组加 prev_total/prev_A/prev_B/prev_C/prev_D
            # 缺失平台 = 0（昨天没单）。跨月场景：7-1 的 prev = 6-30（prev_day_platform 跨月持久化）
            for p in day_data.get('platform', []):
                prev_p = prev_day_platform.get(p['platform'], {})
                p['prev_total'] = prev_p.get('total', 0)
                p['prev_A'] = prev_p.get('A', 0)
                p['prev_B'] = prev_p.get('B', 0)
                p['prev_C'] = prev_p.get('C', 0)
                p['prev_D'] = prev_p.get('D', 0)
                p['prev_date'] = prev_date_str  # D30：prev 基准 = 前一天日期（首日为 null）
            # 精简：失败原因**不截断**（v10.8 修复，2026-06-23）
            # 之前切 Top 10 导致日表族内变体被截断：例如"预定环节-预定异常"族 6-21 有 21 个变体 63 单
            # 切 Top 10 后该族只剩 2 个变体 14 单（差 49 单），族总 vs 变体累加对不上
            # 不截断让 dashboard 展开族时能拿到完整变体 list（单日变体数通常 < 100，影响不大）
            # 航司/平台/渠道/员工/阶段子类 继续 Top 5/10 精简（这些不影响族聚合一致性）
            # 精简：subcategory Top 10
            if "stage_subcategory" in day_data and isinstance(day_data["stage_subcategory"], list):
                day_data["stage_subcategory"] = day_data["stage_subcategory"][:10]
            # plat_status_D 全留（量小）
            # v10.14.6（2026-07-02）：给 fail_reasons_B/D 加 prev_count（来自前一天）
            # 用户反馈：变体对比基准应该是"前一天"，不是"上月"
            for r in day_data.get('fail_reasons_B', []):
                r['prev_count'] = prev_day_reasons_b.get(r['reason'], 0)
                r['prev_month'] = date  # prev 基准 = 前一天日期
            for r in day_data.get('fail_reasons_D', []):
                r['prev_count'] = prev_day_reasons_d.get(r['reason'], 0)
                r['prev_month'] = date
            # 更新 prev 为当前（用于下一天的对比）
            prev_day_reasons_b = {r['reason']: r['count'] for r in day_data.get('fail_reasons_B', [])}
            prev_day_reasons_d = {r['reason']: r['count'] for r in day_data.get('fail_reasons_D', [])}
            # D30：更新 prev_day_platform = 当天完整数据（明天 prev 基准）
            prev_day_platform = today_platform_full
            prev_date_str = date  # D30：明天用
            daily_detail[date] = day_data
        months_data[m]["daily_detail"] = daily_detail
        print(f"  [daily_detail] {len(daily_detail)} 天")
        # v10.12 增量校验（2026-06-29）：源 xlsx 数 vs daily_detail 数，防止漏读
        # v10.13 改用 parquet 校验（更准，反映 raw 层状态）
        month_prefix = f"{m}-"
        src_count = sum(1 for f in os.listdir(DATA_DIR)
                        if f.startswith(month_prefix) and f.endswith(".xlsx"))
        raw_count = sum(1 for f in os.listdir(RAW_DIR)
                        if f.startswith(month_prefix) and f.endswith(".parquet"))
        if src_count != len(daily_detail) or raw_count != len(daily_detail):
            print(f"  [WARN] {m} xlsx={src_count}, parquet={raw_count}, daily_detail={len(daily_detail)} "
                  f"差={src_count - len(daily_detail)}，建议重跑 sync_raw")
        else:
            print(f"  [OK] {m} {src_count} 天对齐（xlsx/parquet/daily_detail）")

    # ========== v10.13 写入：分层存储 ==========
    os.makedirs(MONTHLY_DIR, exist_ok=True)
    from datetime import datetime, timezone, timedelta
    bj_tz = timezone(timedelta(hours=8))
    generated_at = datetime.now(bj_tz).strftime("%Y-%m-%d %H:%M:%S")

    # v10.14.5（2026-07-02）：给 fail_reasons_B / D 加 prev_count + prev_month 字段
    # 让 dashboard 展开族时能在"原始根因"列表里显示"vs 上月"对比
    for i, m in enumerate(target_months):
        if i == 0:
            # 第一个月没有 prev，所有项 prev_count = 0
            for r in months_data[m].get('fail_reasons_B', []):
                r['prev_count'] = 0
                r['prev_month'] = None
            for r in months_data[m].get('fail_reasons_D', []):
                r['prev_count'] = 0
                r['prev_month'] = None
            continue
        prev_m = target_months[i - 1]
        prev_data = months_data[prev_m]
        prev_b = {r['reason']: r['count'] for r in prev_data.get('fail_reasons_B', [])}
        prev_d = {r['reason']: r['count'] for r in prev_data.get('fail_reasons_D', [])}
        for r in months_data[m].get('fail_reasons_B', []):
            r['prev_count'] = prev_b.get(r['reason'], 0)
            r['prev_month'] = prev_m
        for r in months_data[m].get('fail_reasons_D', []):
            r['prev_count'] = prev_d.get(r['reason'], 0)
            r['prev_month'] = prev_m

    # Step A：每月的聚合数据写到 monthly/{month}.json（原子写入）
    monthly_index = {}
    for m, data in months_data.items():
        monthly_path = os.path.join(MONTHLY_DIR, f"{m}.json")
        atomic_write_json(monthly_path, data)
        monthly_index[m] = f"monthly/{m}.json"
        print(f"[输出] {monthly_path} ({os.path.getsize(monthly_path)/1024:.1f} KB)")

    # Step B：顶层 dashboard_data.json（v10.16：剥离 daily_detail，防 jsDelivr 20MB 超限）
    # 背景（2026-08-31）：顶层 19.8MB，逼近 jsDelivr 单文件 20MB 硬上限，9 月新数据必超。
    # 方案：daily_detail 只保留在 monthly/{ym}.json（Step A 本来就写全量），
    #       顶层 months 不带 daily_detail；dashboard_v5.html 的 ensureMonthDetail()
    #       在日/周下钻时从 monthly/{ym}.json 懒加载合入（失败自动降级 daily 单行聚合）。
    months_top = {}
    for m, data in months_data.items():
        months_top[m] = {k: v for k, v in data.items() if k != "daily_detail"}
        # v11.9.13：历史月的全量 fail_drill 剥离出主文件（只留当月的），
        # 防止 6 个月 × 全量 drill 把主文件撑到 14MB+（jsDelivr 20MB 上限 + 首屏加载）。
        # 历史月切到时由前端 ensureMonthDetail() 从 monthly/{ym}.json 懒加载合入。
        if m != target_months[-1]:
            months_top[m]["fail_drill_B"] = []
            months_top[m]["fail_drill_D"] = []
        # v11.2：快照口径并行注入（双口径对照）
        if m in snap_sum:
            months_top[m].setdefault("summary", {})["snapshot"] = snap_sum[m]
            months_data[m].setdefault("summary", {})["snapshot"] = snap_sum[m]

    # v11：AI 归因统计（按 B+D 失败单量拆：规则命中 / AI 补充 / 仍兜底）
    ai_stats = {"rules_orders": 0, "ai_orders": 0, "fallback_orders": 0,
                "ai_family_count": len(_AI_FAMILY_MAP)}
    for data in months_data.values():
        for r in (data.get("fail_reasons_B", []) or []) + (data.get("fail_reasons_D", []) or []):
            fam = r.get("family", "")
            if "-AI:" in fam:
                ai_stats["ai_orders"] += r.get("count", 0)
            elif "兜底" in fam or "空原因" in fam:
                ai_stats["fallback_orders"] += r.get("count", 0)
            else:
                ai_stats["rules_orders"] += r.get("count", 0)
    tot_fail = ai_stats["rules_orders"] + ai_stats["ai_orders"] + ai_stats["fallback_orders"]
    if tot_fail:
        ai_stats["ai_cover_pct"] = round(ai_stats["ai_orders"] / tot_fail * 100, 2)
        ai_stats["rules_cover_pct"] = round(ai_stats["rules_orders"] / tot_fail * 100, 2)
        ai_stats["fallback_pct"] = round(ai_stats["fallback_orders"] / tot_fail * 100, 2)
    print(f"[AI 归因] 失败单量口径：规则 {ai_stats['rules_orders']:,}（{ai_stats.get('rules_cover_pct', 0)}%）"
          f" + AI {ai_stats['ai_orders']:,}（{ai_stats.get('ai_cover_pct', 0)}%）"
          f" + 兜底 {ai_stats['fallback_orders']:,}（{ai_stats.get('fallback_pct', 0)}%）")

    # v12.0（2026-11-21）：主文件瘦身——months 只保留最近 KEEP_MONTHS_MAIN 个月，
    # 被移除的历史月写成轻量聚合文件 monthly/{ym}_litesum.json（~600KB/月）。
    # 背景：dashboard_data.json 随月份累积无限膨胀（7 个月 5.75MB，其中历史月
    # months 占 4.2MB），前端每次打开全量下载，越用越慢。
    # 前端配套：dashboard_v5.html ensureMonthData() 切换历史月时按需拉 litesum，
    # available_months / monthly_index 保留完整（月切换器与日明细下钻不受影响）。
    KEEP_MONTHS_MAIN = 3
    month_summary_index = {}
    _all_ms = sorted(months_top.keys())
    _drop_ms = _all_ms[:-KEEP_MONTHS_MAIN] if len(_all_ms) > KEEP_MONTHS_MAIN else []
    for ym in _drop_ms:
        atomic_write_json(os.path.join(OUT_DIR, "monthly", f"{ym}_litesum.json"), months_top[ym])
        month_summary_index[ym] = f"monthly/{ym}_litesum.json"
    if _drop_ms:
        for ym in _drop_ms:
            del months_top[ym]
        print(f"[瘦身] 主文件保留最近 {KEEP_MONTHS_MAIN} 个月 {sorted(months_top.keys())}；"
              f"{len(_drop_ms)} 个历史月 {_drop_ms} → monthly/*_litesum.json")

    final = {
        "generated_at": generated_at,
        "available_months": available_months,
        "current_month": target_months[-1],
        "monthly_index": monthly_index,
        "month_summary_index": month_summary_index,
        "ai_attribution": ai_stats,
        "months": months_top,
        # 兼容旧版（顶层还有默认月数据，前端可平滑切换；同样剥离 daily_detail）
        **months_top[target_months[-1]],
    }
    out_path = os.path.join(OUT_DIR, "dashboard_data.json")
    atomic_write_json(out_path, final)
    print(f"\n[输出] {out_path} ({os.path.getsize(out_path)/1024:.1f} KB) [v10.16 已剥离 daily_detail]")
    print(f"[统计] 月份={target_months}，"
          f"总单数={sum(months_data[m]['summary']['total_orders'] for m in target_months):,}")


if __name__ == "__main__":
    main()
