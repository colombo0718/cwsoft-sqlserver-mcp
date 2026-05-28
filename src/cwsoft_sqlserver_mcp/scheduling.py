"""
scheduling.py — @schedulable decorator + todo_list.db 寫入 helper

讓寫入類 MCP function 自動支援 optional `run_at` 參數：
- 沒傳 run_at → 立即執行原 function
- 傳了 ISO 8601 字串 → 寫進 todo_list.db、todo_worker 到時間 import + call

設計理由跟對比 universal `schedule_action` meta-MCP 詳見：
general-task-bot/docs/mcp_todo_worker_開發計畫.md § 2.3 / § 4

使用方式（裝飾順序：@mcp.tool() 在外、@schedulable 在內）：

    @mcp.tool()
    @schedulable
    def close_branch(name: str, branch_code: int) -> dict:
        ...  # 純執行邏輯、不必管 run_at

codex 端用法：
    close_branch(name="鑫盛", branch_code=4)                                # 立即
    close_branch(name="鑫盛", branch_code=4, run_at="2026-05-31T23:59:59")  # 排程
"""
from __future__ import annotations

import functools
import inspect
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict


# todo_list.db 在 general-task-bot/ 底下（gtb_codex / todo_worker 同層）
TODO_DB_PATH = Path(r"C:\Users\pos\Desktop\general-task-bot\todo_list.db")


def schedulable(func: Callable) -> Callable:
    """裝飾寫入類 MCP function、自動支援 run_at + note 參數。

    使用時搭配 @mcp.tool() 一起、順序：

        @mcp.tool()           # 外
        @schedulable          # 內（先包裝邏輯、再給 MCP 註冊）
        def close_branch(name, branch_code) -> dict:
            ...

    呼叫時：
        f(name="X", branch_code=4)                            → 立即執行（呼原 func）
        f(name="X", branch_code=4, run_at="2026-...")         → 排程、回 {ok, scheduled, schedule_id}
        f(name="X", branch_code=4, run_at="...", note="...")  → 同上、note 寫進 db audit 用

    安全：
        - run_at 必須是未來時間（過去時間直接 ok=False、不入庫）
        - run_at 格式錯（非 ISO 8601）直接 ok=False
        - tool_args 由 inspect.signature 從原 function 抽、type safety 走 Python signature
    """
    sig = inspect.signature(func)
    func_module = func.__module__
    func_name = func.__name__

    # 覆寫 wrapper 的 __signature__、讓 MCP 自動 discover 時看到 run_at + note 兩個 kwarg
    # functools.wraps 預設會設 wrapper.__wrapped__=func、inspect.signature 看 __wrapped__
    # 拿到原 sig（不含 run_at）、MCP advertise 的 tool schema 因此沒 run_at——所以要強制覆寫
    orig_params = list(sig.parameters.values())
    extra_params = [
        inspect.Parameter("run_at", inspect.Parameter.KEYWORD_ONLY,
                          default=None, annotation=str),
        inspect.Parameter("note", inspect.Parameter.KEYWORD_ONLY,
                          default="", annotation=str),
    ]
    # 原參數若已有 **kwargs、把 extras 插在它前；否則直接 append
    if orig_params and orig_params[-1].kind == inspect.Parameter.VAR_KEYWORD:
        new_params = orig_params[:-1] + extra_params + [orig_params[-1]]
    else:
        new_params = orig_params + extra_params
    new_sig = sig.replace(parameters=new_params)

    @functools.wraps(func)
    def wrapper(*args, run_at: str = None, note: str = "", user_id: str = "", **kwargs):
        if not run_at:
            return func(*args, **kwargs)

        # 驗 ISO 8601 格式
        try:
            run_at_dt = datetime.fromisoformat(run_at)
        except (ValueError, TypeError):
            return {
                "ok": False,
                "error": f"run_at 必須是 ISO 8601 格式（例 '2026-05-31T23:59:59'）、收到 {run_at!r}",
            }

        # 驗未來時間
        if run_at_dt <= datetime.now():
            return {
                "ok": False,
                "error": f"run_at 必須是未來時間（收到 {run_at}、現在 {datetime.now().isoformat(timespec='seconds')}）",
            }

        # 組 args dict（位置參數對應到 signature）
        try:
            bound = sig.bind(*args, **kwargs)
            bound.apply_defaults()
            all_args = dict(bound.arguments)
        except TypeError as e:
            return {"ok": False, "error": f"參數綁定失敗: {e}"}

        # 序列化 args（驗 JSON-serializable）
        try:
            args_json = json.dumps(all_args, ensure_ascii=False, default=str)
        except (TypeError, ValueError) as e:
            return {"ok": False, "error": f"參數無法序列化為 JSON: {e}"}

        # 寫進 db
        try:
            schedule_id = _insert_scheduled(
                user_id=user_id,
                run_at=run_at,
                tool_module=func_module,
                tool_func=func_name,
                tool_args_json=args_json,
                note=note,
            )
        except Exception as e:
            return {"ok": False, "error": f"排程寫入 db 失敗: {e}"}

        return {
            "ok": True,
            "scheduled": True,
            "schedule_id": schedule_id,
            "run_at": run_at,
            "tool_func": func_name,
            "tool_args": all_args,
            "note": note,
            "message": f"已排程 {run_at} 執行 {func_name}({all_args})",
        }

    # 覆寫 signature 讓 MCP 看到 run_at + note
    wrapper.__signature__ = new_sig
    # marker、worker 可以反查（debug 用）
    wrapper.__wrapped_by_schedulable__ = True
    return wrapper


