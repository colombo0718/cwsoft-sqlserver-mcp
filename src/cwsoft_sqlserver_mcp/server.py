"""
cwsoft-sqlserver-mcp — FastMCP server entry。

7 個 tool（第一輪）：

Layer 1 通用唯讀:
  ping                  連線健康度
  list_databases        列所有 user DB
  get_table_schema      表結構 + index + FK
  get_sp_definition     SP 原碼
  search_objects        在 DB 內搜 table/SP/function/view 含關鍵字
  readonly_query        跑任意 read-only SELECT（caller 自己保證不會 inject）

Layer 2 業務 wrapper（第一個）:
  query_points          仿 sqlgate /query_points、回客戶目前點數
"""
from __future__ import annotations

from typing import Any, Dict, List

from mcp.server.fastmcp import FastMCP

from . import db
from .scheduling import (
    schedulable,
    query_actions,
    query_action_by_id,
    update_action_run_at,
    cancel_action_in_db,
)


mcp = FastMCP("cwsoft-sqlserver")


# ====================================================================
# Layer 1 — 通用唯讀工具
# ====================================================================

@mcp.tool()
def ping() -> Dict[str, Any]:
    """連線健康度檢查。回傳目前連到的 server / DB / login 名稱。"""
    try:
        row = db.query_one("master", """
            SELECT @@SERVERNAME AS server_name, DB_NAME() AS database_name,
                   SYSTEM_USER AS login_name
        """)
        return {"ok": True, "result": row}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
def list_databases() -> Dict[str, Any]:
    """列出 SQL Server 上所有 user database（排除系統 DB）。

    回傳：{"ok": True, "rows": [{"name": "...", "database_id": int}, ...]}
    """
    try:
        rows = db.query_all("master", """
            SELECT TOP 1000 name, database_id
            FROM sys.databases
            WHERE database_id > 4
            ORDER BY name
        """)
        return {"ok": True, "row_count": len(rows), "rows": rows}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
def list_tables(database: str) -> Dict[str, Any]:
    """列出指定 DB 的所有 base table（USER_TABLE）"""
    try:
        rows = db.query_all(database, """
            SELECT TOP 5000 s.name AS schema_name, t.name AS table_name,
                   t.create_date, t.modify_date
            FROM sys.tables t
            JOIN sys.schemas s ON s.schema_id = t.schema_id
            ORDER BY s.name, t.name
        """)
        return {"ok": True, "database": database, "row_count": len(rows), "rows": rows}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
def list_stored_procedures(database: str) -> Dict[str, Any]:
    """列出指定 DB 的所有 stored procedure"""
    try:
        rows = db.query_all(database, """
            SELECT TOP 5000 s.name AS schema_name, p.name AS sp_name,
                   p.create_date, p.modify_date
            FROM sys.procedures p
            JOIN sys.schemas s ON s.schema_id = p.schema_id
            ORDER BY s.name, p.name
        """)
        return {"ok": True, "database": database, "row_count": len(rows), "rows": rows}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
def list_functions(database: str) -> Dict[str, Any]:
    """列出指定 DB 的所有 user-defined function（含 scalar / inline / table-valued）"""
    try:
        rows = db.query_all(database, """
            SELECT TOP 5000 s.name AS schema_name, o.name AS fn_name,
                   o.type_desc, o.create_date, o.modify_date
            FROM sys.objects o
            JOIN sys.schemas s ON s.schema_id = o.schema_id
            WHERE o.type IN ('FN', 'IF', 'TF')
            ORDER BY s.name, o.name
        """)
        return {"ok": True, "database": database, "row_count": len(rows), "rows": rows}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
