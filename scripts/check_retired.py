# -*- coding: utf-8 -*-
"""
下线检测:对照各厂商官方页面,自动移除已经下线(不再售卖/调用)的模型。

判定依据(满足其一即移除):
  1. 模型带 retireDate(官方公布的关停日期),且日期已到;
  2. 模型出现在官方页面的「已下线」名单里(Kimi / MiniMax / Google / Anthropic);
  3. 模型连续 ABSENT_DAYS 天(按不同日期计)在官方页面上找不到。

安全阀:
  - 抓取失败、或页面上连该厂商的型号族都匹配不到(改版 / 反爬 / JS 渲染)时,
    该厂商本次记为「无法判定」,不累计缺席天数;
  - 国际厂商默认跳过(需代理),加 --all 才检查;JS 渲染页面和开放权重厂商只按日期判定;
  - 被移除的模型完整归档到 data/retired.json,可随时恢复;
  - 观察期内的疑似下线模型写入 data/retired_check.json,网站横幅会提示。

用法:
    python scripts/check_retired.py              # 国内厂商
    python scripts/check_retired.py --all        # 含国际厂商(需 HTTP(S)_PROXY)
    python scripts/check_retired.py --dry-run    # 只报告,不改任何文件
"""
import html
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = ROOT / "data" / "prices.json"
RETIRED_FILE = ROOT / "data" / "retired.json"
STATE_FILE = ROOT / "data" / "retired_state.json"
REPORT_FILE = ROOT / "data" / "retired_check.json"

ABSENT_DAYS = 3  # 连续多少个不同日期在官方页找不到才移除
FETCH_FAIL_ALARM = 3  # 抓取失败达到这个家数视为巡检环境异常(网站横幅 + Actions 标红)
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36",
           "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}

# 各厂商的机器可读来源。family = 该厂商型号族的正则,匹配不到说明页面不可信;
# offline_heading / offline_row = 官方页面上「已下线」名单所在的章节标题 / 表格行特征
SOURCES = {
    "deepseek": {"url": "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/", "family": r"deepseek-"},
    "qwen": {"url": "https://help.aliyun.com/zh/model-studio/model-pricing", "family": r"qwen\d"},
    "zhipu": {"url": "https://docs.bigmodel.cn/cn/guide/start/pricing", "family": r"glm-\d"},
    "ernie": {"url": "https://cloud.baidu.com/doc/qianfan/s/wmh4sv6ya", "family": r"ernie[- ]?\d"},
    "minimax": {"url": "https://platform.minimaxi.com/docs/faq/models.md", "family": r"minimax-m\d",
                "offline_heading": "已下线与停开模型"},
    "doubao": {"url": "https://docs.volcengine.com/api/search/openSearchNew?Query=" + urllib.parse.quote("模型价格"),
               "kind": "volc_search", "family": r"doubao-seed-\d"},
    "moonshot": {"url": "https://platform.moonshot.cn/docs/models.md", "family": r"kimi-k\d",
                 "offline_heading": "已下线模型"},
    # 以下为国际厂商,默认跳过
    "openai": {"url": "https://developers.openai.com/api/docs/pricing.md", "family": r"gpt-\d", "intl": True},
    "anthropic": {"url": "https://platform.claude.com/docs/en/about-claude/model-deprecations.md",
                  "family": r"claude-[a-z]+-\d", "offline_row": r"\|\s*retired\s*\|", "intl": True},
    "google": {"url": "https://ai.google.dev/gemini-api/docs/models.md", "family": r"gemini-[a-z0-9-]+",
               "offline_heading": "Previous models", "intl": True},
    "xai": {"url": "https://docs.grok.com/developers/models", "family": r"grok-\d", "intl": True},
    "mistral": {"url": "https://docs.mistral.ai/models", "family": r"mistral-", "intl": True},
    "meta": {"url": "https://dev.meta.ai/docs/pricing-rate-limits.md", "family": r"muse-[a-z]+-\d", "intl": True},
}

