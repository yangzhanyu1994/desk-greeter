"""DeskGreeter SQLite 本地存储层。

仅使用 Python 标准库 sqlite3，默认启用 WAL 模式以降低并发读写阻塞，
包含 4 张核心表：shop_settings、catalog_items、visitor_sessions、leads。
"""

from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from greeter import quotes

DEFAULT_DB_PATH = "data/greeter.db"

# 允许更新的商品字段白名单，防止任意列名拼接
_CATALOG_EDITABLE_FIELDS = (
    "name",
    "aliases",
    "category",
    "price",
    "stock_status",
    "highlights",
    "image_path",
    "enabled",
)

_SEARCH_STOP_WORDS = frozenset({
    "aqara", "智能", "产品", "的", "多少钱", "价格", "呢", "这个", "这款", "那个", "一下", "啊", "呀", "吧"
})

# 防止 Excel/WPS 打开 CSV 时将公式前缀当做可执行表达式
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

# 追踪日志脱敏正则（手机号、邮箱、Tailnet 域名、敏感凭证）
_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")
_LONG_DIGITS_RE = re.compile(r"(?<!\d)(\d{3})\d{4,8}(\d{2,4})(?!\d)")
_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+-]{1,2})[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_TS_NET_RE = re.compile(r"https?://[A-Za-z0-9.-]+\.ts\.net\S*", re.IGNORECASE)
_BEARER_RE = re.compile(r"(?i)(bearer\s+|token[\"':=\s]+|api[_-]?key[\"':=\s]+|secret[\"':=\s]+)([A-Za-z0-9._-]{6,})")
_MASKED_TOKEN_RE = re.compile(r"<token:[^>]+>", re.IGNORECASE)
_MAX_MODEL_TRACES = 300


def mask_contact(value: str) -> str:
    """对手机号、座机号、微信号或邮箱做不可逆脱敏。"""
    text = str(value or "").strip()
    if not text:
        return ""
    masked = _PHONE_RE.sub(r"\1****\2", text)
    masked = _EMAIL_RE.sub(r"\1***@\2", masked)
    if masked == text:
        masked = _LONG_DIGITS_RE.sub(r"\1****\2", masked)
    if masked == text and len(text) >= 4:
        return text[:2] + "****" + text[-2:]
    return masked


def mask_visitor_name(value: str) -> str:
    """保留访客姓氏并脱敏其余字符，降低公开展示隐私风险。"""
    text = str(value or "").strip()
    if not text:
        return ""
    if text in ("未留名访客", "未留名"):
        return text
    if len(text) == 1:
        return text + "*"
    return text[0] + "*" * min(len(text) - 1, 2)


def sanitize_trace_text(value: Any, max_len: int = 400) -> str:
    """清理追踪日志中的手机号、邮箱、内网域名与密钥/尾号片段。"""
    text = str(value or "").strip()
    if not text:
        return ""
    text = _MASKED_TOKEN_RE.sub("<redacted>", text)
    text = _PHONE_RE.sub(r"\1****\2", text)
    text = _EMAIL_RE.sub(r"\1***@\2", text)
    text = _TS_NET_RE.sub("[tailnet-redacted]", text)
    text = _BEARER_RE.sub(r"\1<redacted>", text)
    if len(text) > max_len:
        text = text[: max_len - 3] + "..."
    return text


def _sanitize_trace_obj(obj: Any) -> Any:
    """递归脱敏结构化追踪详情字典，剔除敏感键。"""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if any(s in kl for s in ("api_key", "apikey", "token", "secret", "password", "webhook_url")):
                cleaned[str(k)] = "[redacted]"
            elif kl in ("contact", "phone", "mobile", "number"):
                cleaned[str(k)] = mask_contact(str(v or ""))
            elif kl in ("visitor_name",):
                cleaned[str(k)] = mask_visitor_name(str(v or ""))
            else:
                cleaned[str(k)] = _sanitize_trace_obj(v)
        return cleaned
    if isinstance(obj, list):
        return [_sanitize_trace_obj(x) for x in obj[:20]]
    if isinstance(obj, str):
        return sanitize_trace_text(obj, max_len=300)
    return obj

# 库存状态规范化映射（统一为中文展示值）
_STOCK_STATUS_MAP = {
    "in_stock": "在售",
    "available": "在售",
    "有货": "在售",
    "在售": "在售",
    "low_stock": "紧张",
    "low": "紧张",
    "紧张": "紧张",
    "少量": "紧张",
    "out_of_stock": "售罄",
    "sold_out": "售罄",
    "缺货": "售罄",
    "售罄": "售罄",
    "pending": "待确认",
    "待确认": "待确认",
}


def normalize_stock_status(status: str) -> str:
    """将中英文库存状态统一规范为：在售 / 紧张 / 售罄 / 待确认。"""
    cleaned = str(status or "").strip()
    if not cleaned:
        return "在售"
    return _STOCK_STATUS_MAP.get(cleaned.lower(), cleaned)


def _now_iso() -> str:
    """返回本地时间的 ISO 8601 字符串（精确到秒）。"""
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _today_str() -> str:
    """返回本地当天日期字符串 YYYY-MM-DD。"""
    return datetime.now().strftime("%Y-%m-%d")


def _serialize_setting_value(value: Any) -> str:
    """将设置值统一序列化为文本存储。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _sanitize_csv_cell(value: Any) -> str:
    """轻量级防 CSV 公式注入处理。"""
    text = "" if value is None else str(value)
    if text and text[0] in _FORMULA_PREFIXES:
        return "'" + text
    return text


def _row_to_catalog_dict(row: sqlite3.Row) -> dict[str, Any]:
    """将 catalog_items 查询行转换为标准字典。"""
    data = dict(row)
    data["enabled"] = bool(data.get("enabled", 1))
    return data


def _row_to_lead_dict(row: sqlite3.Row) -> dict[str, Any]:
    """将 leads 查询行转换为标准字典。"""
    data = dict(row)
    data["notified"] = bool(data.get("notified", 0))
    return data


class GreeterStorage:
    """DeskGreeter 本地 SQLite 数据访问封装。"""

    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH) -> None:
        self._is_memory = str(db_path) == ":memory:"
        self.db_path = ":memory:" if self._is_memory else str(Path(db_path))
        self._lock = threading.RLock()
        self.catalog_revision = 0

        if not self._is_memory:
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(
            self.db_path,
            check_same_thread=False,
            timeout=10.0,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.create_function("catalog_model", 2, quotes.catalog_model)
        self.init_db()

    def __enter__(self) -> "GreeterStorage":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """安全关闭数据库连接。"""
        with self._lock:
            self._conn.close()

    def init_db(self) -> None:
        """初始化 WAL 模式并创建 4 张业务表与常用索引。"""
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=5000;")

            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS shop_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS catalog_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    aliases TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT '',
                    price TEXT NOT NULL DEFAULT '',
                    stock_status TEXT NOT NULL DEFAULT 'in_stock',
                    highlights TEXT NOT NULL DEFAULT '',
                    image_path TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS visitor_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    trigger_type TEXT NOT NULL DEFAULT 'auto',
                    end_reason TEXT,
                    duration_sec REAL,
                    summary TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS leads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    session_id INTEGER,
                    visitor_name TEXT NOT NULL DEFAULT '',
                    contact TEXT NOT NULL DEFAULT '',
                    intent TEXT NOT NULL DEFAULT '',
                    urgency TEXT NOT NULL DEFAULT 'normal',
                    notified INTEGER NOT NULL DEFAULT 0,
                    notify_channel TEXT NOT NULL DEFAULT '',
                    FOREIGN KEY (session_id) REFERENCES visitor_sessions(id) ON DELETE SET NULL
                );

                CREATE TABLE IF NOT EXISTS model_traces (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    stage TEXT NOT NULL DEFAULT '',
                    model_name TEXT NOT NULL DEFAULT '',
                    deployment TEXT NOT NULL DEFAULT '',
                    tool_name TEXT NOT NULL DEFAULT '',
                    input_summary TEXT NOT NULL DEFAULT '',
                    decision_summary TEXT NOT NULL DEFAULT '',
                    guardrail_flag TEXT NOT NULL DEFAULT 'ok',
                    latency_ms REAL NOT NULL DEFAULT 0.0,
                    candidates_count INTEGER NOT NULL DEFAULT 0,
                    detail_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS daily_product_metrics (
                    metric_date TEXT NOT NULL,
                    metric_type TEXT NOT NULL,
                    item_key TEXT NOT NULL,
                    hit_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (metric_date, metric_type, item_key)
                );

                CREATE INDEX IF NOT EXISTS idx_catalog_enabled
                    ON catalog_items(enabled);
                CREATE INDEX IF NOT EXISTS idx_sessions_started
                    ON visitor_sessions(started_at);
                CREATE INDEX IF NOT EXISTS idx_leads_created
                    ON leads(created_at);
                CREATE INDEX IF NOT EXISTS idx_model_traces_created
                    ON model_traces(created_at);
                CREATE INDEX IF NOT EXISTS idx_product_metrics_date
                    ON daily_product_metrics(metric_date, metric_type);
                """
            )
            # 平滑迁移旧库：若 catalog_items 缺少 image_path 列则自动补齐
            cols = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(catalog_items)").fetchall()
            }
            if "image_path" not in cols:
                self._conn.execute(
                    "ALTER TABLE catalog_items ADD COLUMN image_path TEXT NOT NULL DEFAULT ''"
                )
            self._conn.commit()

    # ------------------------------------------------------------------
    # shop_settings CRUD
    # ------------------------------------------------------------------

    def get_setting(self, key: str, default: Any = None) -> Any:
        """读取单个店铺设置值。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM shop_settings WHERE key = ?",
                (str(key),),
            ).fetchone()
            return default if row is None else row["value"]

    def set_setting(self, key: str, value: Any) -> None:
        """写入或更新单个店铺设置值。"""
        now = _now_iso()
        serialized = _serialize_setting_value(value)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO shop_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (str(key), serialized, now),
            )
            self._conn.commit()

    def delete_setting(self, key: str) -> bool:
        """删除单个店铺设置，返回是否确有删除。"""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM shop_settings WHERE key = ?",
                (str(key),),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def get_all_settings(self) -> dict[str, str]:
        """读取全部店铺设置键值字典。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, value FROM shop_settings ORDER BY key ASC"
            ).fetchall()
            return {row["key"]: row["value"] for row in rows}

    def update_settings(self, settings: dict[str, Any]) -> None:
        """批量写入或更新店铺设置。"""
        if not settings:
            return
        now = _now_iso()
        payload = [
            (str(key), _serialize_setting_value(value), now)
            for key, value in settings.items()
        ]
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO shop_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                payload,
            )
            self._conn.commit()

    # ------------------------------------------------------------------
    # catalog_items CRUD & 检索
    # ------------------------------------------------------------------

    def add_catalog_item(
        self,
        name: str,
        aliases: str = "",
        category: str = "",
        price: str = "",
        stock_status: str = "在售",
        highlights: str = "",
        enabled: bool = True,
        image_path: str = "",
    ) -> dict[str, Any]:
        """新增一条商品/服务记录并返回完整字典。"""
        clean_name = str(name).strip()
        if not clean_name:
            raise ValueError("商品名称不能为空")
        now = _now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO catalog_items
                    (name, aliases, category, price, stock_status, highlights, image_path, enabled, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_name,
                    str(aliases or "").strip(),
                    str(category or "").strip(),
                    str(price or "").strip(),
                    normalize_stock_status(stock_status),
                    str(highlights or "").strip(),
                    str(image_path or "").strip(),
                    1 if enabled else 0,
                    now,
                ),
            )
            self._conn.commit()
            self.catalog_revision += 1
            row = self._conn.execute(
                "SELECT * FROM catalog_items WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
            return _row_to_catalog_dict(row)

    def get_catalog_item(self, item_id: int) -> dict[str, Any] | None:
        """按 ID 查询单条商品记录。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM catalog_items WHERE id = ?",
                (int(item_id),),
            ).fetchone()
            return None if row is None else _row_to_catalog_dict(row)

    def update_catalog_item(self, item_id: int, **fields: Any) -> dict[str, Any] | None:
        """按 ID 更新指定商品字段，不存在时返回 None。"""
        updates: list[str] = []
        values: list[Any] = []
        for field in _CATALOG_EDITABLE_FIELDS:
            if field in fields:
                updates.append(f"{field} = ?")
                val = fields[field]
                if field == "enabled":
                    values.append(1 if val else 0)
                elif field == "stock_status":
                    values.append(normalize_stock_status(val))
                else:
                    values.append(str(val or "").strip())

        if not updates:
            return self.get_catalog_item(item_id)

        updates.append("updated_at = ?")
        values.append(_now_iso())
        values.append(int(item_id))

        with self._lock:
            cur = self._conn.execute(
                f"UPDATE catalog_items SET {', '.join(updates)} WHERE id = ?",
                tuple(values),
            )
            self._conn.commit()
            self.catalog_revision += 1
            if cur.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM catalog_items WHERE id = ?",
                (int(item_id),),
            ).fetchone()
            return _row_to_catalog_dict(row)

    def delete_catalog_item(self, item_id: int) -> bool:
        """删除指定 ID 的商品记录。"""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM catalog_items WHERE id = ?",
                (int(item_id),),
            )
            self._conn.commit()
            self.catalog_revision += 1
            return cur.rowcount > 0

    def list_catalog_items(
        self,
        enabled_only: bool = False,
        category: str | None = None,
    ) -> list[dict[str, Any]]:
        """列出商品记录，可选仅返回启用项或按分类筛选。"""
        clauses: list[str] = []
        params: list[Any] = []
        if enabled_only:
            clauses.append("enabled = 1")
        if category:
            clauses.append("category = ?")
            params.append(category.strip())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM catalog_items {where_sql} ORDER BY id ASC",
                tuple(params),
            ).fetchall()
            return [_row_to_catalog_dict(r) for r in rows]

    def replace_catalog_items(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """事务性替换全部商品列表（用于行业预设一键导入）。"""
        now = _now_iso()
        with self._lock:
            self._conn.execute("DELETE FROM catalog_items")
            for item in items:
                clean_name = str(item.get("name", "")).strip()
                if not clean_name:
                    continue
                self._conn.execute(
                    """
                    INSERT INTO catalog_items
                        (name, aliases, category, price, stock_status, highlights, image_path, enabled, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_name,
                        str(item.get("aliases", "") or "").strip(),
                        str(item.get("category", "") or "").strip(),
                        str(item.get("price", "") or "").strip(),
                        normalize_stock_status(item.get("stock_status", "在售")),
                        str(item.get("highlights", "") or "").strip(),
                        str(item.get("image_path", "") or "").strip(),
                        1 if item.get("enabled", True) else 0,
                        now,
                    ),
                )
            self._conn.commit()
            self.catalog_revision += 1
            rows = self._conn.execute(
                "SELECT * FROM catalog_items ORDER BY id ASC"
            ).fetchall()
            return [_row_to_catalog_dict(r) for r in rows]

    def search_catalog(
        self,
        query: str,
        enabled_only: bool = True,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """按关键词检索商品（匹配 name / aliases / category / highlights）。

        有型号时只按完整型号、品名和规格匹配，不使用模糊回退。
        无型号时多个空格分隔的词优先按严格 AND 逻辑匹配任意字段并按名称命中优先级排序；
        若 AND 结果为空且存在多个关键词，自动回退为 OR 命中（仅返回库内真实记录），
        按命中关键词数降序、更新时间降序排序。
        """
        safe_limit = max(1, min(int(limit), 100))
        cleaned = (query or "").strip()
        base_clause = "enabled = 1" if enabled_only else "1 = 1"

        with self._lock:
            if not cleaned:
                rows = self._conn.execute(
                    f"SELECT * FROM catalog_items WHERE {base_clause} ORDER BY id ASC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
                return [_row_to_catalog_dict(r) for r in rows]

            codes = quotes.models(cleaned)
            if codes:
                if len(codes) != 1:
                    return []
                # 先过滤后截断。相似前缀、说明文字和 SQL 通配符都不能放宽型号。
                rows = self._conn.execute(
                    f"SELECT * FROM catalog_items WHERE {base_clause} "
                    "AND catalog_model(name, aliases) = ? ORDER BY id ASC",
                    (next(iter(codes)),),
                )
                hits = []
                for row in rows:
                    item = _row_to_catalog_dict(row)
                    if quotes.model_matches(cleaned, item):
                        hits.append(item)
                        if len(hits) >= safe_limit:
                            break
                return hits

            seen_tokens: set[str] = set()
            tokens: list[str] = []
            for tok in cleaned.split():
                low = tok.lower()
                # 过滤超高频品牌词与语气词，防止 OR 回退时误匹配全库
                if low in _SEARCH_STOP_WORDS:
                    continue
                if low and low not in seen_tokens:
                    seen_tokens.add(low)
                    tokens.append(low)

            if not tokens:
                return []

            token_expr = (
                "(LOWER(name) LIKE ? OR LOWER(aliases) LIKE ? "
                "OR LOWER(category) LIKE ? OR LOWER(highlights) LIKE ?)"
            )
            and_clauses = [base_clause]
            and_params: list[Any] = []
            for tok in tokens:
                pattern = f"%{tok}%"
                and_clauses.append(token_expr)
                and_params.extend([pattern, pattern, pattern, pattern])

            full_pattern = f"%{cleaned.lower()}%"
            order_params = [cleaned.lower(), full_pattern, full_pattern, safe_limit]
            rows = self._conn.execute(
                f"""
                SELECT * FROM catalog_items
                WHERE {' AND '.join(and_clauses)}
                ORDER BY
                    CASE
                        WHEN LOWER(name) = ? THEN 0
                        WHEN LOWER(name) LIKE ? THEN 1
                        WHEN LOWER(aliases) LIKE ? THEN 2
                        ELSE 3
                    END,
                    id ASC
                LIMIT ?
                """,
                tuple(and_params + order_params),
            ).fetchall()

            # 多关键词 AND 无命中时回退 OR，按名称/别名加权与命中词数排序（避免最新修改项凭泛词霸榜）
            if not rows and len(tokens) > 1:
                or_clauses: list[str] = []
                or_params: list[Any] = []
                score_parts: list[str] = []
                score_params: list[Any] = []
                for tok in tokens:
                    pattern = f"%{tok}%"
                    or_clauses.append(token_expr)
                    or_params.extend([pattern, pattern, pattern, pattern])
                    score_parts.append(
                        "(CASE WHEN LOWER(name) LIKE ? THEN 3 "
                        "WHEN LOWER(aliases) LIKE ? THEN 2 "
                        "WHEN LOWER(category) LIKE ? OR LOWER(highlights) LIKE ? THEN 1 ELSE 0 END)"
                    )
                    score_params.extend([pattern, pattern, pattern, pattern])

                score_expr = " + ".join(score_parts)
                # 强制要求至少匹配到一个有效核心词，分数必须 > 0
                rows = self._conn.execute(
                    f"""
                    SELECT *, ({score_expr}) AS _match_count
                    FROM catalog_items
                    WHERE {base_clause} AND ({' OR '.join(or_clauses)}) AND ({score_expr}) > 0
                    ORDER BY _match_count DESC, id ASC
                    LIMIT ?
                    """,
                    tuple(score_params + or_params + score_params + [safe_limit]),
                ).fetchall()
                results: list[dict[str, Any]] = []
                for r in rows:
                    item = _row_to_catalog_dict(r)
                    item.pop("_match_count", None)
                    results.append(item)
                return results

            return [_row_to_catalog_dict(r) for r in rows]

    # ------------------------------------------------------------------
    # visitor_sessions CRUD
    # ------------------------------------------------------------------

    def create_session(
        self,
        trigger_type: str = "auto",
        started_at: str | None = None,
    ) -> dict[str, Any]:
        """创建一条访客会话记录。"""
        ts = started_at or _now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO visitor_sessions (started_at, trigger_type, summary)
                VALUES (?, ?, '')
                """,
                (ts, str(trigger_type or "auto").strip()),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM visitor_sessions WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
            return dict(row)

    def end_session(
        self,
        session_id: int,
        end_reason: str = "completed",
        summary: str = "",
        duration_sec: float | None = None,
        ended_at: str | None = None,
    ) -> dict[str, Any] | None:
        """结束指定访客会话并记录时长与摘要。"""
        ts = ended_at or _now_iso()
        with self._lock:
            existing = self._conn.execute(
                "SELECT started_at FROM visitor_sessions WHERE id = ?",
                (int(session_id),),
            ).fetchone()
            if existing is None:
                return None

            calc_duration = duration_sec
            if calc_duration is None:
                try:
                    start_dt = datetime.fromisoformat(existing["started_at"])
                    end_dt = datetime.fromisoformat(ts)
                    calc_duration = max(0.0, round((end_dt - start_dt).total_seconds(), 2))
                except ValueError:
                    calc_duration = 0.0

            self._conn.execute(
                """
                UPDATE visitor_sessions
                SET ended_at = ?, end_reason = ?, duration_sec = ?, summary = ?
                WHERE id = ?
                """,
                (
                    ts,
                    str(end_reason or "completed").strip(),
                    float(calc_duration),
                    str(summary or "").strip(),
                    int(session_id),
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM visitor_sessions WHERE id = ?",
                (int(session_id),),
            ).fetchone()
            return dict(row)

    def get_session(self, session_id: int) -> dict[str, Any] | None:
        """按 ID 查询单条会话。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM visitor_sessions WHERE id = ?",
                (int(session_id),),
            ).fetchone()
            return None if row is None else dict(row)

    def list_recent_sessions(self, limit: int = 20) -> list[dict[str, Any]]:
        """按时间倒序返回最近的访客会话记录。"""
        safe_limit = max(1, min(int(limit), 500))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM visitor_sessions ORDER BY id DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # leads CRUD
    # ------------------------------------------------------------------

    def add_lead(
        self,
        visitor_name: str = "",
        contact: str = "",
        intent: str = "",
        urgency: str = "normal",
        session_id: int | None = None,
        notified: bool = False,
        notify_channel: str = "",
        created_at: str | None = None,
    ) -> dict[str, Any]:
        """写入一条访客留资记录。"""
        ts = created_at or _now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO leads
                    (created_at, session_id, visitor_name, contact, intent, urgency, notified, notify_channel)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    int(session_id) if session_id is not None else None,
                    str(visitor_name or "").strip(),
                    str(contact or "").strip(),
                    str(intent or "").strip(),
                    str(urgency or "normal").strip(),
                    1 if notified else 0,
                    str(notify_channel or "").strip(),
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM leads WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
            return _row_to_lead_dict(row)

    def save_visit_lead(self, session_id: int | None, visitor_name: str, contact: str,
                        intent: str, urgency: str) -> tuple[dict[str, Any], bool]:
        """同一接待中完全相同的留资只写一次，不合并不同诉求或不同访客。"""
        with self._lock:
            if session_id is not None:
                row = self._conn.execute(
                    """SELECT * FROM leads WHERE session_id = ? AND visitor_name = ?
                       AND contact = ? AND intent = ? AND urgency = ? ORDER BY id DESC LIMIT 1""",
                    (session_id, visitor_name, contact, intent, urgency),
                ).fetchone()
                if row is not None:
                    return _row_to_lead_dict(row), False
            return self.add_lead(visitor_name, contact, intent, urgency, session_id), True

    def update_lead_notification(
        self,
        lead_id: int,
        notified: bool,
        notify_channel: str = "",
    ) -> dict[str, Any] | None:
        """更新留资记录的老板通知状态。"""
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE leads
                SET notified = ?, notify_channel = ?
                WHERE id = ?
                """,
                (1 if notified else 0, str(notify_channel or "").strip(), int(lead_id)),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM leads WHERE id = ?",
                (int(lead_id),),
            ).fetchone()
            return _row_to_lead_dict(row)

    def get_lead(self, lead_id: int) -> dict[str, Any] | None:
        """按 ID 查询单条留资记录。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM leads WHERE id = ?",
                (int(lead_id),),
            ).fetchone()
            return None if row is None else _row_to_lead_dict(row)

    def list_recent_leads(self, limit: int = 50) -> list[dict[str, Any]]:
        """按时间倒序返回最近的留资记录。"""
        safe_limit = max(1, min(int(limit), 1000))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM leads ORDER BY id DESC LIMIT ?",
                (safe_limit,),
            ).fetchall()
            return [_row_to_lead_dict(r) for r in rows]

    def list_leads_by_date(self, date_str: str) -> list[dict[str, Any]]:
        """按营业日全量返回当日留资记录（无 100 条截断，供晚间留资盘点使用）。"""
        prefix = f"{str(date_str or '').strip()}%"
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM leads WHERE created_at LIKE ? ORDER BY id DESC",
                (prefix,),
            ).fetchall()
            return [_row_to_lead_dict(r) for r in rows]

    def list_leads_between(self, start_date: str, end_date: str) -> list[dict[str, Any]]:
        """按日期闭区间 [start_date, end_date]（YYYY-MM-DD）全量返回留资记录。"""
        s = str(start_date or "").strip()
        e = str(end_date or "").strip()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM leads
                WHERE substr(created_at, 1, 10) >= ? AND substr(created_at, 1, 10) <= ?
                ORDER BY id DESC
                """,
                (s, e),
            ).fetchall()
            return [_row_to_lead_dict(r) for r in rows]

    def get_period_stats(self, start_date: str, end_date: str) -> dict[str, Any]:
        """按日期闭区间汇总接待人次、平均时长与留资数（支撑日/周/月报表）。"""
        s = str(start_date or "").strip()
        e = str(end_date or "").strip()
        with self._lock:
            s_row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt, COALESCE(AVG(duration_sec), 0.0) AS avg_dur
                FROM visitor_sessions
                WHERE substr(started_at, 1, 10) >= ? AND substr(started_at, 1, 10) <= ?
                """,
                (s, e),
            ).fetchone()
            l_row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS cnt,
                    COALESCE(SUM(l.notified = 1), 0) AS notified_cnt,
                    COUNT(DISTINCT v.id) AS converted,
                    COUNT(*) - COUNT(v.id) AS unattributed
                FROM leads AS l
                LEFT JOIN visitor_sessions AS v
                    ON v.id = l.session_id AND substr(v.started_at, 1, 10) BETWEEN ? AND ?
                WHERE substr(l.created_at, 1, 10) BETWEEN ? AND ?
                """,
                (s, e, s, e),
            ).fetchone()
            return {
                "start_date": s,
                "end_date": e,
                "sessions_count": int(s_row["cnt"]),
                "avg_duration_sec": round(float(s_row["avg_dur"]), 1),
                "leads_count": int(l_row["cnt"]),
                "leads_notified": int(l_row["notified_cnt"]),
                "converted_sessions": int(l_row["converted"]),
                "unattributed_leads": int(l_row["unattributed"]),
            }

    def record_product_metric(
        self,
        metric_type: str,
        item_key: str,
        date_str: str | None = None,
        increment: int = 1,
    ) -> None:
        """持久化累加当日兴趣商品（hot）或未命中缺口词（missing），不受 300 条 trace 滚动清理影响。"""
        mtype = str(metric_type or "").strip().lower()
        key = sanitize_trace_text(item_key, 60)
        if mtype not in ("hot", "missing") or not key:
            return
        day = str(date_str or _today_str()).strip()[:10]
        inc = max(1, int(increment))
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO daily_product_metrics (metric_date, metric_type, item_key, hit_count)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(metric_date, metric_type, item_key)
                DO UPDATE SET hit_count = hit_count + excluded.hit_count
                """,
                (day, mtype, key, inc),
            )
            self._conn.commit()

    def get_product_metrics(
        self,
        start_date: str,
        end_date: str,
        metric_type: str,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """按日期闭区间聚合兴趣商品或未命中缺口词 Top N。"""
        s = str(start_date or "").strip()
        e = str(end_date or "").strip()
        mtype = str(metric_type or "").strip().lower()
        safe_limit = max(1, min(int(limit), 50))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT item_key, SUM(hit_count) AS total_hits
                FROM daily_product_metrics
                WHERE metric_date >= ? AND metric_date <= ? AND metric_type = ?
                GROUP BY item_key
                ORDER BY total_hits DESC, item_key ASC
                LIMIT ?
                """,
                (s, e, mtype, safe_limit),
            ).fetchall()
            return [{"key": str(r["item_key"]), "count": int(r["total_hits"])} for r in rows]

    def delete_lead(self, lead_id: int) -> bool:
        """删除指定 ID 的留资记录。"""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM leads WHERE id = ?",
                (int(lead_id),),
            )
            self._conn.commit()
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # 统计概览 & CSV 导出
    # ------------------------------------------------------------------

    def get_today_stats(self, date_str: str | None = None) -> dict[str, Any]:
        """汇总指定日期（默认今天）的客流、留资与商品概览统计。"""
        target_date = (date_str or _today_str()).strip()
        prefix = f"{target_date}%"
        with self._lock:
            session_row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS cnt,
                    COALESCE(AVG(duration_sec), 0.0) AS avg_dur
                FROM visitor_sessions
                WHERE started_at LIKE ?
                """,
                (prefix,),
            ).fetchone()

            trigger_rows = self._conn.execute(
                """
                SELECT trigger_type, COUNT(*) AS cnt
                FROM visitor_sessions
                WHERE started_at LIKE ?
                GROUP BY trigger_type
                """,
                (prefix,),
            ).fetchall()

            lead_row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS cnt,
                    COALESCE(SUM(CASE WHEN notified = 1 THEN 1 ELSE 0 END), 0) AS notified_cnt
                FROM leads
                WHERE created_at LIKE ?
                """,
                (prefix,),
            ).fetchone()

            catalog_row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    COALESCE(SUM(CASE WHEN enabled = 1 THEN 1 ELSE 0 END), 0) AS enabled_cnt
                FROM catalog_items
                """
            ).fetchone()

            return {
                "date": target_date,
                "sessions_count": int(session_row["cnt"]),
                "avg_duration_sec": round(float(session_row["avg_dur"] or 0.0), 1),
                "leads_count": int(lead_row["cnt"]),
                "notified_leads_count": int(lead_row["notified_cnt"]),
                "catalog_total": int(catalog_row["total"]),
                "catalog_enabled": int(catalog_row["enabled_cnt"]),
                "trigger_breakdown": {
                    row["trigger_type"]: int(row["cnt"]) for row in trigger_rows
                },
            }

    def export_leads_csv(
        self,
        output_path: str | Path | None = None,
        limit: int | None = None,
    ) -> str:
        """导出留资记录为带 UTF-8 BOM 的 CSV 文本（可选同时写入文件）。"""
        with self._lock:
            if limit is not None:
                safe_limit = max(1, int(limit))
                rows = self._conn.execute(
                    "SELECT * FROM leads ORDER BY id DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM leads ORDER BY id DESC"
                ).fetchall()

        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\r\n")
        writer.writerow(
            [
                "ID",
                "创建时间",
                "会话ID",
                "访客姓名",
                "联系方式",
                "咨询意向",
                "紧急程度",
                "已通知",
                "通知渠道",
            ]
        )
        for row in rows:
            writer.writerow(
                [
                    row["id"],
                    _sanitize_csv_cell(row["created_at"]),
                    "" if row["session_id"] is None else row["session_id"],
                    _sanitize_csv_cell(row["visitor_name"]),
                    _sanitize_csv_cell(row["contact"]),
                    _sanitize_csv_cell(row["intent"]),
                    _sanitize_csv_cell(row["urgency"]),
                    "是" if row["notified"] else "否",
                    _sanitize_csv_cell(row["notify_channel"]),
                ]
            )

        # 显式前置 UTF-8 BOM，方便 Excel 直接识别中文编码
        csv_text = "\ufeff" + buf.getvalue()
        if output_path is not None:
            dest = Path(output_path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(csv_text, encoding="utf-8")
        return csv_text

    # ------------------------------------------------------------------
    # 模型决策与工具调用追踪（脱敏持久化 + JSON/Markdown 证据导出）
    # ------------------------------------------------------------------

    def add_model_trace(
        self,
        *,
        stage: str,
        model_name: str,
        deployment: str,
        tool_name: str,
        input_summary: str = "",
        decision_summary: str = "",
        guardrail_flag: str = "ok",
        latency_ms: float = 0.0,
        candidates_count: int = 0,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """写入一条自动脱敏的模型调用与工具决策追踪记录，并滚动保留最近 300 条。"""
        now = _now_iso()
        safe_detail = _sanitize_trace_obj(detail or {})
        detail_json = json.dumps(safe_detail, ensure_ascii=False)
        safe_latency = round(max(0.0, float(latency_ms or 0.0)), 2)
        safe_candidates = max(0, int(candidates_count or 0))
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO model_traces
                    (created_at, stage, model_name, deployment, tool_name,
                     input_summary, decision_summary, guardrail_flag,
                     latency_ms, candidates_count, detail_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    sanitize_trace_text(stage, 48),
                    sanitize_trace_text(model_name, 80),
                    sanitize_trace_text(deployment, 120),
                    sanitize_trace_text(tool_name, 64),
                    sanitize_trace_text(input_summary, 320),
                    sanitize_trace_text(decision_summary, 400),
                    sanitize_trace_text(guardrail_flag or "ok", 48),
                    safe_latency,
                    safe_candidates,
                    detail_json,
                ),
            )
            # 防止嵌入式板端长期运行撑大数据库，仅保留最近 N 条
            self._conn.execute(
                """
                DELETE FROM model_traces
                WHERE id NOT IN (
                    SELECT id FROM model_traces ORDER BY id DESC LIMIT ?
                )
                """,
                (_MAX_MODEL_TRACES,),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM model_traces WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
            return self._row_to_trace_dict(row)

    @staticmethod
    def _row_to_trace_dict(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        try:
            raw_detail = json.loads(data.get("detail_json") or "{}")
        except Exception:
            raw_detail = {}
        # 历史已入库记录在读取/导出时同样做二次脱敏，防止旧格式尾号残留
        data["input_summary"] = sanitize_trace_text(data.get("input_summary"), 320)
        data["decision_summary"] = sanitize_trace_text(data.get("decision_summary"), 400)
        data["detail"] = _sanitize_trace_obj(raw_detail)
        data.pop("detail_json", None)
        return data

    def list_model_traces(
        self,
        limit: int = 50,
        model_filter: str = "",
        stage_filter: str = "",
    ) -> list[dict[str, Any]]:
        """按时间倒序返回最近脱敏模型决策追踪记录。"""
        safe_limit = max(1, min(int(limit), _MAX_MODEL_TRACES))
        clauses: list[str] = []
        params: list[Any] = []
        if model_filter.strip():
            clauses.append("model_name LIKE ?")
            params.append(f"%{model_filter.strip()}%")
        if stage_filter.strip():
            clauses.append("stage = ?")
            params.append(stage_filter.strip())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(safe_limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM model_traces {where_sql} ORDER BY id DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [self._row_to_trace_dict(r) for r in rows]

    def get_model_trace_summary(self, limit: int = 200) -> dict[str, Any]:
        """汇总最近追踪中的模型分布、检索耗时与防胡报价/外呼统计。"""
        traces = self.list_model_traces(limit=limit)
        by_model: dict[str, int] = {}
        by_flag: dict[str, int] = {}
        lookup_latencies: list[float] = []
        minicpm_decisions = 0
        fallback_guards = 0
        lead_calls = 0

        for tr in traces:
            m = str(tr.get("model_name") or "unknown")
            by_model[m] = by_model.get(m, 0) + 1
            flag = str(tr.get("guardrail_flag") or "ok")
            by_flag[flag] = by_flag.get(flag, 0) + 1
            if "minicpm" in m.lower():
                minicpm_decisions += 1
            if flag in ("fallback_unpriced", "fallback_not_found", "vague_clarify", "ambiguous_match", "quote_changed", "guard_blocked"):
                fallback_guards += 1
            if str(tr.get("tool_name") or "") in ("save_lead", "notify_owner"):
                lead_calls += 1
            if str(tr.get("tool_name") or "") == "lookup_catalog" and float(tr.get("latency_ms") or 0) > 0:
                lookup_latencies.append(float(tr["latency_ms"]))

        avg_lookup_ms = round(sum(lookup_latencies) / len(lookup_latencies), 2) if lookup_latencies else 0.0
        return {
            "total_traces": len(traces),
            "minicpm_decisions": minicpm_decisions,
            "fallback_guards": fallback_guards,
            "lead_notify_calls": lead_calls,
            "avg_lookup_ms": avg_lookup_ms,
            "by_model": by_model,
            "by_guardrail_flag": by_flag,
        }

    def export_model_traces_json(self, limit: int = 100) -> str:
        """导出带实际覆盖范围与模型分工边界说明的结构化脱敏 JSON 证据。"""
        traces = self.list_model_traces(limit=limit)
        summary = self.get_model_trace_summary(limit=limit)
        covered_models = sorted(summary.get("by_model", {}).keys())
        covered_tools = sorted({str(tr.get("tool_name") or "") for tr in traces if tr.get("tool_name")})
        all_roles = [
            {
                "model": "MiniCPM-o-5.0",
                "deployment": "松果 CAM o5-harness-rs -> 面壁云端全双工",
                "role": "核心多模态理解、商品实物辨识、工具选择（lookup_catalog/get_shop_info/save_lead 联动 AgentHand 外呼/notify_owner/end_session）与防胡报价兜底决策",
            },
            {
                "model": "MiniCPM-V-4.7-35B-A3B",
                "deployment": "面壁 MAP API",
                "role": "无文字新品拍照建档外观提取、纸质价目表 OCR 批量入库与视觉检索",
            },
            {
                "model": "MiniCPM5-15B-A2.5B",
                "deployment": "面壁 MAP API",
                "role": "管理台模拟接待员对话、多款式列举与相似型号歧义追问",
            },
            {
                "model": "YOLO11n",
                "deployment": "松果 CAM 端侧 NPU（离线）",
                "role": "仅作低功耗待机近距人形守门，不参与对话与商品决策",
            },
            {
                "model": "VoxCPM2",
                "deployment": "面壁 MAP API -> 本地 WAV 缓存",
                "role": "仅作迎宾语与模拟接待的语音合成（TTS）通道，不参与决策",
            },
        ]
        for role_item in all_roles:
            role_item["observed_in_this_export"] = role_item["model"] in covered_models
        payload = {
            "exported_at": _now_iso(),
            "privacy_notice": "手机号、邮箱、访客姓名、内网域名及通知目标/密钥已自动脱敏为掩码或 <redacted>。",
            "scope_note": "本导出仅证明 covered_models 与 covered_tools 中实际出现的调用轨迹；未标记 observed_in_this_export 的系统配套模型需结合独立建库/模拟测试材料复核。",
            "covered_models": covered_models,
            "covered_tools": covered_tools,
            "model_architecture_roles": all_roles,
            "summary": summary,
            "traces": traces,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    def export_model_traces_markdown(self, limit: int = 100) -> str:
        """导出可直接贴入投稿说明的脱敏 Markdown 证据报告。"""
        traces = self.list_model_traces(limit=limit)
        summary = self.get_model_trace_summary(limit=limit)
        covered_models = sorted(summary.get("by_model", {}).keys())
        covered_tools = sorted({str(tr.get("tool_name") or "") for tr in traces if tr.get("tool_name")})
        covered_models_text = "、".join(f"`{m}`" for m in covered_models) if covered_models else "无"
        covered_tools_text = "、".join(f"`{t}`" for t in covered_tools) if covered_tools else "无"

        def _obs(name: str) -> str:
            return "本次导出已实测覆盖" if name in covered_models else "本次导出未触发（系统配套链路）"

        lines = [
            "# DeskGreeter 模型决策与工具调用追踪证据（已脱敏）",
            "",
            f"- 导出时间：`{_now_iso()}`",
            f"- 追踪条数：`{summary['total_traces']}`（其中 MiniCPM 理解/决策调用 `{summary['minicpm_decisions']}` 次，防胡报价/转人工兜底 `{summary['fallback_guards']}` 次，留资/通知触发 `{summary['lead_notify_calls']}` 次，本地商品库平均检索耗时 `{summary['avg_lookup_ms']} ms`）",
            f"- 本次导出实际覆盖模型：{covered_models_text}",
            f"- 本次导出实际覆盖工具/阶段：{covered_tools_text}",
            "- 口径说明：本文件仅代表本次导出时间窗内的真实调用记录；`save_lead` 内部自动联动 AgentHand 外呼通知，未在本次出现的模型/工具属配套链路，请勿跨文件表述为单份全覆盖。",
            "- 隐私说明：访客姓名、联系方式、凭证、通知目标与内网域名已自动脱敏为掩码或 `<redacted>`，仅用于评审复核。",
            "",
            "## 模型职责与部署边界",
            "",
            "| 模型 | 部署位置 | 职责边界 | 本次导出状态 |",
            "| --- | --- | --- | --- |",
            f"| `MiniCPM-o-5.0` | 松果 CAM `o5-harness-rs` -> 面壁云端全双工 | 核心智能：实时视听理解、举物识别、自主 Function Call 与未定价转人工兜底 | {_obs('MiniCPM-o-5.0')} |",
            f"| `MiniCPM-V-4.7-35B-A3B` | 面壁 MAP API | 核心视觉建库：无文字新品拍照外观抽取与纸质价目表 OCR 建库 | {_obs('MiniCPM-V-4.7-35B-A3B')} |",
            f"| `MiniCPM5-15B-A2.5B` | 面壁 MAP API | 模拟接待对话：相似型号歧义追问与多款式准确列举 | {_obs('MiniCPM5-15B-A2.5B')} |",
            f"| `YOLO11n` | 松果 CAM 端侧 NPU（离线） | 仅作待机近距人形守门，不参与商品与报价决策 | {_obs('YOLO11n')} |",
            f"| `VoxCPM2` | 面壁 MAP API -> 本地 WAV 缓存 | 仅作迎宾与模拟回复的语音合成通道，不参与决策 | {_obs('VoxCPM2')} |",
            "",
            "## 最近调用轨迹（时间倒序）",
            "",
            "| 时间 | 模型 | 部署位置 | 工具/阶段 | 脱敏入参 | 决策与兜底结果 | 标记 | 耗时(ms) |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        if not traces:
            lines.append("| - | - | - | - | - | 暂无记录（执行一次问价、留资或拍照上新后自动生成） | - | - |")
        else:
            for tr in traces:
                def _esc(val: Any) -> str:
                    return str(val or "").replace("|", "\\|").replace("\n", " ")

                lines.append(
                    f"| {_esc(tr.get('created_at'))} "
                    f"| `{_esc(tr.get('model_name'))}` "
                    f"| {_esc(tr.get('deployment'))} "
                    f"| `{_esc(tr.get('tool_name'))}` "
                    f"| {_esc(tr.get('input_summary'))} "
                    f"| {_esc(tr.get('decision_summary'))} "
                    f"| `{_esc(tr.get('guardrail_flag'))}` "
                    f"| {tr.get('latency_ms', 0)} |"
                )
        lines.append("")
        return "\n".join(lines)