def get_table_schema(database: str, table: str) -> Dict[str, Any]:
    """看某 DB 內某 table 的欄位 / PK / index / FK。

    參數：
      database  DB 名稱（如 'POSConfig'、'全葳'）
      table     'schema.table' 或單名（預設 schema=dbo）

    回傳：{ok, columns, primary_key, indexes, foreign_keys}
    """
    try:
        schema, tname = db.normalize_two_part_name(table)

        # 欄位（INFORMATION_SCHEMA 對 nvarchar 的 max_length 比 sys.columns 準）
        cols = db.query_all(database, """
            SELECT
              COLUMN_NAME, DATA_TYPE,
              CHARACTER_MAXIMUM_LENGTH AS char_max_len,
              NUMERIC_PRECISION AS num_prec,
              NUMERIC_SCALE AS num_scale,
              IS_NULLABLE,
              COLUMN_DEFAULT,
              ORDINAL_POSITION
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ?
        """, (schema, tname))

        if not cols:
            return {"ok": False, "error": f"找不到 table {schema}.{tname}（DB={database}）"}

        # 主鍵
        pk = db.query_all(database, """
            SELECT TOP 100 kcu.COLUMN_NAME, kcu.ORDINAL_POSITION
            FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc
            JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE kcu
              ON tc.CONSTRAINT_NAME = kcu.CONSTRAINT_NAME
             AND tc.TABLE_SCHEMA = kcu.TABLE_SCHEMA
            WHERE tc.CONSTRAINT_TYPE = 'PRIMARY KEY'
              AND tc.TABLE_SCHEMA = ? AND tc.TABLE_NAME = ?
            ORDER BY kcu.ORDINAL_POSITION
        """, (schema, tname))

        # 索引
        idx = db.query_all(database, """
            SELECT TOP 200 i.name AS index_name, i.type_desc, i.is_unique, i.is_primary_key,
                   STUFF((
                       SELECT ', ' + c.name
                       FROM sys.index_columns ic
                       JOIN sys.columns c
                         ON c.object_id = ic.object_id AND c.column_id = ic.column_id
                       WHERE ic.object_id = i.object_id AND ic.index_id = i.index_id
                       ORDER BY ic.key_ordinal
                       FOR XML PATH('')
                   ), 1, 2, '') AS key_columns
            FROM sys.indexes i
            JOIN sys.objects o ON o.object_id = i.object_id
            JOIN sys.schemas s ON s.schema_id = o.schema_id
            WHERE s.name = ? AND o.name = ? AND i.is_hypothetical = 0
        """, (schema, tname))

        # FK
        fks = db.query_all(database, """
            SELECT TOP 200 fk.name AS fk_name,
                   OBJECT_NAME(fk.parent_object_id) AS parent_table,
                   c1.name AS parent_col,
                   OBJECT_NAME(fk.referenced_object_id) AS ref_table,
                   c2.name AS ref_col
            FROM sys.foreign_keys fk
            JOIN sys.foreign_key_columns fkc ON fkc.constraint_object_id = fk.object_id
            JOIN sys.columns c1 ON c1.object_id = fk.parent_object_id AND c1.column_id = fkc.parent_column_id
            JOIN sys.columns c2 ON c2.object_id = fk.referenced_object_id AND c2.column_id = fkc.referenced_column_id
            JOIN sys.schemas s ON s.schema_id = fk.schema_id
            WHERE s.name = ? AND OBJECT_NAME(fk.parent_object_id) = ?
        """, (schema, tname))

        return {
            "ok": True,
            "database": database,
            "table": f"{schema}.{tname}",
            "columns": cols,
            "primary_key": pk,
            "indexes": idx,
            "foreign_keys": fks,
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
def get_sp_definition(database: str, sp_name: str) -> Dict[str, Any]:
    """看某 DB 內某 stored procedure 的原始定義。

    參數：
      database  DB 名稱
      sp_name   'schema.proc' 或單名（預設 schema=dbo）
    """
    try:
        schema, name = db.normalize_two_part_name(sp_name)
        row = db.query_one(database, """
            SELECT OBJECT_DEFINITION(OBJECT_ID(? + '.' + ?)) AS definition
        """, (schema, name))
        if not row or not row.get("definition"):
            return {"ok": False, "error": f"找不到 SP {schema}.{name}（DB={database}）"}
        return {
            "ok": True,
            "database": database,
            "sp": f"{schema}.{name}",
            "definition": row["definition"],
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
def search_objects(database: str, keyword: str, limit: int = 500) -> Dict[str, Any]:
    """在某 DB 內搜 table / view / SP / function 名稱含關鍵字的物件。

    參數：
      database  DB 名稱
      keyword   搜尋字
      limit     最多回幾筆（預設 500、上限 5000）
    """
    capped = max(1, min(int(limit), 5000))
    try:
        rows = db.query_all(database, f"""
            SELECT TOP {capped} s.name AS schema_name, o.name AS object_name,
                   o.type_desc, o.create_date, o.modify_date
            FROM sys.objects o
            JOIN sys.schemas s ON s.schema_id = o.schema_id
            WHERE o.type IN ('U', 'V', 'P', 'FN', 'IF', 'TF')
              AND o.name LIKE ?
            ORDER BY o.type_desc, o.name
        """, (f"%{keyword}%",))
        return {"ok": True, "database": database, "keyword": keyword,
                "row_count": len(rows), "rows": rows}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
def readonly_query(database: str, sql: str, limit: int = 1000) -> Dict[str, Any]:
    """跑一段 read-only SELECT。owner role 全開、不限業務查什麼。

    安全：
    - SQL 必須以 SELECT 或 WITH ... SELECT 開頭
    - 含 INSERT/UPDATE/DELETE/MERGE/TRUNCATE/DROP/ALTER/CREATE/GRANT/REVOKE/EXEC/EXECUTE 任一個直接拒絕
    - 結果硬限 limit 筆（外層 SELECT TOP）

    參數：
      database  要 SELECT 的 DB
      sql       SQL 文字
      limit     最多回幾筆（預設 1000、上限 100000）
    """
    err = db.validate_read_only_sql(sql)
    if err:
        return {"ok": False, "error": err}
    capped = max(1, min(int(limit), 100000))
    wrapped = f"SELECT TOP {capped} * FROM (\n{sql}\n) AS __cwsoft_subq__"
    try:
        rows = db.query_all(database, wrapped)
        return {
            "ok": True,
            "database": database,
            "row_count": len(rows),
            "limit_applied": capped,
            "rows": rows,
        }
    except Exception as e:
        return {"ok": False, "error": str(e), "sql_attempted": sql[:500]}


# ====================================================================
# Layer 2 — 業務 wrapper
# ====================================================================

@mcp.tool()
def query_points(name: str) -> Dict[str, Any]:
    """查某客戶的目前 POS 點數（仿 sqlgate /query_points）。

    底層：JOIN POSConfig.dbo.分店設定檔 + POSV3shared.dbo.線上付款_已購買授權，
    類別=1 的授權數量總和。

    參數：
      name  客戶名稱（= 該客戶在 SQL Server 上的 DB 名稱）
    """
    sql = """
    SELECT COALESCE(SUM(a.授權數量), 0) AS total_points
    FROM POSV3shared.dbo.線上付款_已購買授權 a
    JOIN POSConfig.dbo.分店設定檔 b
      ON a.分店設定檔主索引 = b.主索引
    WHERE a.授權類別 = 1
      AND b.資料庫名 = ?
    """
    try:
        row = db.query_one("POSConfig", sql, (name,))
        total = int(row["total_points"]) if row and row.get("total_points") is not None else 0
        return {"ok": True, "name": name, "points": total}
    except Exception as e:
        return {"ok": False, "error": str(e), "name": name}


# ====================================================================
# 寫入類 wrapper（單 tool）
# 對應 sqlgate /adjust_points 的 POST。codex 應在呼叫前先 query_points 並等使用者
# 在下一 turn 明確確認、再呼叫本 tool。詳見 AGENTS.md「寫入類確認流程」。
# （兩段式 preview/commit 保留給將來不可逆的破壞性操作、如下架客戶。）
# ====================================================================

_ADJUST_POINTS_UPDATE_SQL = """
UPDATE a SET 授權數量 = 授權數量 + ?
FROM POSV3Shared.dbo.線上付款_已購買授權 a
JOIN POSConfig.dbo.分店設定檔 b
  ON a.分店設定檔主索引 = b.主索引
WHERE 授權類別 = 1 AND b.資料庫名 = ?
"""


@mcp.tool()
@schedulable
def adjust_points(name: str, delta: int) -> Dict[str, Any]:
    """加扣某客戶的 POS 點數（仿 sqlgate /adjust_points 的 POST）。

    !! 呼叫前必做 !!
    1. 先用 `query_points(name)` 確認客戶目前點數
    2. 把「目前 X 點 → 將變 Y 點、確認嗎?」回給使用者
    3. 等使用者在**下一 turn**明確同意（「確認」/「好」/「對」）才呼叫本 tool
    4. 執行完、在 LINE 回覆**結尾**加 `[ACTION] adjust_points(name=..., delta=...) ...` 標記

    參數：
      name   客戶名稱（= 該客戶在 SQL Server 上的 DB 名）
      delta  要加（正）或扣（負）的點數
    """
    try:
        delta_i = int(delta)
    except (TypeError, ValueError):
        return {"ok": False, "error": f"delta 必須是整數、收到 {delta!r}"}
    if not name or not name.strip():
        return {"ok": False, "error": "name 不能空"}

    try:
        with db.connect("POSConfig") as conn:
            cur = conn.cursor()
            cur.execute(_ADJUST_POINTS_UPDATE_SQL, (delta_i, name))
            affected = cur.rowcount
            try:
                conn.commit()
            except Exception:
                pass
    except Exception as e:
        return {"ok": False, "error": str(e), "name": name, "delta": delta_i}

    new_pts = None
    try:
        row = db.query_one("POSConfig", """
            SELECT COALESCE(SUM(a.授權數量), 0) AS total_points
            FROM POSV3shared.dbo.線上付款_已購買授權 a
            JOIN POSConfig.dbo.分店設定檔 b ON a.分店設定檔主索引 = b.主索引
            WHERE a.授權類別 = 1 AND b.資料庫名 = ?
        """, (name,))
        if row and row.get("total_points") is not None:
            new_pts = int(row["total_points"])
    except Exception:
        pass

    return {
        "ok": True,
        "executed": True,
        "name": name,
        "delta": delta_i,
        "affected_rows": affected,
        "new_points": new_pts,
        "note": f"已執行：{name} 加 {delta_i} 點"
                + (f"、目前 {new_pts} 點" if new_pts is not None else ""),
    }


# ====================================================================
# 寫入類 wrapper：簡訊點數加值（單 tool）
# 對應 sqlgate /adjust_sms_points 的 POST。同樣走 AGENTS.md「寫入類確認流程」。
# 注意：跟 adjust_points 是不同 table、不同欄位、參數單位也不同
#   - adjust_points(name, delta)          → delta = 點數
#   - adjust_sms_points(name, amount)     → amount = 金額（元）、內部 ceiling(amount/1.2) 換成點數
# 使用者若沒明確說哪一種、AGENTS.md 規定 codex 必須反問釐清。
# ====================================================================

_ADJUST_SMS_POINTS_UPDATE_SQL = """
UPDATE a SET 剩餘點數 = 剩餘點數 + ?
FROM POSV3Shared.dbo.SMS_客戶點數 a
JOIN POSConfig.dbo.分店設定檔 b
  ON a.客戶分店編號主索引 = b.主索引
WHERE b.資料庫名 = ?
"""

_QUERY_SMS_POINTS_SQL = """
SELECT COALESCE(SUM(a.剩餘點數), 0) AS total_points
FROM POSV3Shared.dbo.SMS_客戶點數 a
JOIN POSConfig.dbo.分店設定檔 b ON a.客戶分店編號主索引 = b.主索引
WHERE b.資料庫名 = ?
"""


@mcp.tool()
def query_sms_points(name: str) -> Dict[str, Any]:
    """查某客戶目前的【簡訊】點數剩餘（仿 sqlgate /query_sms_points）。

    !! 跟 query_points 不同 !!
    query_points → 月租 / 授權類點數（POSV3shared.線上付款_已購買授權、授權類別=1）
    query_sms_points → 簡訊點數（POSV3Shared.SMS_客戶點數、剩餘點數）

    使用者若只說「X 有幾點」未明指、AGENTS.md 規定 codex 要反問是哪一種。

    參數：
      name  客戶名稱（= 該客戶在 SQL Server 上的 DB 名）
    """
    try:
        row = db.query_one("POSConfig", _QUERY_SMS_POINTS_SQL, (name,))
        total = int(row["total_points"]) if row and row.get("total_points") is not None else 0
        return {"ok": True, "name": name, "sms_points": total}
    except Exception as e:
        return {"ok": False, "error": str(e), "name": name}


@mcp.tool()
@schedulable
def adjust_sms_points(name: str, amount: float) -> Dict[str, Any]:
    """依金額加客戶【簡訊】點數（仿 sqlgate /adjust_sms_points 的 POST）。

    !! 重要：參數單位是「金額（元）」、不是點數 !!
    內部換算：add_points = ceiling(amount / 1.2)
    例：amount=2000 → 2000/1.2 = 1666.67 → 加 1667 點
        amount=1200 → 加 1000 點
        amount=120  → 加 100 點
    使用者若直接說「加 N 點」、codex 自己用 amount = N * 1.2 反推金額傳入。

    !! 呼叫前必做（同 adjust_points 規則）!!
    1. 先用 `query_sms_points(name)` 確認客戶目前簡訊點數
    2. 把「目前 X 點、加值 N 元 = 加 M 點 → 將變 Y 點、確認嗎?」回給使用者
    3. 等使用者在**下一 turn**明確同意才呼叫本 tool
    4. 執行完、在 LINE 回覆**結尾**加 `[ACTION] adjust_sms_points(name=..., amount=...) ...` 標記

    參數：
      name    客戶名稱（= DB 名）
      amount  金額（元）、可以是正（加值）或負（扣回）
    """
    if not name or not name.strip():
        return {"ok": False, "error": "name 不能空"}
    try:
        amount_f = float(amount)
    except (TypeError, ValueError):
        return {"ok": False, "error": f"amount 必須是數字、收到 {amount!r}"}

    # ceiling(amount / 1.2)、用整數運算避免浮點誤差
    add_points = int(-(-amount_f / 1.2 // 1)) if amount_f >= 0 else -int(-(amount_f / -1.2 // 1))

    try:
        with db.connect("POSConfig") as conn:
            cur = conn.cursor()
            cur.execute(_ADJUST_SMS_POINTS_UPDATE_SQL, (add_points, name))
            affected = cur.rowcount
            try:
                conn.commit()
            except Exception:
                pass
    except Exception as e:
        return {"ok": False, "error": str(e), "name": name, "amount": amount_f}

    new_pts = None
    try:
        row = db.query_one("POSConfig", _QUERY_SMS_POINTS_SQL, (name,))
        if row and row.get("total_points") is not None:
            new_pts = int(row["total_points"])
    except Exception:
        pass

    return {
        "ok": True,
        "executed": True,
        "name": name,
        "amount": amount_f,
        "add_points": add_points,
        "affected_rows": affected,
        "new_sms_points": new_pts,
        "note": (
            f"已執行：{name} 簡訊點數加值 {amount_f} 元（= {add_points} 點）"
            + (f"、目前 {new_pts} 點" if new_pts is not None else "")
        ),
    }


# ====================================================================
# 寫入類 wrapper：分店新增 / 軟下架（兩個單 tool + 一個 read tool）
# 仿 sqlgate /create_branch + /close_branch 的 SP call + verify 邏輯
#（5/11 加 verify 是為了抓 trigger silent rollback、不能省）
# 兩個都是「可逆」操作：
#  - create_branch 加錯 → close_branch 軟下架即可
#  - close_branch 設「是否已收店=1」、要復原 set 0 即可
# 所以單 tool + AGENTS.md 對話確認流程、不走機制層兩段式。
# ====================================================================


@mcp.tool()
def list_branches(name: str) -> Dict[str, Any]:
    """列某客戶旗下的所有分店、含分店編號 + 是否已收店狀態。

    給 codex 在 create_branch / close_branch 前 reference 用——
    新增前看編號連續性、下架前確認分店編號 + 不是已收店狀態。

    參數：
      name  客戶名（= 該客戶 SQL Server 上的 DB 名、請先用 match_customer_name 校正）

    回傳：
      {"ok": True, "name": ..., "branches": [{"branch_code": int, "shop_name": str, "is_closed": bool}, ...]}
    """
    if not name or not name.strip():
        return {"ok": False, "error": "name 不能空"}
    try:
        rows = db.query_all(name, f"""
            SELECT 分店編號, 店名, ISNULL(是否已收店, 0) AS 是否已收店
            FROM [{name}].dbo.分店
            ORDER BY 分店編號
        """)
    except Exception as e:
        return {"ok": False, "error": f"查分店失敗: {e}（客戶 DB 名是否正確?）", "name": name}
    branches = [
        {
            "branch_code": int(r["分店編號"]) if r.get("分店編號") is not None else None,
            "shop_name": r.get("店名"),
            "is_closed": bool(r.get("是否已收店")),
        }
        for r in rows
    ]
    active = sum(1 for b in branches if not b["is_closed"])
    return {
        "ok": True,
        "name": name,
        "branch_count": len(branches),
        "active_count": active,
        "closed_count": len(branches) - active,
        "branches": branches,
    }


@mcp.tool()
@schedulable
def create_branch(name: str, shop_name: str) -> Dict[str, Any]:
    """新增客戶分店（呼叫 `[各資料庫設定].dbo.CreateBranch` SP + verify）。

    !! 呼叫前必做（同 adjust_points 規則）!!
    1. 用 `match_customer_name(name)` 校正客戶名
    2. 用 `list_branches(name)` 看現有分店、估下一個編號 + 確認店名不重複
    3. 回覆使用者「即將為『X』新增分店『Y』、目前共 N 家、確認嗎?」+ QuickReply [確認|取消]
    4. **等使用者下一 turn 明確同意**才呼本 tool
    5. 結尾加 `[ACTION] create_branch(name=..., shop_name=...) ...` 標記

    參數：
      name       客戶名（= DB 名）
      shop_name  新分店店名

    回傳：成功 = {ok, new_branch_code, ...}；失敗含 verify 抓出的 silent rollback。

    Note: 可逆——加錯了用 `close_branch` 軟下架即可。
    """
    if not name or not name.strip():
        return {"ok": False, "error": "name 不能空"}
    if not shop_name or not shop_name.strip():
        return {"ok": False, "error": "shop_name 不能空"}

    # 預檢 1：客戶存在 + 未停用
    try:
        check = db.query_one("POSConfig", """
            SELECT TOP 1 主索引
            FROM POSConfig.dbo.分店設定檔
            WHERE 資料庫名 = ? AND (停用 = 0 OR 停用 IS NULL)
        """, (name,))
    except Exception as e:
        return {"ok": False, "error": f"客戶存在性檢查失敗: {e}", "name": name}
    if not check:
        return {"ok": False, "error": f"客戶『{name}』不存在或已停用"}

    # 預檢 2：店名是否重複（警告、不阻擋）
    is_dup = False
    try:
        dup = db.query_one(name, f"SELECT TOP 1 1 AS dup FROM [{name}].dbo.分店 WHERE 店名 = ?",
                           (shop_name,))
        is_dup = dup is not None
    except Exception:
        pass

    # 執行 SP（autocommit=True、跨庫呼叫從 master 進）
    try:
        with db.connect("master") as conn:
            cur = conn.cursor()
            cur.execute("EXEC [各資料庫設定].dbo.CreateBranch ?, ?", (name, shop_name))
            row = cur.fetchone()
            if row is None:
                return {"ok": False, "error": "SP 沒回傳結果", "name": name}
            status, branch_code, err_msg = row[0], row[1], row[2]
    except Exception as e:
        return {"ok": False, "error": f"SP 執行失敗: {e}", "name": name, "shop_name": shop_name}

    if status != "OK":
        return {"ok": False, "error": err_msg or f"SP status={status}",
                "name": name, "shop_name": shop_name}

    # verify：獨立 connection 確認 INSERT 真的進去（抓 trigger silent rollback）
    try:
        verify = db.query_one(name,
                              f"SELECT 店名 FROM [{name}].dbo.分店 WHERE 分店編號 = ?",
                              (int(branch_code),))
    except Exception as e:
        return {"ok": False, "error": f"SP 回 OK 但 verify SELECT 失敗: {e}",
                "name": name, "branch_code": branch_code}
    if verify is None:
        return {
            "ok": False,
            "error": f"SP 回 OK 但 verify 找不到編號 {branch_code}（疑似 trigger silent rollback）",
            "name": name, "branch_code": branch_code,
        }

    return {
        "ok": True,
        "executed": True,
        "name": name,
        "shop_name": shop_name,
        "new_branch_code": int(branch_code),
        "duplicate_warning": is_dup,
        "note": (f"已為「{name}」新增分店「{shop_name}」（編號 {branch_code}）"
                 + ("、⚠ 店名重複" if is_dup else "")),
    }


@mcp.tool()
@schedulable
def close_branch(name: str, branch_code: int) -> Dict[str, Any]:
    """**軟下架**客戶分店（set `是否已收店 = 1`、可復原、呼叫 `[各資料庫設定].dbo.CloseBranch` SP + verify）。

    !! 呼叫前必做（同 adjust_points 規則）!!
    1. 用 `match_customer_name(name)` 校正客戶名
    2. 用 `list_branches(name)` 確認分店編號存在 + 不是已收店狀態
    3. 回覆使用者「即將下架『X』的分店『Y』（編號 Z）、確認嗎?」+ QuickReply [確認|取消]
    4. **等使用者下一 turn 明確同意**才呼本 tool
    5. 結尾加 `[ACTION] close_branch(name=..., branch_code=...) ...` 標記

    參數：
      name         客戶名（= DB 名）
      branch_code  分店編號（從 list_branches 拿）

    Note: 可逆——這是「軟下架」、只 set 是否已收店=1、資料還在。要復原把 flag 改回 0 即可。
    """
    if not name or not name.strip():
        return {"ok": False, "error": "name 不能空"}
    try:
        branch_code = int(branch_code)
    except (TypeError, ValueError):
        return {"ok": False, "error": f"branch_code 必須是整數、收到 {branch_code!r}"}

    # 預檢：分店存在 + 不是已下架
    try:
        check = db.query_one(name, f"""
            SELECT 店名, ISNULL(是否已收店, 0) AS 是否已收店
            FROM [{name}].dbo.分店
            WHERE 分店編號 = ?
        """, (branch_code,))
    except Exception as e:
        return {"ok": False, "error": f"分店存在性檢查失敗: {e}",
                "name": name, "branch_code": branch_code}
    if not check:
        return {"ok": False, "error": f"分店編號 {branch_code} 不存在於『{name}』"}
    if check.get("是否已收店"):
        return {"ok": False, "error": f"分店「{check['店名']}」（編號 {branch_code}）已是下架狀態",
                "name": name, "branch_code": branch_code}

    # 執行 SP
    try:
        with db.connect("master") as conn:
            cur = conn.cursor()
            cur.execute("EXEC [各資料庫設定].dbo.CloseBranch ?, ?", (name, branch_code))
            row = cur.fetchone()
            if row is None:
                return {"ok": False, "error": "SP 沒回傳結果", "name": name}
            status, shop_name, err_msg = row[0], row[1], row[2]
    except Exception as e:
        return {"ok": False, "error": f"SP 執行失敗: {e}",
                "name": name, "branch_code": branch_code}

    if status != "OK":
        return {"ok": False, "error": err_msg or f"SP status={status}",
                "name": name, "branch_code": branch_code}

    # verify：獨立 connection 確認 是否已收店 = 1
    try:
        verify = db.query_one(name, f"""
            SELECT 是否已收店 FROM [{name}].dbo.分店 WHERE 分店編號 = ?
        """, (branch_code,))
    except Exception as e:
        return {"ok": False, "error": f"SP 回 OK 但 verify SELECT 失敗: {e}",
                "name": name, "branch_code": branch_code}
    if verify is None or not verify.get("是否已收店"):
        return {
            "ok": False,
            "error": f"SP 回 OK 但 verify 失敗（疑似 trigger silent rollback、編號 {branch_code} 子表狀態異常）",
            "name": name, "branch_code": branch_code,
        }

    return {
        "ok": True,
        "executed": True,
        "name": name,
        "branch_code": branch_code,
        "shop_name": shop_name,
        "note": f"已軟下架「{name}」的分店「{shop_name}」（編號 {branch_code}）、可用 set 是否已收店=0 復原",
    }


# ====================================================================
# 排程管理 — CRUD on todo_items（list / get / reschedule / cancel）
# 配合 @schedulable + todo_worker 一起用：使用者問「我排了什麼」「改一下」
# 「取消」時走這 4 個 tool。本身**不需要** @schedulable（管理 schedule、不是
# 被排程的動作）。詳見 general-task-bot/docs/mcp_todo_worker_開發計畫.md
# ====================================================================


@mcp.tool()
def list_scheduled_actions(
    state: str = "pending", user_id: str = "", limit: int = 20
) -> Dict[str, Any]:
    """列已排程的任務、可 filter by state / user_id。

    參數：
      state    'pending' | 'executed' | 'failed' | 'cancelled' | ''(全部)、預設 'pending'
      user_id  LINE user_id、空字串=不限、預設 ''
      limit    最多回幾筆（預設 20、上限 200）

    回傳：{ok, count, actions: [...]} —— actions 每筆含
      id / run_at / tool_module / tool_func / tool_args_json / note / state /
      executed_at / execution_result

    使用情境：使用者問「我排了什麼?」/「還有什麼待辦?」/「上週做了哪些排程任務?」
    """
    try:
        capped = max(1, min(int(limit), 200))
        rows = query_actions(
            state=state or None,
            user_id=user_id or None,
            limit=capped,
        )
        return {"ok": True, "count": len(rows), "actions": rows}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
def get_scheduled_action(schedule_id: int) -> Dict[str, Any]:
    """查單筆排程任務的完整資料（含 args、note、執行結果等）。

    參數：
      schedule_id  排程 ID（從 list_scheduled_actions 拿）

    回傳：{ok, action: {...}} 或 {ok: False, error: '找不到...'}

    使用情境：
    - 使用者問「第 5 筆是什麼?」/「id=12 那個排程內容?」
    - reschedule / cancel **前**先 get 確認「現在是 X 時間執行 Y、要改 / 取消嗎」
    """
    try:
        row = query_action_by_id(int(schedule_id))
        if row is None:
            return {"ok": False, "error": f"找不到 schedule_id={schedule_id}"}
        return {"ok": True, "action": row}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@mcp.tool()
def reschedule_action(schedule_id: int, new_run_at: str) -> Dict[str, Any]:
    """改某筆 **pending** 排程的執行時間（ISO 8601）。

    !! 呼叫前必做（寫入類確認流程）!!
    1. 用 `get_scheduled_action(schedule_id)` 拿目前資訊（狀態 + 原 run_at + tool）
    2. 確認 state='pending'（其他狀態本 tool 會拒絕、白叫一次）
    3. 回使用者「即將把『X』（編號 N、原 Y 執行）改成 Z、確認嗎?」+ QuickReply [確認|取消]
    4. 等使用者**下一 turn 明確同意**才呼本 tool
    5. 結尾加 `[ACTION] reschedule_action(schedule_id=..., new_run_at=...) ...` 標記

    參數：
      schedule_id  排程 ID
      new_run_at   新執行時間、ISO 8601 格式（例 '2026-05-31T23:59:59'）、必須未來時間

    回傳：{ok, schedule_id, new_run_at, updated_rows}
      updated_rows=0 → 該 id 不存在或非 pending、未改到。
    """
    try:
        rowcount = update_action_run_at(int(schedule_id), new_run_at)
        if rowcount == 0:
            return {
                "ok": False,
                "error": f"schedule_id={schedule_id} 不存在或非 pending 狀態、無法改 run_at",
                "schedule_id": int(schedule_id),
            }
        return {
            "ok": True,
            "executed": True,
            "schedule_id": int(schedule_id),
            "new_run_at": new_run_at,
            "updated_rows": rowcount,
            "note": f"已將排程 id={schedule_id} 的 run_at 改為 {new_run_at}",
        }
    except ValueError as e:
        return {
            "ok": False,
            "error": str(e),
            "schedule_id": schedule_id,
            "new_run_at": new_run_at,
        }
    except Exception as e:
        return {"ok": False, "error": f"改 run_at 失敗: {e}", "schedule_id": schedule_id}


@mcp.tool()
def cancel_scheduled_action(schedule_id: int, reason: str = "") -> Dict[str, Any]:
    """**軟取消**某筆 pending 排程（set state='cancelled'、保留 row 做 audit）。

    !! 呼叫前必做（寫入類確認流程）!!
    1. 用 `get_scheduled_action(schedule_id)` 拿目前資訊
    2. 確認 state='pending'（其他狀態本 tool 會拒絕）
    3. 回使用者「即將取消排程『X』（編號 N、原排 Y 執行）、確認嗎?」+ QuickReply [確認|取消]
    4. 等使用者**下一 turn 明確同意**才呼本 tool
    5. 結尾加 `[ACTION] cancel_scheduled_action(schedule_id=..., reason=...) ...` 標記

    參數：
      schedule_id  排程 ID
      reason       取消理由（選填、寫進 execution_result 做 audit）

    Note: 軟取消、不真的 DELETE row、保留 audit。要復原請直接 UPDATE db（目前無復原 tool）。
    """
    try:
        rowcount = cancel_action_in_db(int(schedule_id), reason or "")
        if rowcount == 0:
            return {
                "ok": False,
                "error": f"schedule_id={schedule_id} 不存在或非 pending 狀態、無法取消",
                "schedule_id": int(schedule_id),
            }
        return {
            "ok": True,
            "executed": True,
            "schedule_id": int(schedule_id),
            "cancelled_rows": rowcount,
            "reason": reason,
            "note": f"已取消排程 id={schedule_id}" + (f"（理由: {reason}）" if reason else ""),
        }
    except Exception as e:
        return {"ok": False, "error": f"取消失敗: {e}", "schedule_id": schedule_id}


if __name__ == "__main__":
    mcp.run()