# 不做「页面上还在不在」检查的厂商(仍按 retireDate 判定)
NO_PRESENCE = {
    "hunyuan": "腾讯云文档为 JS 渲染,脚本抓不到价目表",
    "longcat": "文档站为 JS 渲染,脚本抓不到价目表",
    "lingyi": "已停服,无在售模型",
    "microsoft": "开放权重模型,没有「下线」概念",
}


def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=40) as resp:
        return resp.read().decode("utf-8", errors="replace")


def page_text(src: dict) -> str:
    """取页面可检索文本(小写)。不去掉 <script>:有的厂商把型号表放在内嵌 JSON 里。"""
    raw = fetch(src["url"])
    if src.get("kind") == "volc_search":
        # 火山引擎文档站是 JS 渲染,用站内搜索接口拿《模型价格》全文
        parts = []

        def walk(o):
            if isinstance(o, dict):
                for k, v in o.items():
                    if k == "FullContent" and isinstance(v, str) and "doubao-seed" in v.lower():
                        parts.append(v)
                    else:
                        walk(v)
            elif isinstance(o, list):
                for x in o:
                    walk(x)

        walk(json.loads(raw))
        raw = "\n".join(parts)
    # 只剔除真正的标签(以字母或 / 开头)以及注释/声明:Markdown 表格里的「< 200k prompt tokens」「<272K context length」
    # 是正文,若按 <...> 一刀切会连同后面几行模型一起吞掉,造成「缺席」误判(2026-12-27 修复,OpenAI / xAI 受影响)
    tags = r"<!--.*?-->|<![^>]*>|<\?[^>]*>|</?[a-zA-Z][^>]*>"
    return html.unescape(re.sub(tags, " ", raw, flags=re.S)).lower()


def offline_section(text: str, heading: str) -> str:
    """取「## heading」到下一个同级或更高级标题之间的文本"""
    m = re.search(r"^(#+)\s*" + re.escape(heading.lower()), text, flags=re.M)
    if not m:
        return ""
    rest = text[m.end():]
    nxt = re.search(r"^#{1," + str(len(m.group(1))) + r"}\s", rest, flags=re.M)
    return rest[:nxt.start()] if nxt else rest


def offline_rows(text: str, row: str) -> str:
    """取含指定特征的表格行(如 Anthropic 状态表里标 Retired 的行)"""
    return "\n".join(line for line in text.splitlines() if re.search(row, line))


def aliases(m: dict) -> list:
    """模型名的若干种官方写法:录入的 aliases + 由展示名推导的两种连字符形式"""
    base = re.sub(r"[（(].*?[)）]", "", m["name"].lower()).strip()   # 去掉括号里的档位说明
    base = re.split(r"\s*/\s*", base)[0].strip()                       # "A / B" 只取前者
    dashed = re.sub(r"[\s_]+", "-", base)
    out = list(m.get("aliases") or [])
    for a in (dashed, re.sub(r"(\d)\.(\d)", r"\1-\2", dashed)):
        if a and a not in out:
            out.append(a)
    return out


def found_in(text: str, alias: str) -> bool:
    """整词匹配:别名前后不能再接字母数字(避免 gpt-5 命中 gpt-5.1)"""
    return re.search(r"(?<![a-z0-9])" + re.escape(alias) + r"(?![a-z0-9.])", text) is not None


