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

# 明确型号词正则（如 H1/H2/V1/FP2/M200/T1/C3），命中时 OR 回退不得丢弃型号词乱匹配其他型号
_MODEL_TOKEN_RE = re.compile(r"^(?:[a-z]+\d+[a-z0-9]*|\d+[a-z]+[a-z0-9]*)$", re.IGNORECASE)

# 防止 Excel/WPS 打开 CSV 时将公式前缀当做可执行表达式
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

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

        if not self._is_memory:
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(
            self.db_path,
            check_same_thread=False,
            timeout=10.0,
        )
        self._conn.row_factory = sqlite3.Row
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

                CREATE INDEX IF NOT EXISTS idx_catalog_enabled
                    ON catalog_items(enabled);
                CREATE INDEX IF NOT EXISTS idx_sessions_started
                    ON visitor_sessions(started_at);
                CREATE INDEX IF NOT EXISTS idx_leads_created
                    ON leads(created_at);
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

        多个空格分隔的词优先按严格 AND 逻辑匹配任意字段并按名称命中优先级排序；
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
                # 若查询包含明确型号词（如 H2 / FP2 / V1 / M200），OR 回退必须至少命中其中一个型号词，
                # 防止查 "传感器 H2" 时仅凭泛词 "传感器" 误返回 "人体存在传感器 FP1"
                model_tokens = [tok for tok in tokens if _MODEL_TOKEN_RE.match(tok)]
                model_clause = ""
                model_params: list[Any] = []
                if model_tokens:
                    m_parts = [token_expr for _ in model_tokens]
                    for mtok in model_tokens:
                        mpat = f"%{mtok}%"
                        model_params.extend([mpat, mpat, mpat, mpat])
                    model_clause = f" AND ({' OR '.join(m_parts)})"

                # 强制要求至少匹配到一个有效核心词，分数必须 > 0
                rows = self._conn.execute(
                    f"""
                    SELECT *, ({score_expr}) AS _match_count
                    FROM catalog_items
                    WHERE {base_clause} AND ({' OR '.join(or_clauses)}) AND ({score_expr}) > 0{model_clause}
                    ORDER BY _match_count DESC, id ASC
                    LIMIT ?
                    """,
                    tuple(score_params + or_params + score_params + model_params + [safe_limit]),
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
