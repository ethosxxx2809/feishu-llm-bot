# -*- coding: utf-8 -*-
"""会话级设置的持久化（SQLite）。

只存"每个会话选了哪个模型、联网开没开"，不碰 bot.py 的内存历史。
数据库放在 data/state.db，已由 .gitignore 的 data/ 规则排除。
"""

import logging
import os
import sqlite3
import threading
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_DIR = os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(DB_DIR, "state.db")

log = logging.getLogger("feiyu.store")

_LOCK = threading.Lock()
_READY = False
# 进程内缓存：卡片回调里会连着调好几次 get，命中缓存后从 ~27ms 降到 ~0ms
_CACHE: dict = {}


_CONN = None


def _connect() -> sqlite3.Connection:
    """单连接复用：每次新建要 30ms（某些环境是 FUSE 挂载），一个请求要查三次就是 90ms。"""
    global _READY, _CONN
    if _CONN is not None:
        if not _READY:
            _CONN.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    chat_id    TEXT PRIMARY KEY,
                    model      TEXT,
                    search     INTEGER NOT NULL DEFAULT 0,
                    mode       TEXT,
                    style      TEXT,
                    updated_at TEXT
                )
                """
            )
            try:
                _CONN.execute("ALTER TABLE settings ADD COLUMN mode TEXT")
            except Exception as exc:  # 列已存在是正常的，但要留下痕迹
                log.debug("mode 列已存在或加不上: %s", exc)
            try:
                _CONN.execute("ALTER TABLE settings ADD COLUMN draw TEXT")
            except Exception as exc:
                log.debug("draw 列已存在或加不上: %s", exc)
            try:
                _CONN.execute("ALTER TABLE settings ADD COLUMN style TEXT")
            except Exception as exc:
                log.debug("style 列已存在或加不上: %s", exc)
            _CONN.commit()
            _READY = True
        return _CONN
    os.makedirs(DB_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=5)
    _CONN = conn
    if not _READY:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                chat_id    TEXT PRIMARY KEY,
                model      TEXT,
                search     INTEGER NOT NULL DEFAULT 0,
                mode       TEXT,
                updated_at TEXT
            )
            """
        )
        try:
            conn.execute("ALTER TABLE settings ADD COLUMN mode TEXT")
        except Exception as exc:
            log.debug("mode 列已存在或加不上: %s", exc)
        try:
            conn.execute("ALTER TABLE settings ADD COLUMN draw TEXT")
        except Exception as exc:
            log.debug("draw 列已存在或加不上: %s", exc)
        try:
            conn.execute("ALTER TABLE settings ADD COLUMN style TEXT")
        except Exception as exc:
            log.debug("style 列已存在或加不上: %s", exc)
        conn.commit()
        _READY = True
    return conn


def get(chat_id: str) -> dict:
    """返回 {'model': str|None, 'search': bool}。没有记录时返回空设置。"""
    hit = _CACHE.get(chat_id)
    if hit is not None:
        return dict(hit)
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT model, search, mode, draw, style FROM settings WHERE chat_id = ?", (chat_id,)
            ).fetchone()
        finally:
            pass  # 连接复用，不关
    if not row:
        _CACHE[chat_id] = {"model": None, "search": False, "mode": "normal", "draw": None, "style": None}
    else:
        _CACHE[chat_id] = {
            "model": row[0],
            "search": bool(row[1]),
            "mode": row[2] or "normal",
            "draw": row[3],
            "style": row[4] if len(row) > 4 else None,
        }
    return dict(_CACHE[chat_id])


def _upsert(chat_id: str, **fields) -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    current = get(chat_id)
    model = fields.get("model", current["model"])
    search = fields.get("search", current["search"])
    mode = fields.get("mode", current.get("mode") or "normal")
    draw = fields.get("draw", current.get("draw"))
    style = fields.get("style", current.get("style"))
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                """
                INSERT INTO settings (chat_id, model, search, mode, draw, style, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    model = excluded.model,
                    search = excluded.search,
                    mode = excluded.mode,
                    draw = excluded.draw,
                    style = excluded.style,
                    updated_at = excluded.updated_at
                """,
                (chat_id, model, 1 if search else 0, mode, draw, style, now),
            )
            conn.commit()
        finally:
            pass  # 连接复用，不关
    _CACHE[chat_id] = {"model": model, "search": bool(search), "mode": mode, "draw": draw, "style": style}


def set_draw(chat_id: str, provider: str) -> None:
    """画图默认通道：modelscope（免费）/ zhipu4（快档）/ 空=自动。"""
    _upsert(chat_id, draw=provider or None)


def set_model(chat_id: str, model_id: str) -> None:
    _upsert(chat_id, model=model_id)


def set_search(chat_id: str, on: bool) -> None:
    _upsert(chat_id, search=on)


def set_mode(chat_id: str, mode: str) -> None:
    """normal / think / fast"""
    _upsert(chat_id, mode=mode)