def _insert_scheduled(
    user_id: str,
    run_at: str,
    tool_module: str,
    tool_func: str,
    tool_args_json: str,
    note: str = "",
) -> int:
    """寫一筆 row 進 todo_items、回 schedule_id（lastrowid）。"""
    conn = sqlite3.connect(TODO_DB_PATH)
    try:
        cur = conn.execute(
            """
            INSERT INTO todo_items
                (user_id, created_at, run_at, tool_module, tool_func, tool_args_json,
                 user_text, note, state)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')
            """,
            (
                user_id,
                datetime.now().isoformat(timespec="seconds"),
                run_at,
                tool_module,
                tool_func,
                tool_args_json,
                "",  # user_text 暫不用、保留欄
                note,
            ),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


# ========================================================================
# CRUD helpers for managing existing scheduled actions（list / get / update / cancel）
# 由 server.py 的 list_scheduled_actions / get_scheduled_action /
# reschedule_action / cancel_scheduled_action MCP tool 使用
# ========================================================================


def query_actions(state: str = None, user_id: str = None, limit: int = 20) -> list[dict]:
    """列 todo_items rows、optional filter by state / user_id。回 list of dict。"""
    where = []
    args: list = []
    if state:
        where.append("state = ?")
        args.append(state)
    if user_id:
        where.append("user_id = ?")
        args.append(user_id)
    where_clause = ("WHERE " + " AND ".join(where)) if where else ""
    args.append(int(limit))

    conn = sqlite3.connect(TODO_DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f"""
            SELECT id, user_id, created_at, run_at, tool_module, tool_func,
                   tool_args_json, note, state, executed_at, execution_result
            FROM todo_items
            {where_clause}
            ORDER BY run_at, id
            LIMIT ?
            """,
            args,
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def query_action_by_id(schedule_id: int) -> dict | None:
    """單筆查詢、回 dict 或 None。"""
    conn = sqlite3.connect(TODO_DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM todo_items WHERE id = ?", (int(schedule_id),)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def update_action_run_at(schedule_id: int, new_run_at: str) -> int:
    """改 pending 排程的 run_at、驗未來時間。回 rowcount。"""
    new_dt = datetime.fromisoformat(new_run_at)  # raises ValueError if invalid
    if new_dt <= datetime.now():
        raise ValueError(
            f"new_run_at 必須是未來時間（收到 {new_run_at}、現在 {datetime.now().isoformat(timespec='seconds')}）"
        )

    conn = sqlite3.connect(TODO_DB_PATH)
    try:
        cur = conn.execute(
            """
            UPDATE todo_items
            SET run_at = ?
            WHERE id = ? AND state = 'pending'
            """,
            (new_run_at, int(schedule_id)),
        )
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def cancel_action_in_db(schedule_id: int, reason: str = "") -> int:
    """軟刪除：set state='cancelled'、不真 DELETE row、保留 audit。回 rowcount。"""
    conn = sqlite3.connect(TODO_DB_PATH)
    try:
        result_json = json.dumps(
            {"cancelled": True, "reason": reason}, ensure_ascii=False
        )
        cur = conn.execute(
            """
            UPDATE todo_items
            SET state = 'cancelled', executed_at = ?, execution_result = ?
            WHERE id = ? AND state = 'pending'
            """,
            (datetime.now().isoformat(timespec="seconds"), result_json, int(schedule_id)),
        )
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()
