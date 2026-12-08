"""唯讀查詢執行 — query_rows 深度防禦第二層。

第一層(query_guard)擋語法;本層以四道機制守執行面:
1. mode=ro URI 連線 — 物理上不可寫
2. sqlite authorizer 白名單 — 僅允許讀單一物化表,跨表子查詢一律 DENY
3. progress handler 步數上限 — 防失控查詢吃資源
4. SQLITE_LIMIT_LENGTH 值長度上限 — 防單步大量配置記憶體(見下)

同步 sqlite3(非 aiosqlite):authorizer/progress handler 需要原生連線,
呼叫端以 asyncio.to_thread 包裝。
"""
from __future__ import annotations

import sqlite3

from health_opendata_mcp.contracts import QueryResult

# progress handler 每 granularity 個 VM 步呼叫一次;超過 invocations 上限即中斷
_PROGRESS_GRANULARITY = 100_000
_MAX_PROGRESS_INVOCATIONS = 500  # ≈ 5 千萬 VM 步

# 單一字串/blob 值的位元組上限(CWE-400 / CWE-770)。
#
# progress handler 擋的是「VM 步數」,但配置型內建函式一步就能要走大量記憶體,
# 因此從步數護欄底下穿過去。query_rows 的 where/columns 是呼叫端可控的 SQL
# 片段(見 server.py 的工具說明),故 `where="length(randomblob(500000000))>0"`
# 這類片段只需一次工具呼叫:實測 RSS 增加約 954 MiB、耗時 1.76s,且完全不觸發
# progress handler(deploy/k8s/deployment.yaml 的 memory limit 為 512Mi → OOMKill)。
# 配置量還會隨 limit 逐列放大(實測 20MB blob:limit=1 → 0.07s,limit=50 → 1.42s)。
#
# SQLite 自己的 SQLITE_LIMIT_LENGTH 預設為 1,000,000,000(1 GB),是 SQLite
# 原生、purpose-built 的護欄:超限直接回 "string or blob too big",不先配置記憶體。
# 16 MiB 遠高於任何政府開放資料的單格值(payload 為單筆記錄的 JSON,實際為 KB 級),
# 故不影響任何正常查詢;僅攔截刻意要求超大值的查詢。
_MAX_VALUE_BYTES = 16 * 1024 * 1024

# 組出的 SQL 文字長度上限。where/columns 未在服務層限長時,單次呼叫可送進
# MB 級片段讓解析器與正規表達式空轉;SQLite 預設同為 1,000,000,000。
# 1 MiB 遠高於任何人工或 LLM 產生的合理 WHERE 片段。
_MAX_SQL_BYTES = 1024 * 1024


class QueryDeniedError(RuntimeError):
    """查詢觸及白名單外的資源或超出資源上限,被執行層拒絕。"""


def _make_authorizer(allowed_table: str):
    def authorize(action: int, arg1, arg2, db_name, trigger) -> int:
        if action == sqlite3.SQLITE_SELECT:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            return (
                sqlite3.SQLITE_OK if arg1 == allowed_table else sqlite3.SQLITE_DENY
            )
        if action == sqlite3.SQLITE_FUNCTION:
            if (arg2 or "").lower() == "load_extension":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    return authorize


def execute_readonly(
    db_path: str, allowed_table: str, sql: str, effective_limit: int
) -> QueryResult:
    """執行 build_select 組出的 SQL(LIMIT=effective_limit+1)並偵測截斷。"""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        # 值長度/SQL 長度上限必須在 execute 之前設定(見模組 docstring 第 4 點)。
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _MAX_VALUE_BYTES)
        conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, _MAX_SQL_BYTES)
        conn.set_authorizer(_make_authorizer(allowed_table))
        invocations = 0

        def _progress() -> int:
            nonlocal invocations
            invocations += 1
            return 1 if invocations > _MAX_PROGRESS_INVOCATIONS else 0

        conn.set_progress_handler(_progress, _PROGRESS_GRANULARITY)

        try:
            cur = conn.execute(sql)
            rows = cur.fetchall()
        except sqlite3.DatabaseError as exc:
            msg = str(exc).lower()
            if "not authorized" in msg or "prohibited" in msg:
                raise QueryDeniedError(f"查詢觸及白名單外的資源: {exc}") from exc
            if "interrupted" in msg:
                raise QueryDeniedError("查詢超出步數上限,已中斷") from exc
            # SQLITE_TOOBIG:觸及 _MAX_VALUE_BYTES / _MAX_SQL_BYTES。與步數上限
            # 同屬資源護欄,故映射到同一個例外型別,讓服務層的錯誤契約保持一致
            # (QueryDeniedError → ValueError),而非讓原生 sqlite3 例外外漏。
            if "too big" in msg or "too long" in msg:
                raise QueryDeniedError("查詢超出單一值或 SQL 長度上限") from exc
            raise

        columns = tuple(d[0] for d in (cur.description or ()))
        truncated = len(rows) > effective_limit
        return QueryResult(
            columns=columns,
            rows=tuple(tuple(r) for r in rows[:effective_limit]),
            truncated=truncated,
        )
    finally:
        conn.close()
