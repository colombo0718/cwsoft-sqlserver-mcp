"""
DB 連線管理 + read-only 驗證。

從 cwsoft-super-manager/tools/db_introspect.py 的 DbIntrospector 提取、
改成「每個 tool 動態指定 db 名稱」的設計（原版固定 MSSQL_DATABASE）。

連線策略：簡單起見每個 tool call 開新 connection。日後加 pool 再說。
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pyodbc
from dotenv import load_dotenv


# .env 在專案根目錄（src/ 的上一層）
BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR.parent.parent / ".env"
load_dotenv(dotenv_path=ENV_PATH)


# Read-only SQL 驗證：跟 db_introspect.py 同一份規則
READ_ONLY_SQL_PATTERN = re.compile(
    r"^\s*(?:WITH\b[\s\S]+?\bSELECT\b|SELECT\b)", re.IGNORECASE
)
FORBIDDEN_SQL_PATTERN = re.compile(
    r"\b(?:INSERT|UPDATE|DELETE|MERGE|TRUNCATE|DROP|ALTER|CREATE|GRANT|REVOKE|EXEC|EXECUTE)\b",
    re.IGNORECASE,
)


def validate_read_only_sql(sql: str) -> Optional[str]:
    """檢查一段 SQL 是否安全到只跑 SELECT。回 None 表示通過、回字串表示拒絕原因。"""
    if not sql or not sql.strip():
        return "SQL 為空"
    if not READ_ONLY_SQL_PATTERN.match(sql):
        return "SQL 必須以 SELECT 或 WITH ... SELECT 開頭"
    if FORBIDDEN_SQL_PATTERN.search(sql):
        return "SQL 含禁止字（INSERT/UPDATE/DELETE/MERGE/TRUNCATE/DROP/ALTER/CREATE/GRANT/REVOKE/EXEC/EXECUTE）"
    return None


def normalize_two_part_name(name: str) -> Tuple[str, str]:
    """把 '[dbo].[T]' / 'dbo.T' / 'T' 都拆成 (schema, object)。預設 schema=dbo。"""
    cleaned = (name or "").strip().replace("[", "").replace("]", "")
    if "." in cleaned:
        parts = cleaned.split(".", 1)
        return (parts[0].strip() or "dbo"), parts[1].strip()
    return "dbo", cleaned


def _build_conn_str(database: str) -> str:
    server = os.getenv("MSSQL_SERVER", "").strip()
    username = os.getenv("MSSQL_USERNAME", "").strip()
    password = os.getenv("MSSQL_PASSWORD", "").strip()
    driver = os.getenv("MSSQL_DRIVER", "ODBC Driver 17 for SQL Server").strip()
    trusted = os.getenv("MSSQL_TRUSTED_CONNECTION", "").strip().lower()

    if not server:
        raise RuntimeError("缺少 MSSQL_SERVER（請確認 .env 是否存在）")

    if trusted in {"yes", "true", "1"}:
        return (
            f"DRIVER={{{driver}}};SERVER={server};DATABASE={database};"
            f"Encrypt=no;Trusted_Connection=yes;TrustServerCertificate=yes;"
            f"Login Timeout=5;"
        )
    if not username or not password:
        raise RuntimeError("若未用 Trusted Connection 則需要 MSSQL_USERNAME / MSSQL_PASSWORD")
    return (
        f"DRIVER={{{driver}}};SERVER={server};DATABASE={database};"
        f"UID={username};PWD={password};"
        f"Encrypt=no;TrustServerCertificate=yes;Login Timeout=5;"
    )


def connect(database: str = "POSConfig", timeout: int = 15) -> pyodbc.Connection:
    """開一個對指定 DB 的連線。autocommit=True 讓查詢沒有 implicit transaction 殘留。"""
    conn = pyodbc.connect(_build_conn_str(database), autocommit=True)
    return conn


# ---- 通用查詢輔助（每次 open/close 自己負責） ----


def query_all(database: str, sql: str, params: Tuple[Any, ...] = (), timeout: int = 15) -> List[Dict[str, Any]]:
    with connect(database, timeout=timeout) as conn:
        cur = conn.cursor()
        try:
            cur.timeout = timeout
        except Exception:
            pass
        cur.execute(sql, params)
        if not cur.description:
            return []
        cols = [c[0] for c in cur.description]
        rows = cur.fetchall()
        out: List[Dict[str, Any]] = []
        for row in rows:
            item: Dict[str, Any] = {}
            for i, name in enumerate(cols):
                v = row[i]
                # pyodbc bytes / datetime 之類非 json 友善值轉字串
                if isinstance(v, (bytes, bytearray)):
                    v = v.hex()
                item[name] = v
            out.append(item)
        return out


def query_one(database: str, sql: str, params: Tuple[Any, ...] = (), timeout: int = 15) -> Optional[Dict[str, Any]]:
    rows = query_all(database, sql, params, timeout=timeout)
    return rows[0] if rows else None