def add_usage(chat_id: str, model: str, prompt_tokens: int, completion_tokens: int) -> None:
    """记一笔用量。免费池记 0 元，付费模型只记 token（金额由上游账单为准）。

    落盘要 40ms 左右（FUSE + commit），异步写，别卡在"回答已好、还没发出去"之间。
    """
    try:
        threading.Thread(
            target=_add_usage_sync,
            args=(chat_id, model, prompt_tokens, completion_tokens),
            daemon=True,
        ).start()
    except Exception:
        _add_usage_sync(chat_id, model, prompt_tokens, completion_tokens)


def _add_usage_sync(chat_id: str, model: str, prompt_tokens: int, completion_tokens: int) -> None:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _LOCK:
        conn = _connect()
        try:
            _ensure_usage(conn)
            conn.execute(
                "INSERT INTO usage (chat_id, model, ts, pt, ct) VALUES (?, ?, ?, ?, ?)",
                (chat_id or "-", model or "-", now, int(prompt_tokens or 0), int(completion_tokens or 0)),
            )
            conn.commit()
        finally:
            pass  # 连接复用，不关


def usage_summary(chat_id: str, days: int = 1):
    """返回 [(model, calls, sum_pt, sum_ct), ...]，按调用次数降序。"""
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    with _LOCK:
        conn = _connect()
        try:
            _ensure_usage(conn)
            rows = conn.execute(
                "SELECT model, COUNT(*), COALESCE(SUM(pt),0), COALESCE(SUM(ct),0) "
                "FROM usage WHERE chat_id = ? AND ts >= ? GROUP BY model ORDER BY COUNT(*) DESC",
                (chat_id or "-", since),
            ).fetchall()
        finally:
            pass  # 连接复用，不关
    return rows


# ---------- 长期记忆 ----------

_MEM_READY = False
_USAGE_READY = False

_USAGE_SQL = """
CREATE TABLE IF NOT EXISTS usage (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id   TEXT,
    model     TEXT,
    ts        TEXT,
    pt        INTEGER,
    ct        INTEGER
)
"""

_MEM_SQL = """
CREATE TABLE IF NOT EXISTS memories (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id   TEXT,
    content   TEXT,
    ts        TEXT
)
"""


def _ensure_mem(conn) -> None:
    global _MEM_READY
    if not _MEM_READY:
        conn.execute(_MEM_SQL)
        conn.commit()
        _MEM_READY = True


def _ensure_usage(conn) -> None:
    global _USAGE_READY
    if not _USAGE_READY:
        conn.execute(_USAGE_SQL)
        conn.commit()
        _USAGE_READY = True


def memory_add(chat_id: str, content: str, limit: int = 50) -> bool:
    """记住一条；重复内容不重复存；超过 limit 条删最旧的。"""
    content = (content or "").strip()[:300]
    if not content:
        return False
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _LOCK:
        conn = _connect()
        try:
            _ensure_mem(conn)
            dup = conn.execute(
                "SELECT 1 FROM memories WHERE chat_id = ? AND content = ?", (chat_id, content)
            ).fetchone()
            if dup:
                return False
            conn.execute(
                "INSERT INTO memories (chat_id, content, ts) VALUES (?, ?, ?)",
                (chat_id, content, now),
            )
            old = conn.execute(
                "SELECT id FROM memories WHERE chat_id = ? ORDER BY id DESC LIMIT 1 OFFSET ?",
                (chat_id, limit),
            ).fetchone()
            if old:
                conn.execute("DELETE FROM memories WHERE chat_id = ? AND id <= ?", (chat_id, old[0]))
            conn.commit()
        finally:
            pass  # 连接复用，不关
    return True


def memory_list(chat_id: str, limit: int = 50, recent: bool = False):
    """返回 [(id, content), ...]。

    recent=True 取**最新** limit 条（返回仍按时间正序）——注入给模型应该用这个，
    否则记忆一多，新记的事永远轮不到。
    """
    with _LOCK:
        conn = _connect()
        try:
            _ensure_mem(conn)
            if recent:
                rows = conn.execute(
                    "SELECT id, content FROM (SELECT id, content FROM memories "
                    "WHERE chat_id = ? ORDER BY id DESC LIMIT ?) ORDER BY id ASC",
                    (chat_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, content FROM memories WHERE chat_id = ? ORDER BY id ASC LIMIT ?",
                    (chat_id, limit),
                ).fetchall()
        finally:
            pass  # 连接复用，不关
    return rows


def memory_del(chat_id: str, mem_id: int) -> bool:
    with _LOCK:
        conn = _connect()
        try:
            _ensure_mem(conn)
            cur = conn.execute(
                "DELETE FROM memories WHERE chat_id = ? AND id = ?", (chat_id, int(mem_id))
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            pass  # 连接复用，不关


def memory_clear(chat_id: str) -> int:
    with _LOCK:
        conn = _connect()
        try:
            _ensure_mem(conn)
            cur = conn.execute("DELETE FROM memories WHERE chat_id = ?", (chat_id,))
            conn.commit()
            return cur.rowcount
        finally:
            pass  # 连接复用，不关


def set_style(chat_id: str, style: str) -> None:
    """画风预设：空值=跟随提示词。"""
    _upsert(chat_id, style=style or None)
