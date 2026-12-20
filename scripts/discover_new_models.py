# -*- coding: utf-8 -*-
"""
新模型发现脚本:抓取各厂商官方定价页/文档页,用厂商特定的命名规则
提取疑似"新模型"名称,与 data/prices.json 中已收录的模型对比,
把未收录的写入 data/new_models.json,网站首页会展示提醒。

用法:
    python scripts/discover_new_models.py          # 检查全部厂商
    python scripts/discover_new_models.py openai   # 只检查指定厂商

注意:
- 页面为 JS 渲染或需登录的厂商(豆包、智谱等)会抓取失败并记录,
  建议定期人工访问其定价页核对。
- 发现的新模型只是名称候选,价格和特性需要人工补充到 prices.json。
"""
import json
import os
import re
import sys
import urllib.request
from datetime import date
from pathlib import Path

# 代理配置:优先使用环境变量 HTTP_PROXY/HTTPS_PROXY(CI/CD 需在 secrets 配置)
# 本地开发时若未设置环境变量,尝试常见本地代理端口
if 'HTTP_PROXY' not in os.environ and not os.environ.get('CI'):
    for cand in ('http://127.0.0.1:10808', 'http://127.0.0.1:7890', 'http://127.0.0.1:10809'):
        try:
            urllib.request.urlopen(urllib.request.Request(
                'https://github.com', headers={'User-Agent': 'test'}), timeout=3).close()
            break
        except Exception:
            os.environ['HTTP_PROXY'] = os.environ['HTTPS_PROXY'] = cand

# 安装代理处理器(若已通过环境变量设置)
if os.environ.get('HTTP_PROXY') or os.environ.get('HTTPS_PROXY'):
    _proxy_handler = urllib.request.ProxyHandler({
        'http': os.environ.get('HTTP_PROXY'),
        'https': os.environ.get('HTTPS_PROXY'),
    })
    _opener = urllib.request.build_opener(_proxy_handler)
    urllib.request.install_opener(_opener)

ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = ROOT / "data" / "prices.json"
RETIRED_FILE = ROOT / "data" / "retired.json"
NEW_FILE = ROOT / "data" / "new_models.json"

HEADERS = {"User-Agent": "Mozilla/5.0 (token-price-tracker/1.0)"}

# 每个厂商的模型命名模式(用于从页面文本中提取模型名)
PATTERNS = {
    "openai": r"\bgpt-[0-9][0-9a-z.\-]*\b",
    "anthropic": r"\bclaude[- ][a-z0-9]+[- ][0-9][0-9a-z.\-]*\b",
    "google": r"\bgemini[- ][0-9][0-9a-z.\-]*\b",
    "xai": r"\bgrok[- ][0-9][0-9a-z.\-]*\b",
    "mistral": r"\b(mistral|magistral|ministral)[ -][a-z0-9][0-9a-z.\-]*\b",
    "deepseek": r"\bdeepseek[- ][a-z0-9][0-9a-z.\-]*\b",
    "qwen": r"\bqwen[0-9][0-9a-z.\-]*\b",
    "zhipu": r"\bglm[- ]?[0-9][0-9a-z.\-]*\b",
    "ernie": r"\bernie[- ]?[0-9][0-9a-z.\-]*\b",
    "minimax": r"\bminimax[- ]?[a-z0-9][0-9a-z.\-]*\b",
    "doubao": r"\bdoubao[- ][a-z0-9][0-9a-z.\-]*\b",
    "hunyuan": r"\bhunyuan[- ][a-z0-9][0-9a-z.\-]*\b",
    "moonshot": r"\bkimi[- ]?[k0-9][0-9a-z.\-]*\b",
    "meta": r"\bllama[- ]?[0-9][0-9a-z.\-]*\b",
    "microsoft": r"\bphi[- ]?[0-9][0-9a-z.\-]*\b",
    "longcat": r"\blongcat[- ][a-z0-9][0-9a-z.\-]*\b",
}


def normalize(name: str) -> str:
    return re.sub(r"[\s\-_.]", "", name.lower())


# 非 LLM 模型族:图片/视频/3D 生成、语音、向量等按 token 计价站不收录的候选,直接排除
NON_LLM_RE = re.compile(
    r"(seedream|seedance|seed3d|imagine|image|video|tts|asr|transcribe|translate|"
    r"whisper|voice|speech|music|audio|realtime|embed|rerank|ocr|3d)", re.IGNORECASE)


def version_of(name: str) -> float:
    """取名称中的第一个数字作为版本号,如 gpt-4.1 -> 4.1,claude opus 4.5 -> 4.5"""
    m = re.search(r"(\d+(?:\.\d+)?)", name)
    return float(m.group(1)) if m else -1.0


def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")


def main():
    only = sys.argv[1] if len(sys.argv) > 1 else None
    # CI 环境下默认只跑国内厂商(无需代理)，传 --all 可跑全部
    only_cn = '--all' not in sys.argv and not os.environ.get('RUN_ALL_VENDORS')
    data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    # 已下线归档的模型同样算「已收录」:它们仍可能出现在官方页的下线名单里,
    # 不排除的话会被反复报成疑似新模型
    retired = json.loads(RETIRED_FILE.read_text(encoding="utf-8")).get("models", []) if RETIRED_FILE.exists() else []
    result = {"checkedAt": date.today().isoformat(), "newModels": [], "errors": []}

    for vendor in data["vendors"]:
        vid = vendor["id"]
        if only and vid != only:
            continue
        if only_cn and vendor.get("region") != "cn":
            result["errors"].append({"vendor": vendor["name"], "error": "跳过:国际厂商需代理"})
            continue
        pat = PATTERNS.get(vid)
        if not pat:
            continue
        retired_names = [r["name"] for r in retired if r.get("vendorId") == vid]
        known = {normalize(m["name"]) for m in vendor["models"]} | {normalize(n) for n in retired_names}
        # 只报告版本号高于已收录最新版的名称,过滤掉定价页上的历史旧型号
        known_max_ver = max((version_of(n) for n in [m["name"] for m in vendor["models"]] + retired_names),
                            default=-1.0)
        try:
            html = fetch(vendor["source"])
        except Exception as e:
            result["errors"].append({"vendor": vendor["name"], "error": str(e)})
            continue

        found = set()
        for raw in re.findall(pat, html, flags=re.IGNORECASE):
            n = normalize(raw)
            if any(n == k or (len(n) >= 4 and (k.startswith(n) or n.startswith(k))) for k in known):
                continue
            if version_of(raw) <= known_max_ver:
                continue  # 版本号不高于已收录最新版,视为旧型号
            if NON_LLM_RE.search(raw):
                continue  # 图片生成/3D/语音/向量等非 LLM,不收录
            found.add(raw.lower())
        for name in sorted(found)[:15]:
            result["newModels"].append({
                "vendor": vendor["name"],
                "vendorId": vid,
                "name": name,
                "source": vendor["source"],
            })

    NEW_FILE.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"检查完成:发现 {len(result['newModels'])} 个候选新模型,抓取失败 {len(result['errors'])} 家")
    print(f"详情见 {NEW_FILE}")


if __name__ == "__main__":
    main()
