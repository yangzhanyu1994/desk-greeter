"""商品身份与报价复核。检索只提供候选，不能授权展示价格。"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

Item = dict[str, Any]

# 汉字紧邻英文型号也是边界。保留连字符、版本后缀，绝不把 M200 切成 M2。
_WORD = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*(?:[ ]+(?:plus|pro|max|mini|ultra|lite|se)(?![a-z0-9]))*(?:[ ]*\+)?")
_UNIT = re.compile(r"\d+(?:\.\d+)?(?:mm|cm|m|kg|g|w|kw|v|hz|ghz|mah|ml|l|pcs)")
_FILLER = re.compile(
    r"帮我查一下|帮我查|请问|我想问|问一下|看一下|介绍一下|有没有|有货吗|多少钱|怎么卖|"
    r"什么价格|什么价|价格|报价|标价|售价|这个|这款|那个|你们店|店里|有吗|吗|呢|呀|啊|吧|"
    r"有哪几种|有几种|哪几种|有几款|哪几款|有哪些型号|有哪些|选哪款|电动(?=窗帘电机)|"
    r"智能家居控制中枢|智能家居控制中心|智能家居|全屋智能|"
    r"有什么功能|什么功能|有什么特点|是什么|怎么样|介绍下|介绍|aqara|绿米"
)
_PRICE = re.compile(
    r"(?:[¥￥$]|RMB|CNY)?\s*(?:\d{1,8}|\d{1,3}(?:,\d{3})+)(?:\.\d{1,2})?"
    r"\s*(?:元|块|人民币)?(?:\s*[/／每]\s*(?:[a-zA-Z]{1,8}|[个件只对套台组根盒米条包支片份杯次小时天月年人扇张平平方米]{1,4}))?",
    re.I,
)
_MONEY = re.compile(
    r"价[格钱位]?|售价|报价|便宜|折扣|优惠|立减|免费|[¥￥$]|人民币|rmb|cny|多少钱|怎么卖|"
    r"[零〇一二两三四五六七八九十百千万壹贰叁肆伍陆柒捌玖拾佰仟\d]+\s*(?:元|块|折|毛|角|圆)|"
    r"(?<![a-z0-9])\d+(?:\.\d+)?(?![a-z0-9])|[一二两三四五六七八九十][十百千万]", re.I
)


def norm(value: Any) -> str:
    return unicodedata.normalize("NFKC", str(value or "")).casefold().strip()


def _code(word: str) -> bool:
    return (any(c.isdigit() for c in word) and any(c.isalpha() for c in word)
            and not _UNIT.fullmatch(word))


def _model_text(value: Any) -> str:
    text = norm(value)
    text = re.sub(r"(?<=[a-z0-9])\s*[-‐‑‒–—−]\s*(?=[a-z0-9])", "-", text)
    # 听写可能拆成 “M 2 0 0” 或 “H 1 M”，不能让拆开的字符退化成 LIKE 片段。
    text = re.sub(r"(?<![a-z0-9])([a-z]{1,3})\s+(?=\d)", r"\1", text)
    text = re.sub(r"(?<=\d)\s+(?=\d(?![a-z0-9]))", "", text)
    return re.sub(r"(?<=\d)\s+(?=[a-z](?![a-z0-9]))", "", text)


def models(value: Any) -> frozenset[str]:
    return frozenset(m[0].replace(" ", "") for m in _WORD.finditer(_model_text(value)) if _code(m[0]))


@lru_cache(maxsize=2048)
def _identity(name: str, aliases: str) -> frozenset[str]:
    # 名称有型号时，别名中的兼容机型不能反向覆盖主型号。卖点永远不是身份证据。
    return models(name) or models(aliases)


def catalog_model(name: str, aliases: str) -> str:
    """SQLite 仅回传主型号一致的候选，避免在板端构造全库字典。"""
    codes = _identity(name, aliases)
    return next(iter(codes)) if len(codes) == 1 else ""


def item_models(item: Item) -> frozenset[str]:
    return _identity(str(item.get("name") or ""), str(item.get("aliases") or ""))


def terms(query: str) -> list[str]:
    value = _WORD.sub(lambda m: " " if _code(m[0]) else m[0], _model_text(query))
    return [t for t in re.findall(r"[a-z0-9]+|[\u3400-\u9fff]+", _FILLER.sub(" ", value))
            if t not in ("的", "智能", "产品", "型号", "款", "有")]


_COLOR_WORDS = frozenset(
    {"黑色", "白色", "灰色", "银色", "金色", "蓝色", "绿色", "红色", "粉色", "浅灰", "深灰", "曜石黑", "象牙白", "香槟金", "星耀灰"}
)
_COLOR_SPEC_PREFIX = re.compile(r"^规格[：:]\s*[^；;]+[；;]?\s*")


def model_matches(query: str, item: Item) -> bool:
    codes = models(query)
    if len(codes) != 1 or codes != item_models(item):
        return False
    name = norm(item.get("name"))
    # 标题中已有品名时不允许从别名补上另一个品类（例如兼容配件的名称）。
    identity = name if terms(name) else name + " " + norm(item.get("aliases"))
    color_hay = identity + " " + norm(item.get("aliases")) + " " + norm(item.get("highlights"))
    # 同一型号跨品类复用。所有给出的品名/规格均需有证据；纯颜色词允许核对别名/规格中的颜色。
    for t in terms(query):
        hay = color_hay if t in _COLOR_WORDS else identity
        matched = bool(re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", hay)) if t.isascii() else (t in hay)
        if not matched:
            return False
    return True


_ACCESSORY_WORDS = (
    "传动箱", "防水片", "底盒", "底座", "支架", "转接头", "适配器", "电池盒", "装饰框",
    "配件", "附件", "辅件", "安装板", "导轨", "延长线", "连接线", "感应线", "遥控器",
    "保护套", "安装座", "充电座", "固定座", "背板", "挂架",
)
_HOST_CATEGORY_WORDS = (
    "电机", "主机", "门锁", "网关", "传感器", "开关", "插座", "旋钮", "射灯", "吸顶灯", "筒灯", "窗帘", "摄像头", "音箱", "语音伴侣",
)


_INCLUDED_PART = re.compile(r"[（(【\[]\s*(?:含|附带|带|配有|含有|赠送)[^）)】\]]+[）)】\]]")


def _parts(text: str) -> set[str]:
    # “电机（带传动箱）”出售的是电机，不能被当作单卖的传动箱。
    title = _INCLUDED_PART.sub("", norm(text))
    return {w for w in _ACCESSORY_WORDS if w in title}


_SPEC_WORDS = (
    "零火", "单火", "贴墙", "单键", "双键", "三键", "四键", "六键", "pro", "plus", "max", "mini", "ultra",
)


def has_category_or_spec_conflict(query: str, item: Item) -> bool:
    """检查查询是否包含与候选商品正名冲突的明确品类、配件或规格词（禁止从别名补品类）。"""
    q_norm = norm(query)
    name = norm(item.get("name"))
    hay = name if terms(name) else (name + " " + norm(item.get("aliases")))
    for word in _HOST_CATEGORY_WORDS + _ACCESSORY_WORDS + _SPEC_WORDS:
        if word in q_norm and word not in hay:
            return True
    return False


def accessory_mismatch(query: str, item: Item) -> bool:
    """只有明确问到相应配件，才能把它的价格交给顾客。类别也可标明配件身份。"""
    asked = _parts(query)
    name = _parts(item.get("name", ""))
    category_name = norm(item.get("category"))
    # 门店有整机归入“数码配件”的老记录，仅在标题与完整询问明确相符时放行。
    category = _parts(category_name)
    if (category_name == "数码配件" and not name and models(query)
            and terms(query) and terms(query) == terms(item.get("name", ""))):
        category = set()
    if asked:
        return not asked.issubset(name | category)
    return bool(name or category)


def _eligible(query: str, rows: list[Item]) -> list[Item]:
    # 只有明确品名时才缩小范围。裸型号同时对应主机和配件，必须追问。
    text = norm(query)
    if not _parts(query) and not any(w in text for w in _HOST_CATEGORY_WORDS):
        return rows
    return [r for r in rows if not accessory_mismatch(query, r)]


def is_unpriced(item: Item) -> bool:
    return not bool(_PRICE.fullmatch(norm(item.get("price"))))


@dataclass(frozen=True)
class Quote:
    flag: str
    items: list[Item]
    speech: str

    @property
    def verified(self) -> bool:
        return self.flag in ("exact_model_match", "catalog_matched")

    @property
    def item(self) -> Item | None:
        return self.items[0] if self.verified else None

    @property
    def note(self) -> str:
        if self.verified:
            return "报价已回读核验。只可逐字播报 quote_text，不得改价、换单位或套用到别的商品。"
        return self.speech + " 严禁猜测价格、沿用上次报价或自行选择候选。"


def blocked(flag: str, rows: list[Item] | None = None) -> Quote:
    speech = {
        "vague_clarify": "请把包装正面靠近一点，让我看清商品名称和完整型号。",
        "ambiguous_match": "有几款相似商品，请确认具体型号、品名和规格，我再帮您查价。",
        "fallback_not_found": "没有查到对应商品，请核对型号或联系老板确认。",
        "fallback_unpriced": "这款暂时没有确切标价，请联系老板核实。",
        "quote_changed": "商品资料刚刚发生变化，需要重新核价，请稍候。",
        "stale_lookup": "本次查价已过期，请忽略本次结果，不要播报。",
    }[flag]
    # 不向模型、语音或屏幕传递待确认的价格（包括备注、卖点中的数字）。
    safe_items = [{"id": r["id"], "name": r["name"]} for r in (rows or [])[:10]]
    if flag == "ambiguous_match" and safe_items:
        # 仅在去重后有 2-4 个不含金额字样的候选品名时列出名称，方便模型对照盒子大字精准追问（绝不含价格）
        unique_names = list(
            dict.fromkeys(
                str(r["name"]).strip()
                for r in safe_items
                if str(r.get("name") or "").strip() and not _MONEY.search(str(r.get("name") or ""))
            )
        )
        if 2 <= len(unique_names) <= 4:
            names_text = "、".join(unique_names[:3])
            speech = f"查到几款相似商品（如 {names_text}），请确认是哪一款或具体型号，我再帮您查价。"
    return Quote(flag, safe_items, speech)


def verify_quote(storage: Any, query: str, candidates: list[Item], *, visual: bool = False) -> Quote:
    """独立读回 SQLite，不信任检索顺序、模型的报价或已失效的商品快照。"""
    codes = models(query)
    if len(codes) > 1:
        return blocked("ambiguous_match")
    if not candidates:
        return blocked("fallback_not_found")
    if codes and any(not model_matches(query, row) for row in candidates):
        return blocked("ambiguous_match")
    if not codes and (not visual or any(item_models(row) for row in candidates)):
        # 多词检索的 OR 召回只能用于找候选，不能把缺少关键描述的近似品拿来报价。
        required = terms(query)
        if not required:
            return blocked("vague_clarify")

        def supports(row: Item) -> bool:
            # 无型号日用品仍可通过独特的外观描述查价。有型号的商品不能靠卖点确认品类。
            keys = ("name", "aliases", "category") if item_models(row) else ("name", "aliases", "category", "highlights")
            identity = " ".join(norm(row.get(k)) for k in keys)
            return all(t in identity for t in required)

        candidates = [r for r in candidates if supports(r)]
        if not candidates:
            return blocked("fallback_not_found")
        if any(re.fullmatch(r"[a-z]|\d+", t) for t in required):
            return blocked("vague_clarify")
    eligible = _eligible(query, candidates)
    if not eligible:
        return blocked("ambiguous_match", candidates)
    candidates = eligible
    # 相同型号不同规格、同名不同价、多个可能商品，一律先澄清。
    if len(candidates) > 1:
        # 同名、同品类、同价、同库存且仅颜色不同（如语音伴侣H1 黑色/白色同价299元）允许合并直接报价。
        identities = {
            (
                norm(r["name"]),
                r["price"],
                r["stock_status"],
                _COLOR_SPEC_PREFIX.sub("", norm(r["highlights"])),
                r["category"],
            )
            for r in candidates
        }
        if len(candidates) >= 5 or len(identities) != 1:
            return blocked("ambiguous_match", candidates)
    fields = ("id", "name", "aliases", "category", "price", "stock_status", "highlights", "updated_at")
    checked = []
    for row in candidates:
        actual = storage.get_catalog_item(row["id"])
        if not actual or not actual.get("enabled") or any(actual.get(k) != row.get(k) for k in fields):
            return blocked("quote_changed")
        checked.append(actual)
    current = checked[0]
    if codes:
        # 独立重查同型号全集，避免遗漏同码异品或两次读取之间新加的冲突项。
        fresh = storage.search_catalog(query, limit=5)
        if len(fresh) >= 5 or _eligible(query, fresh) != checked or not model_matches(query, current):
            return blocked("quote_changed")
    if accessory_mismatch(query, current):
        return blocked("ambiguous_match", checked)
    if is_unpriced(current):
        return blocked("fallback_unpriced", [current])
    name, price = current["name"], current["price"].strip()
    stock = current["stock_status"]
    speech = f"「{name}」店内标价{price}，目前{stock}。"
    # 只允许结构化价格字段提供价格；不要让历史促销语覆盖当天标价。
    row = dict(current)
    for key in ("aliases", "highlights", "category"):
        if _MONEY.search(str(row.get(key) or "")):
            row[key] = ""
    return Quote("exact_model_match" if codes else "catalog_matched", [row], speech)


def checked_reply(message: str, draft: str, quote: Quote, *, visual: bool = False) -> str:
    """自由文本一旦涉及报价，从复核结果重新生成整句，不做易漏检的数字替换。"""
    if (not visual and quote.flag == "ambiguous_match" and quote.items
            and re.search(r"几种|几款|有哪些|选哪款", message)):
        names = list(dict.fromkeys(row["name"] for row in quote.items if not _MONEY.search(row["name"])))
        if names:
            return "查到的款式有" + "、".join(names) + "。请确认需要哪一款，我再核价。"
    # 营业时间和电话号码中的普通数字不表示价格。
    plain = re.sub(r"\d{1,2}[:点时]\d{0,2}|\d{7,}", "", norm(draft))
    if (_MONEY.search(norm(message)) or _MONEY.search(plain)
            or quote.flag == "quote_changed"
            or (not quote.verified and (visual or quote.items or models(message)))
            or (models(draft) and (not quote.item or models(draft) != item_models(quote.item)))):
        return quote.speech
    return draft
