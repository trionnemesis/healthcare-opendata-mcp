"""唯讀查詢執行 — query_rows 深度防禦第二層。

第一層(query_guard)擋語法;本層以四道機制守執行面:
1. mode=ro URI 連線 — 物理上不可寫
2. sqlite authorizer 白名單 — 僅允許讀單一物化表,跨表子查詢一律 DENY
3. progress handler 步數上限 — 防失控查詢吃資源
4. SQLITE_LIMIT_LENGTH + 累計位元組預算 — 防「步數少但記憶體巨大」的查詢

第 3 道以 VM 步數計量,擋不住 randomblob()/zeroblob() 這類「一步配置
數百 MB」的放大器:authorizer 的 SQLITE_FUNCTION 分支僅拒 load_extension,
其餘純量函式一律放行,故 columns=["randomblob(1e8)"] 可在數步內要求
rows x 100MB 記憶體(實測 400 列 x 10MB = 4GB,峰值 RSS 4.2GB),
足以把容器推過 memory limit 觸發 OOMKill。第 4 道因此在引擎層設上限,
而非逐一黑名單函式名稱 — 新放大器(hex()、printf()、未來內建函式)
無須更新名單即被同一道上限涵蓋。

同步 sqlite3(非 aiosqlite):authorizer/progress handler 需要原生連線,
呼叫端以 asyncio.to_thread 包裝。
"""
from __future__ import annotations

import sqlite3

from health_opendata_mcp.contracts import QueryResult

# progress handler 每 granularity 個 VM 步呼叫一次;超過 invocations 上限即中斷
_PROGRESS_GRANULARITY = 100_000
_MAX_PROGRESS_INVOCATIONS = 500  # ≈ 5 千萬 VM 步

# 單一值位元組上限。開放資料欄位實際為 CSV 短字串(數十~數百 bytes),
# 1MB 高出正常值數個數量級,卻讓 randomblob()/zeroblob() 等放大器在引擎層
# 就拿不到記憶體(SQLite 直接回 "string or blob too big")。
_MAX_VALUE_BYTES = 1024 * 1024

# 整份結果集的累計上限。單值上限無法約束「列數 x 單值」的乘積
# (400 列 x 1MB = 400MB,仍超過部署的 512Mi memory limit),
# 故逐列累加並在超出預算時中止 — 不是把整份結果讀完才檢查。
_MAX_TOTAL_BYTES = 64 * 1024 * 1024


class QueryDeniedError(RuntimeError):
    """查詢觸及白名單外的資源或超出資源上限,被執行層拒絕。"""


def _value_bytes(value) -> int:
    """估算單一欄位值佔用的位元組(str 以 UTF-8 最壞情況計)。"""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return len(value)
    if isinstance(value, str):
        return len(value) * 4
    return 8


def _fetch_bounded(cur) -> list:
    """逐列取出並累計位元組,超出 _MAX_TOTAL_BYTES 即中止。

    取代 fetchall():後者先把整份結果集物化到記憶體,預算檢查就永遠
    晚於記憶體已經吃掉的那一刻。
    """
    rows: list = []
    total = 0
    for row in cur:
        total += sum(_value_bytes(v) for v in row)
        if total > _MAX_TOTAL_BYTES:
            raise QueryDeniedError(
                f"查詢結果超出 {_MAX_TOTAL_BYTES} 位元組預算,已中止"
            )
        rows.append(row)
    return rows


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
        conn.set_authorizer(_make_authorizer(allowed_table))
        # 引擎層單值上限:放大器函式在配置記憶體前就被 SQLite 拒絕
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _MAX_VALUE_BYTES)
        invocations = 0

        def _progress() -> int:
            nonlocal invocations
            invocations += 1
            return 1 if invocations > _MAX_PROGRESS_INVOCATIONS else 0

        conn.set_progress_handler(_progress, _PROGRESS_GRANULARITY)

        try:
            cur = conn.execute(sql)
            rows = _fetch_bounded(cur)
        except sqlite3.DatabaseError as exc:
            msg = str(exc).lower()
            if "not authorized" in msg or "prohibited" in msg:
                raise QueryDeniedError(f"查詢觸及白名單外的資源: {exc}") from exc
            if "interrupted" in msg:
                raise QueryDeniedError("查詢超出步數上限,已中斷") from exc
            # SQLITE_TOOBIG:單值超過 _MAX_VALUE_BYTES。對呼叫端是「查詢被拒」
            # 而非伺服器內部錯誤,故與其他護欄一致回 QueryDeniedError。
            if "too big" in msg:
                raise QueryDeniedError(
                    f"查詢產生的單一欄位值超出 {_MAX_VALUE_BYTES} 位元組上限"
                ) from exc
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
