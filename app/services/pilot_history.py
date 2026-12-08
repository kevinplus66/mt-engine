"""
PILOT 种子生命周期历史服务

记录每个 PILOT 抓取种子的完整生命周期（抓取时快照 + 删除时结果），
用于事后用真实上传量回归验证选种权重与清理策略。
独立于 panel.db：PANEL 的 30 天滚动清理不应触碰这份数据。
"""

import sqlite3
import time
from pathlib import Path
from typing import Optional

from app.config import logger
from app.services.pushplus import is_free_discount

DB_PATH = Path(__file__).parent.parent.parent / "data" / "pilot_history.db"

# 保留 365 天：足够覆盖多个 FREE 窗口周期与季节性流量差异
RETENTION_DAYS = 365


def get_db_connection() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_database() -> None:
    """初始化种子生命周期表"""
    conn = get_db_connection()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS torrent_lifecycle (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mteam_id TEXT NOT NULL,
                name TEXT,
                hash TEXT,
                grabbed_at REAL NOT NULL,
                size_bytes INTEGER,
                discount TEXT,
                free_hours_remaining REAL,
                seeders INTEGER,
                leechers INTEGER,
                score REAL,
                decision_reason TEXT,
                deleted_at REAL,
                uploaded_bytes INTEGER,
                ratio REAL,
                delete_reason TEXT,
                UNIQUE(mteam_id, grabbed_at)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_lifecycle_grabbed ON torrent_lifecycle(grabbed_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_lifecycle_mteam ON torrent_lifecycle(mteam_id)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS cleanup_cooldowns (
                mteam_id TEXT PRIMARY KEY NOT NULL,
                expires_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tracked_free_torrents (
                mteam_id TEXT PRIMARY KEY,
                discount_end_time TEXT,
                updated_at REAL NOT NULL
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def record_cleanup_cooldown(mteam_id: str, expires_at: float) -> bool:
    """保存冷却截止时间（Unix 秒），重复记录时保留较晚的截止时间。"""
    try:
        conn = get_db_connection()
        try:
            conn.execute(
                "DELETE FROM cleanup_cooldowns WHERE expires_at <= ?",
                (time.time(),),
            )
            conn.execute(
                """
                INSERT INTO cleanup_cooldowns (mteam_id, expires_at) VALUES (?, ?)
                ON CONFLICT(mteam_id) DO UPDATE
                SET expires_at = MAX(cleanup_cooldowns.expires_at, excluded.expires_at)
                """,
                (mteam_id, expires_at),
            )
            conn.commit()
        finally:
            conn.close()
        return True
    except (OSError, sqlite3.Error) as exc:
        logger.warning(f"记录种子删除冷却失败 ({mteam_id}): {exc}")
        return False


def get_active_cleanup_cooldowns() -> dict[str, float]:
    """返回尚未过期的 M-Team ID 与冷却截止时间（Unix 秒）。"""
    conn = get_db_connection()
    try:
        rows = conn.execute(
            "SELECT mteam_id, expires_at FROM cleanup_cooldowns WHERE expires_at > ?",
            (time.time(),),
        )
        return {row["mteam_id"]: row["expires_at"] for row in rows}
    finally:
        conn.close()


def _store_tracked_free_torrent(
    conn: sqlite3.Connection, mteam_id: str, discount_end_time: Optional[str]
) -> None:
    conn.execute(
        """
        INSERT INTO tracked_free_torrents (mteam_id, discount_end_time, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(mteam_id) DO UPDATE SET
            discount_end_time = excluded.discount_end_time,
            updated_at = excluded.updated_at
        """,
        (mteam_id, discount_end_time, time.time()),
    )


def record_tracked_free_torrent(mteam_id: str, discount_end_time: Optional[str]) -> bool:
    """保存托管种子的最近一次已知免费截止时间。"""
    try:
        conn = get_db_connection()
        try:
            _store_tracked_free_torrent(conn, mteam_id, discount_end_time)
            conn.commit()
        finally:
            conn.close()
        return True
    except (OSError, sqlite3.Error) as exc:
        logger.warning(f"保存免费截止时间失败 ({mteam_id}): {exc}")
        return False


def get_tracked_free_torrents() -> dict[str, Optional[str]]:
    """读取已追踪 ID 及截止时间，包括已经过期的记录。"""
    try:
        conn = get_db_connection()
        try:
            return dict(conn.execute("SELECT mteam_id, discount_end_time FROM tracked_free_torrents"))
        finally:
            conn.close()
    except (OSError, sqlite3.Error) as exc:
        logger.warning(f"读取免费截止时间失败: {exc}")
        return {}


def record_grab(
    mteam_id: str,
    *,
    name: Optional[str] = None,
    hash: Optional[str] = None,
    size_bytes: Optional[int] = None,
    discount: Optional[str] = None,
    discount_end_time: Optional[str] = None,
    free_hours_remaining: Optional[float] = None,
    seeders: Optional[int] = None,
    leechers: Optional[int] = None,
    score: Optional[float] = None,
    decision_reason: Optional[str] = None,
) -> bool:
    """记录一次成功抓取。失败只记日志，不影响下载流程。"""
    try:
        conn = get_db_connection()
        try:
            conn.execute(
                """
                INSERT OR IGNORE INTO torrent_lifecycle (
                    mteam_id, name, hash, grabbed_at, size_bytes, discount,
                    free_hours_remaining, seeders, leechers, score, decision_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mteam_id,
                    name,
                    hash,
                    time.time(),
                    size_bytes,
                    discount,
                    free_hours_remaining,
                    seeders,
                    leechers,
                    score,
                    decision_reason,
                ),
            )
            if is_free_discount(discount):
                _store_tracked_free_torrent(conn, mteam_id, discount_end_time)
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception as exc:
        logger.warning(f"记录种子抓取历史失败 ({mteam_id}): {exc}")
        return False


def record_delete_outcome(
    *,
    mteam_id: str = "",
    hash: Optional[str] = None,
    uploaded_bytes: Optional[int] = None,
    ratio: Optional[float] = None,
    delete_reason: Optional[str] = None,
) -> bool:
    """按 mteam_id（优先）或 qB hash 找到未关闭记录并写入删除结果。"""
    if not mteam_id and not hash:
        return False
    try:
        conn = get_db_connection()
        try:
            row = _find_open_row(conn, mteam_id, hash)
            if row is None:
                return False
            conn.execute(
                """
                UPDATE torrent_lifecycle
                SET deleted_at = ?, uploaded_bytes = ?, ratio = ?, delete_reason = ?,
                    hash = COALESCE(hash, ?)
                WHERE id = ?
                """,
                (
                    time.time(),
                    uploaded_bytes,
                    ratio,
                    delete_reason,
                    hash,
                    row["id"],
                ),
            )
            conn.commit()
            return True
        finally:
            conn.close()
    except Exception as exc:
        logger.warning(f"记录种子删除结果失败 ({mteam_id or hash}): {exc}")
        return False


def _find_open_row(
    conn: sqlite3.Connection, mteam_id: str, hash: Optional[str]
) -> Optional[sqlite3.Row]:
    """最近的未关闭记录；mteam_id 优先，hash 次之。

    抓取时 qB hash 尚不存在（add 成功后才生成），因此删除时可能只有
    hash 可用且库中 hash 列为空。仅当恰好只剩一条未关闭记录时才按
    唯一性兜底匹配，避免并发抓取下的错误归因。
    """
    if mteam_id:
        row = conn.execute(
            """
            SELECT * FROM torrent_lifecycle
            WHERE mteam_id = ? AND deleted_at IS NULL
            ORDER BY grabbed_at DESC LIMIT 1
            """,
            (mteam_id,),
        ).fetchone()
        if row is not None:
            return row
    if hash:
        row = conn.execute(
            """
            SELECT * FROM torrent_lifecycle
            WHERE hash = ? AND deleted_at IS NULL
            ORDER BY grabbed_at DESC LIMIT 1
            """,
            (hash,),
        ).fetchone()
        if row is not None:
            return row
    open_rows = conn.execute(
        "SELECT COUNT(*) AS n FROM torrent_lifecycle WHERE deleted_at IS NULL"
    ).fetchone()
    if open_rows["n"] == 1:
        return conn.execute(
            "SELECT * FROM torrent_lifecycle WHERE deleted_at IS NULL LIMIT 1"
        ).fetchone()
    return None


def cleanup_old_data(days: int = RETENTION_DAYS) -> int:
    """删除超过保留期的记录，返回删除行数。"""
    cutoff = time.time() - days * 86400
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            "DELETE FROM torrent_lifecycle WHERE grabbed_at < ?", (cutoff,)
        )
        tracked_cursor = conn.execute(
            "DELETE FROM tracked_free_torrents WHERE updated_at < ?", (cutoff,)
        )
        conn.commit()
        return cursor.rowcount + tracked_cursor.rowcount
    finally:
        conn.close()
