"""
PANEL 数据库服务
"""

import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import List, Dict, Optional, Tuple
from pathlib import Path

from app.config import logger

# 数据库路径
DB_PATH = Path(__file__).parent.parent.parent / "data" / "panel.db"


def get_db_connection() -> sqlite3.Connection:
    """获取数据库连接"""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_database():
    """初始化数据库表结构"""
    conn = get_db_connection()
    cursor = conn.cursor()

    # 创建流量统计表
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS traffic_stats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp INTEGER NOT NULL,
            source TEXT NOT NULL,
            uploaded INTEGER NOT NULL,
            downloaded INTEGER NOT NULL,
            upload_speed INTEGER,
            download_speed INTEGER,
            UNIQUE(timestamp, source)
        )
    """)

    # 创建索引
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_traffic_time
        ON traffic_stats(timestamp)
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_traffic_source
        ON traffic_stats(source)
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_traffic_source_time
        ON traffic_stats(source, timestamp)
    """)


    # 创建用户统计表
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_stats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp INTEGER NOT NULL,
            share_ratio REAL NOT NULL,
            bonus INTEGER,
            seeding_count INTEGER,
            leeching_count INTEGER,
            uploaded INTEGER,
            downloaded INTEGER,
            user_level TEXT,
            UNIQUE(timestamp)
        )
    """)

    # 创建索引
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_user_time
        ON user_stats(timestamp)
    """)

    conn.commit()
    conn.close()
    logger.info("PANEL 数据库初始化完成")


async def save_traffic_stats(
    timestamp: int,
    source: str,
    uploaded: int,
    downloaded: int,
    upload_speed: Optional[int] = None,
    download_speed: Optional[int] = None
) -> bool:
    """保存流量统计数据"""
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute("""
            INSERT OR REPLACE INTO traffic_stats
            (timestamp, source, uploaded, downloaded, upload_speed, download_speed)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (timestamp, source, uploaded, downloaded, upload_speed, download_speed))

        conn.commit()
        return True
    except Exception as e:
        logger.error(f"保存流量统计失败: {e}")
        return False
    finally:
        if conn:
            conn.close()


async def save_panel_stats_batch(
    timestamp: int,
    qb_traffic: Optional[Dict] = None,
    mteam_traffic: Optional[Dict] = None,
    user_stats: Optional[Dict] = None
) -> bool:
    """在同一个事务中保存 PANEL 采样数据"""
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        if qb_traffic is not None:
            cursor.execute("""
                INSERT OR REPLACE INTO traffic_stats
                (timestamp, source, uploaded, downloaded, upload_speed, download_speed)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                timestamp,
                "qbittorrent",
                qb_traffic["uploaded"],
                qb_traffic["downloaded"],
                qb_traffic.get("upload_speed", 0),
                qb_traffic.get("download_speed", 0),
            ))

        if mteam_traffic is not None:
            cursor.execute("""
                INSERT OR REPLACE INTO traffic_stats
                (timestamp, source, uploaded, downloaded, upload_speed, download_speed)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                timestamp,
                "mteam",
                mteam_traffic["uploaded"],
                mteam_traffic["downloaded"],
                mteam_traffic.get("upload_speed"),
                mteam_traffic.get("download_speed"),
            ))

        if user_stats is not None:
            cursor.execute("""
                INSERT OR REPLACE INTO user_stats
                (timestamp, share_ratio, uploaded, downloaded, bonus,
                 seeding_count, leeching_count, user_level)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                timestamp,
                user_stats["share_ratio"],
                user_stats.get("uploaded"),
                user_stats.get("downloaded"),
                user_stats.get("bonus"),
                user_stats.get("seeding_count"),
                user_stats.get("leeching_count"),
                user_stats.get("user_level"),
            ))

        conn.commit()
        return True
    except Exception as e:
        if conn:
            conn.rollback()
        logger.error(f"批量保存 PANEL 统计失败: {e}")
        return False
    finally:
        if conn:
            conn.close()