def load(path: Path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def main():
    argv = sys.argv[1:]
    dry = "--dry-run" in argv
    only = next((a for a in argv if not a.startswith("--")), None)
    include_intl = "--all" in argv or bool(os.environ.get("RUN_ALL_VENDORS"))
    today = date.today().isoformat()

    data = load(DATA_FILE, None)
    retired = load(RETIRED_FILE, {"models": []})
    state = load(STATE_FILE, {})
    removed, suspected, upcoming, skipped, checked = [], [], [], [], []

    def archive(v, m, retire_date, reason, source):
        retired["models"].append({"vendor": v["name"], "vendorId": v["id"], **m,
                                  "retireDate": retire_date, "retiredAt": today,
                                  "reason": reason, "source": source})
        v["models"].remove(m)
        removed.append({"vendor": v["name"], "name": m["name"], "reason": reason})

    for v in data["vendors"]:
        vid = v["id"]
        if only and vid != only:
            continue

        # 依据 1:官方公布的关停日期已到
        for m in list(v["models"]):
            rd = m.get("retireDate")
            if not rd:
                continue
            if rd <= today:
                archive(v, m, rd, f"官方公布的关停日期 {rd} 已到", m.get("retireSource") or "见模型备注")
            else:
                upcoming.append({"vendor": v["name"], "name": m["name"], "retireDate": rd})
        if not v["models"]:
            continue

        # 依据 2 / 3:对照官方页面
        src = SOURCES.get(vid)
        if vid in NO_PRESENCE or not src:
            skipped.append({"vendor": v["name"], "reason": NO_PRESENCE.get(vid, "未配置检测来源")})
            continue
        if src.get("intl") and not include_intl:
            skipped.append({"vendor": v["name"], "reason": "国际厂商需代理,未加 --all"})
            continue
        try:
            text = page_text(src)
        except Exception as e:
            skipped.append({"vendor": v["name"], "reason": f"抓取失败: {str(e)[:80]}"})
            continue
        if not re.search(src["family"], text):
            skipped.append({"vendor": v["name"], "reason": "页面上没有该厂商的型号族,疑似改版或反爬,本次无法判定"})
            continue
        checked.append(v["name"])

        offline = offline_section(text, src["offline_heading"]) if src.get("offline_heading") else ""
        if src.get("offline_row"):
            offline += "\n" + offline_rows(text, src["offline_row"])

        for m in list(v["models"]):
            names = aliases(m)
            key = f"{vid}:{m['name']}"
            if offline and any(found_in(offline, a) for a in names):
                archive(v, m, m.get("retireDate"), "官方页面已列入下线名单", src["url"])
                state.pop(key, None)
                continue
            if any(found_in(text, a) for a in names):
                state.pop(key, None)
                continue
            rec = state.setdefault(key, {"vendor": v["name"], "vendorId": vid, "name": m["name"], "days": []})
            if today not in rec["days"]:
                rec["days"].append(today)
            if len(rec["days"]) >= ABSENT_DAYS:
                archive(v, m, None,
                        f"连续 {len(rec['days'])} 天({rec['days'][0]} ~ {rec['days'][-1]})未出现在官方页面", src["url"])
                state.pop(key, None)
            else:
                suspected.append({"vendor": v["name"], "name": m["name"], "absentDays": len(rec["days"])})

    live = {f"{v['id']}:{m['name']}" for v in data["vendors"] for m in v["models"]}
    state = {k: s for k, s in state.items() if k in live}
    # 抓取失败的厂商单独列出:数量多说明巡检环境的网络出了问题,网站横幅和 Actions 会据此报警
    fetch_failed = [s["vendor"] for s in skipped if s["reason"].startswith("抓取失败")]
    report = {"checkedAt": today, "checked": checked, "removed": removed,
              "suspected": suspected, "upcoming": upcoming, "skipped": skipped,
              "fetchFailed": fetch_failed}

    if not dry:
        retired["updatedAt"] = today
        DATA_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        RETIRED_FILE.write_text(json.dumps(retired, ensure_ascii=False, indent=2), encoding="utf-8")
        STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        REPORT_FILE.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    total = sum(len(v["models"]) for v in data["vendors"])
    print(f"下线检测{'(预览,未写入)' if dry else ''}:已对照 {len(checked)} 家,现有 {total} 个模型")
    for r in removed:
        print(f"  移除: {r['vendor']} · {r['name']} —— {r['reason']}")
    for s in suspected:
        print(f"  观察: {s['vendor']} · {s['name']} —— 已连续 {s['absentDays']} 天未出现")
    for u in upcoming:
        print(f"  即将下线: {u['vendor']} · {u['name']} —— {u['retireDate']}")
    for s in skipped:
        print(f"  跳过: {s['vendor']} —— {s['reason']}")
    if len(fetch_failed) >= FETCH_FAIL_ALARM:
        print(f"  ⚠ 注意:{len(fetch_failed)} 家厂商官方页面抓取失败,巡检环境网络异常,下线检测本次基本未生效")


if __name__ == "__main__":
    main()
