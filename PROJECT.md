# PROJECT.md — cwsoft-sqlserver-mcp

## 這個專案是什麼

CWSoft 公司 SQL Server 的 **MCP server**——讓 codex / Claude / Cursor 等 agent 工具
透過 MCP 協定直接 query / mutate 公司 DB，取代 sqlgate HTTP 中介層。

每個 tool 直接 pyodbc 連 MSSQL、不再走 HTTP / 不再走 shell exec。

---

## 部署方式

```
src/cwsoft_sqlserver_mcp/server.py   ← FastMCP 入口
```

啟動：
```bash
cd C:\Users\pos\cwsoft-sqlserver-mcp\src
python -m cwsoft_sqlserver_mcp.server
```

實際使用：codex 透過 `~/.codex/config.toml` 的 `[mcp_servers.cwsoft_sqlserver]` 自動 spawn、
不用人手動跑。

---

## 關鍵檔案

| 檔案 | 說明 |
|---|---|
| `src/cwsoft_sqlserver_mcp/server.py` | FastMCP 入口、註冊所有 tool |
| `src/cwsoft_sqlserver_mcp/db.py` | pyodbc 連線管理 + DbIntrospector class |
| `src/cwsoft_sqlserver_mcp/tools/introspect.py` | Layer 1：通用唯讀 schema 工具 |
| `src/cwsoft_sqlserver_mcp/tools/query.py` | Layer 2：業務 wrapper（query_points 等）|
| `.env` | DB 連線設定（MSSQL_*，不進 git）|

---

## 架構核心：兩層 tool

### Layer 1：通用唯讀（從 cwsoft-super-manager 的 db_introspect.py 提取）

| Tool | 對應 db_introspect.py 命令 |
|---|---|
| `ping` | `ping` |
| `list_databases` | （新加）|
| `get_table_schema(db, table)` | `table` |
| `get_sp_definition(db, sp_name)` | `proc` |
| `search_objects(db, keyword)` | `search` |
| `readonly_query(db, sql)` | `query` |

### Layer 2：業務 wrapper（漸進補完 sqlgate 22 個 endpoint）

對齊 `cwsoft-aquan-manager/config/mission_pos_dev.json` 的 task 設計。
唯讀類先做（query_points / query_credentials / query_sms_points / company_name / region_customers / get_intransit_feature）；
寫入類晚做、要對齊 sqlgate 的 GET preview / POST confirm 流程。

---

## 已知設計取捨

### `MSSQL_DATABASE` 不固定一個

- sqlgate / db_introspect 都把 `MSSQL_DATABASE` 寫在 .env、conn 之後是固定 DB
- 本專案 conn 物件**每次 tool call 動態切 DB**（用 `USE [db_name]` 或重連）
- 因為阿全要能在「全葳查點」「佳展查密碼」「全紘出報價」之間自由切

### codex 要 `--dangerously-bypass-approvals-and-sandbox` 才能 spawn 我

- Windows codex sandbox + MCP server subprocess spawn = DLL init failed（0xC0000142）
- 跟 cwsoft-aquan-manager 那邊 cwsoft_ai_tools 同一個踩坑、同個解
- 安全靠：MCP tool 自己做 read-only 驗證 + 業務 wrapper 限縮，不靠 OS sandbox

### 共存策略

| 階段 | sqlgate | cwsoft-sqlserver-mcp |
|---|---|---|
| 現在 | gtb.py / GTP / POS button 用 | gtb_codex.py（阿全 codex 版）用 |
| 中期 | 不動 | 補完 Layer 2、阿全 codex 全面接管 |
| 長期 | 對外服務的角色保留 | agent 工具統一走 MCP |

---

## 開發習慣

- 新增 tool 一律加 docstring（codex 看的就是這個）
- 業務 tool 「該看誰的資料」由 caller 提供 `db` 參數明示；不從什麼 session principal 推（principal 機制晚一輪做、見 general-task-bot/docs/mcp_principal_開發計畫.md）
- 寫入類 tool 要拆兩段（preview / confirm）保留 sqlgate 對應流程
- 重要 SP/table 文件已在 `cwsoft-ai-customer-service/kb-engineer/`、不要重複寫

---

## 跟其他專案的關係

| 專案 | 關係 |
|---|---|
| **cwsoft-sqlgate** | 對等的 HTTP 版本、雙路徑共存 |
| **cwsoft-super-manager/tools/db_introspect.py** | 本專案 Layer 1 的源頭、CLI 版繼續存在給人手動用 |
| **cwsoft-aquan-manager** | 阿全 LINE bot 的設定 / log 目錄 |
| **general-task-bot/tools/cwsoft_ai_tools** | 同樣是 MCP server、但管「檔案 / doc」視角；跟本專案互補 |
| **cwsoft-ai-customer-service/kb-engineer/** | DB schema 文件源頭、AGENTS.md 會指向那邊 |