async def save_user_stats(
    timestamp: int,
    share_ratio: float,
    uploaded: Optional[int] = None,
    downloaded: Optional[int] = None,
    bonus: Optional[int] = None,
    seeding_count: Optional[int] = None,
    leeching_count: Optional[int] = None,
    user_level: Optional[str] = None
) -> bool:
    """保存用户统计数据"""
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute("""
            INSERT OR REPLACE INTO user_stats
            (timestamp, share_ratio, uploaded, downloaded, bonus,
             seeding_count, leeching_count, user_level)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (timestamp, share_ratio, uploaded, downloaded, bonus,
              seeding_count, leeching_count, user_level))

        conn.commit()
        return True
    except Exception as e:
        logger.error(f"保存用户统计失败: {e}")
        return False
    finally:
        if conn:
            conn.close()


async def cleanup_old_data(days: int = 30):
    """删除指定天数之前的数据"""
    conn = None
    try:
        cutoff_timestamp = int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp())

        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute("DELETE FROM traffic_stats WHERE timestamp < ?", (cutoff_timestamp,))
        deleted_traffic = cursor.rowcount

        cursor.execute("DELETE FROM user_stats WHERE timestamp < ?", (cutoff_timestamp,))
        deleted_user = cursor.rowcount

        conn.commit()

        logger.info(f"清理旧数据完成: traffic_stats={deleted_traffic}, user_stats={deleted_user}")
        return True
    except Exception as e:
        logger.error(f"清理旧数据失败: {e}")
        return False
    finally:
        if conn:
            conn.close()


async def get_latest_stats() -> Optional[Dict]:
    """获取最新的统计数据"""
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        # 获取每个来源各自最新的流量统计，避免部分采样时丢掉较旧来源
        cursor.execute("""
            SELECT t.*
            FROM traffic_stats t
            JOIN (
                SELECT source, MAX(timestamp) AS timestamp
                FROM traffic_stats
                GROUP BY source
            ) latest
              ON t.source = latest.source
             AND t.timestamp = latest.timestamp
            ORDER BY t.source
        """)
        traffic_rows = cursor.fetchall()

        # 获取最新的用户统计
        cursor.execute("""
            SELECT * FROM user_stats
            WHERE timestamp = (SELECT MAX(timestamp) FROM user_stats)
        """)
        user_row = cursor.fetchone()

        if not traffic_rows:
            return None

        result = {
            "qbittorrent": {},
            "mteam": {},
            "user": {},
            "last_update": 0,
        }

        for row in traffic_rows:
            source = row["source"]
            result[source] = {
                "uploaded": row["uploaded"],
                "downloaded": row["downloaded"],
                "upload_speed": row["upload_speed"],
                "download_speed": row["download_speed"],
                "timestamp": row["timestamp"],
            }
            result["last_update"] = max(result["last_update"], row["timestamp"])

        if user_row:
            result["user"] = {
                "share_ratio": user_row["share_ratio"],
                "uploaded": user_row["uploaded"],
                "downloaded": user_row["downloaded"],
                "bonus": user_row["bonus"],
                "seeding_count": user_row["seeding_count"],
                "leeching_count": user_row["leeching_count"],
                "user_level": user_row["user_level"],
                "timestamp": user_row["timestamp"],
            }
            result["last_update"] = max(result["last_update"], user_row["timestamp"])

        return result
    except Exception as e:
        logger.error(f"获取最新统计失败: {e}")
        return None
    finally:
        if conn:
            conn.close()


def get_traffic_history(hours: int) -> List[Dict]:
    """获取流量历史数据

    Args:
        hours: 查询的小时数

    Returns:
        数据点列表，格式: [
            {
                "timestamp": 1234567890,
                "mteam": {"uploaded": 123, "downloaded": 456},
                "qbittorrent": {"uploaded": 789, "downloaded": 101112}
            }
        ]
    """
    conn = None
    try:
        cutoff_timestamp = int(time.time()) - hours * 3600

        conn = get_db_connection()
        cursor = conn.cursor()

        # Seed carry-forward values with the latest known sample before the range.
        cursor.execute("""
            SELECT t.source, t.uploaded, t.downloaded
            FROM traffic_stats t
            JOIN (
                SELECT source, MAX(timestamp) AS timestamp
                FROM traffic_stats
                WHERE timestamp < ?
                GROUP BY source
            ) latest
              ON t.source = latest.source
             AND t.timestamp = latest.timestamp
        """, (cutoff_timestamp,))
        last_seen = {
            row["source"]: {"uploaded": row["uploaded"], "downloaded": row["downloaded"]}
            for row in cursor.fetchall()
        }

        # 查询指定时间范围内的所有数据点
        cursor.execute("""
            SELECT timestamp, source, uploaded, downloaded, upload_speed, download_speed
            FROM traffic_stats
            WHERE timestamp >= ?
            ORDER BY timestamp ASC
        """, (cutoff_timestamp,))

        rows = cursor.fetchall()

        # 按时间戳组织数据；缺失来源沿用上一次真实累计值，避免制造归零跳变。
        data_by_timestamp = {}
        empty = {"uploaded": 0, "downloaded": 0}
        for row in rows:
            timestamp = row["timestamp"]
            source = row["source"]

            if timestamp not in data_by_timestamp:
                data_by_timestamp[timestamp] = {
                    "timestamp": timestamp,
                    "mteam": dict(last_seen.get("mteam", empty)),
                    "qbittorrent": dict(last_seen.get("qbittorrent", empty)),
                }

            last_seen[source] = {
                "uploaded": row["uploaded"],
                "downloaded": row["downloaded"],
            }
            point_data = {
                "uploaded": row["uploaded"],
                "downloaded": row["downloaded"],
            }
            if row["upload_speed"] is not None:
                point_data["upload_speed"] = float(row["upload_speed"])
            if row["download_speed"] is not None:
                point_data["download_speed"] = float(row["download_speed"])
            data_by_timestamp[timestamp][source] = point_data

        # 转换为列表并排序
        result = sorted(data_by_timestamp.values(), key=lambda x: x["timestamp"])
        return result

    except Exception as e:
        logger.error(f"获取流量历史失败: {e}")
        return []
    finally:
        if conn:
            conn.close()


def get_share_ratio_history(hours: int) -> Tuple[List[Dict], Dict]:
    """获取分享率历史数据

    Args:
        hours: 查询的小时数

    Returns:
        (数据点列表, 统计信息)
        数据点格式: [{"timestamp": 1234567890, "share_ratio": 1.23, "bonus": 42.0}]
        统计信息格式: {
            "current": 1.23,
            "highest": 1.50,
            "lowest": 1.00,
            "change_24h": 0.05
        }
    """
    conn = None
    try:
        cutoff_timestamp = int(time.time()) - hours * 3600

        conn = get_db_connection()
        cursor = conn.cursor()

        # 查询指定时间范围内的分享率数据
        cursor.execute("""
            SELECT timestamp, share_ratio, bonus
            FROM user_stats
            WHERE timestamp >= ?
            ORDER BY timestamp ASC
        """, (cutoff_timestamp,))

        rows = cursor.fetchall()

        if not rows:
            return [], {}

        # 转换为列表
        data_points = [
            {
                "timestamp": row["timestamp"],
                "share_ratio": row["share_ratio"],
                "bonus": float(row["bonus"]) if row["bonus"] is not None else None,
            }
            for row in rows
        ]

        # 计算统计信息（限定在请求范围内）
        ratios = [point["share_ratio"] for point in data_points]
        current = ratios[-1] if ratios else 0
        highest = max(ratios) if ratios else 0
        lowest = min(ratios) if ratios else 0

        # 24 小时变化使用完整 24h 基线，不受请求 range=1/6/12h 限制
        timestamp_24h_ago = int(time.time()) - 24 * 3600
        cursor.execute("""
            SELECT share_ratio
            FROM user_stats
            WHERE timestamp <= ?
            ORDER BY timestamp DESC
            LIMIT 1
        """, (timestamp_24h_ago,))
        baseline_row = cursor.fetchone()
        if baseline_row is None:
            cursor.execute("""
                SELECT share_ratio
                FROM user_stats
                WHERE timestamp >= ?
                ORDER BY timestamp ASC
                LIMIT 1
            """, (timestamp_24h_ago,))
            baseline_row = cursor.fetchone()

        change_24h = current - baseline_row["share_ratio"] if baseline_row else 0

        stats = {
            "current": round(current, 3),
            "highest": round(highest, 3),
            "lowest": round(lowest, 3),
            "change_24h": round(change_24h, 3)
        }

        return data_points, stats

    except Exception as e:
        logger.error(f"获取分享率历史失败: {e}")
        return [], {}
    finally:
        if conn:
            conn.close()


def aggregate_data(data_points: List[Dict], interval_seconds: int) -> List[Dict]:
    """聚合数据点

    将数据点按时间间隔分组，每组取最大值（因为是累计值）

    Args:
        data_points: 原始数据点列表
        interval_seconds: 聚合间隔（秒）

    Returns:
        聚合后的数据点列表
    """
    if not data_points or interval_seconds <= 0:
        return data_points

    try:
        # 按时间桶分组
        buckets = {}
        for point in data_points:
            timestamp = point["timestamp"]
            bucket_key = (timestamp // interval_seconds) * interval_seconds

            if bucket_key not in buckets:
                buckets[bucket_key] = []
            buckets[bucket_key].append(point)

        # 对每个桶内的数据取最大值
        result = []
        for bucket_timestamp in sorted(buckets.keys()):
            bucket_points = buckets[bucket_timestamp]

            # 根据数据结构决定如何聚合
            if "share_ratio" in bucket_points[0]:
                # 分享率数据：取最大值
                max_ratio = max(p["share_ratio"] for p in bucket_points)
                result.append({
                    "timestamp": bucket_timestamp,
                    "share_ratio": max_ratio
                })
            elif "mteam" in bucket_points[0]:
                # 流量数据：累计值取最大值，速率取桶内非空均值
                def _avg_speed(src: str, key: str):
                    vals = [
                        p[src][key]
                        for p in bucket_points
                        if p.get(src, {}).get(key) is not None
                    ]
                    return round(sum(vals) / len(vals), 2) if vals else None

                max_mteam_up = max(p["mteam"]["uploaded"] for p in bucket_points)
                max_mteam_down = max(p["mteam"]["downloaded"] for p in bucket_points)
                max_qb_up = max(p["qbittorrent"]["uploaded"] for p in bucket_points)
                max_qb_down = max(p["qbittorrent"]["downloaded"] for p in bucket_points)

                mteam_entry = {
                    "uploaded": max_mteam_up,
                    "downloaded": max_mteam_down,
                }
                qb_entry = {
                    "uploaded": max_qb_up,
                    "downloaded": max_qb_down,
                }
                for entry, src in ((mteam_entry, "mteam"), (qb_entry, "qbittorrent")):
                    up_avg = _avg_speed(src, "upload_speed")
                    down_avg = _avg_speed(src, "download_speed")
                    if up_avg is not None:
                        entry["upload_speed"] = up_avg
                    if down_avg is not None:
                        entry["download_speed"] = down_avg

                result.append({
                    "timestamp": bucket_timestamp,
                    "mteam": mteam_entry,
                    "qbittorrent": qb_entry,
                })

        return result

    except Exception as e:
        logger.error(f"聚合数据失败: {e}")
        return data_points


def calculate_30min_avg_speeds() -> Dict:
    """计算过去30分钟的平均上传/下载速度

    Returns:
        {
            "upload": bytes/s,
            "download": bytes/s
        }
    """
    conn = None
    try:
        # 获取30分钟前和现在的时间戳
        now = datetime.now(timezone.utc)
        time_30min_ago = now - timedelta(minutes=30)
        timestamp_now = int(now.timestamp())
        timestamp_30min_ago = int(time_30min_ago.timestamp())

        logger.info(f"计算30分钟平均速度: 开始时间={timestamp_30min_ago}, 结束时间={timestamp_now}")

        conn = get_db_connection()
        cursor = conn.cursor()

        # 获取30分钟前最接近的数据点（qbittorrent）
        cursor.execute("""
            SELECT uploaded, downloaded, timestamp
            FROM traffic_stats
            WHERE source = 'qbittorrent' AND timestamp >= ?
            ORDER BY timestamp ASC
            LIMIT 1
        """, (timestamp_30min_ago,))

        start_row = cursor.fetchone()

        # 获取最新的数据点（qbittorrent）
        cursor.execute("""
            SELECT uploaded, downloaded, timestamp
            FROM traffic_stats
            WHERE source = 'qbittorrent'
            ORDER BY timestamp DESC
            LIMIT 1
        """)

        end_row = cursor.fetchone()

        # 如果没有足够的历史数据，返回0
        if not start_row or not end_row:
            logger.warning(f"没有足够的历史数据计算30分钟平均速度: start_row={start_row}, end_row={end_row}")
            return {"upload": 0, "download": 0}

        logger.info(f"开始数据点: timestamp={start_row['timestamp']}, up={start_row['uploaded']}, down={start_row['downloaded']}")
        logger.info(f"结束数据点: timestamp={end_row['timestamp']}, up={end_row['uploaded']}, down={end_row['downloaded']}")

        # 计算时间差（秒）
        time_diff = end_row["timestamp"] - start_row["timestamp"]

        logger.info(f"时间差: {time_diff}秒")

        # 如果时间差小于1秒，避免除以0
        if time_diff < 1:
            logger.warning(f"时间差小于1秒: {time_diff}")
            return {"upload": 0, "download": 0}

        # 计算流量增量
        upload_delta = end_row["uploaded"] - start_row["uploaded"]
        download_delta = end_row["downloaded"] - start_row["downloaded"]

        logger.info(f"流量增量: upload={upload_delta}, download={download_delta}")

        # 计算平均速度（bytes/s）
        avg_upload_speed = max(0, upload_delta / time_diff)
        avg_download_speed = max(0, download_delta / time_diff)

        logger.info(f"平均速度: upload={avg_upload_speed} B/s, download={avg_download_speed} B/s")

        return {
            "upload": int(avg_upload_speed),
            "download": int(avg_download_speed)
        }

    except Exception as e:
        logger.error(f"计算30分钟平均速度失败: {e}")
        return {"upload": 0, "download": 0}
    finally:
        if conn:
            conn.close()
