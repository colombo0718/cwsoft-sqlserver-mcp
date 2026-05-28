# cwsoft-sqlserver-mcp

CWSoft 公司 SQL Server 的 MCP server——讓 codex / Claude / Cursor 等 agent 工具
透過 MCP 協定直接查 / 改公司資料庫，取代過往透過 sqlgate HTTP 中介層的方式。

---

## 為什麼存在這個專案

公司資料庫操作以前有兩條路：
1. **sqlgate**（Flask + REST endpoint）：給對外服務用（gtb.py / GTP / POS button）
2. **db_introspect.py**（CLI 唯讀工具）：給 codex 走 shell 探 schema 用

兩條路各有限制：sqlgate 的 HTTP 介面對 codex/MCP 不直覺；db_introspect 走 shell exec
在 Windows codex sandbox 下會踩 DLL bug。

`cwsoft-sqlserver-mcp` 把這兩條合成一條 MCP server，**直接用 pyodbc 連 SQL Server**、
codex 透過 MCP 原生協定呼叫、不再走 HTTP / 不再走 shell exec。

---

## 工具分層

### Layer 1：通用唯讀（schema 探索 + 自由 SELECT）

| Tool | 用途 |
|---|---|
| `ping` | 連線健康度檢查 |
| `list_databases` | 列所有 user database |
| `get_table_schema(db, table)` | 看 table 結構 + 索引 + FK |
| `get_sp_definition(db, sp_name)` | 看 stored procedure 原碼 |
| `search_objects(db, keyword)` | 在指定 DB 搜 table/SP/function 含關鍵字 |
| `readonly_query(db, sql)` | 跑任意 read-only SELECT |

### Layer 2：業務 wrapper（漸進補完、跟 sqlgate 22 個對齊）

第一輪：`query_points` 起手。之後依需求補。

---

## 環境設定

`.env` 同 `cwsoft-super-manager/tools/db_introspect.py` 慣例：

```
MSSQL_SERVER=...
MSSQL_USERNAME=...
MSSQL_PASSWORD=...
MSSQL_DRIVER=ODBC Driver 17 for SQL Server
```

> `MSSQL_DATABASE` 不再固定一個——每個 tool 接受 `db` 參數動態切換。

---

## 啟動

```bash
# 手動測試（不透過 codex）
cd src
python -m cwsoft_sqlserver_mcp.server
```

正式使用是 codex 自動 spawn——詳見 `~/.codex/config.toml` 的
`[mcp_servers.cwsoft_sqlserver]` 設定。

---

## 跟其他 cwsoft 系統的關係

| 服務 | 用什麼 DB 介面 |
|---|---|
| **gtb_codex.py**（阿全 LINE bot） | **走 cwsoft-sqlserver-mcp**（本專案）|
| 未來客服 codex AI | 走 cwsoft-sqlserver-mcp |
| gtb.py（阿全 prod）| 仍透過 sqlgate（暫不動，雙路徑共存）|
| GTP（任務型 chatbot） | 仍透過 sqlgate |
| 羿宏 POS 按鈕線 | 仍透過 sqlgate |
| codex 進 cwsoft-pos VB.NET repo | 仍可走 super-manager 的 db_introspect.py（命令列），或改走本 MCP |

長期方向：所有 agent 工具統一走 MCP；sqlgate 對外服務的角色繼續存在。

---

## DB 知識庫文件位置

完整的表 / SP / 排查場景文件已由人手整理：

```
C:\Users\pos\Desktop\cwsoft-ai-customer-service\kb-engineer\
├── POSConfig_資料庫說明.md          ← 設定中心 + 認證入口
├── 各資料庫設定_資料庫說明.md         ← 維運後台（建庫/備份/還原/工作佇列）
├── POSV3shared_資料庫說明.md         ← 全公司共享資料、商品公版
├── POSV3Promo_資料庫說明.md          ← 電信促銷
├── AVList_資料庫說明.md
├── 客戶_資料庫說明.md                ← 167 個客戶 DB 的通用結構（269 表 / 478 SP）
├── form_sp_mapping.md                ← WinForms .vb 對應 SP
└── gap_analysis.md                   ← 各客戶 DB 與 POSV3測試專用 的差異分析
```

codex 想知道某個 SP/table 做什麼、**先讀這些 doc** 再決定要不要查 DB。
