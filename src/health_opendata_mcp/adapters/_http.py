"""adapters 共用的預設 async HTTP getter(DI 預設值;測試注入 fake)。"""
from __future__ import annotations

import os

import httpx

from health_opendata_mcp.contracts import BlockedError

_BLOCKED_STATUS = {403, 429}

# 回應讀取上限。原本直接取 resp.content,httpx 會把整份 body 讀進記憶體後才
# 交給呼叫端 —— 上游(或其重導向目標)回傳超大檔時,單次同步即可耗盡記憶體
# (CWE-400)。兩個姊妹專案已各自設上限(g0VMCP cf_http 8MB、
# opendataCampus safe_http 5MB),本專案的共用 getter 先前漏掉。
#
# 預設值取得較寬鬆:本 getter 服務的是「全國」半月 PCC XML 與健保署資料集等
# 批次開放資料檔,遠大於前述兩專案所抓的單頁 HTML。128MB 仍遠高於這類檔案的
# 實際大小,但把「無上限」收斂為「有上限」。
#
# 待確認:本次稽核環境的 egress proxy 封鎖 web.pcc.gov.tw / info.nhi.gov.tw,
# 無法實測半月檔實際位元組數。故保留 HCMCP_MAX_RESPONSE_BYTES 環境變數,
# 日後若真有來源檔超出預設值,維運端可調高而不需改程式。
_DEFAULT_MAX_RESPONSE_BYTES = 128 * 1024 * 1024


def max_response_bytes() -> int:
    """回應上限(位元組);可由 HCMCP_MAX_RESPONSE_BYTES 覆寫。

    值無法解析或非正數時回預設值 —— 設錯環境變數不應等於關閉護欄。
    """
    raw = os.environ.get("HCMCP_MAX_RESPONSE_BYTES")
    if raw:
        try:
            parsed = int(raw)
        except ValueError:
            return _DEFAULT_MAX_RESPONSE_BYTES
        if parsed > 0:
            return parsed
    return _DEFAULT_MAX_RESPONSE_BYTES


class ResponseTooLargeError(RuntimeError):
    """回應超出位元組上限。

    刻意不繼承 BlockedError:pipeline 收到 BlockedError 會 break 掉該來源
    剩餘的 ref(視為「被限流,應退避」)。單一檔案異常巨大不是限流訊號,
    其餘半月檔仍應照常匯入,故走 pipeline 的單 ref 容錯路徑(記錄錯誤後
    繼續下一個 ref)。
    """


async def _read_capped(resp: httpx.Response, url: str, max_bytes: int) -> bytes:
    """串流讀取 body,累計超量即中止 —— 不是讀完才檢查。

    Content-Length 若已宣告超量則連下載都不開始。
    """
    declared = resp.headers.get("Content-Length")
    if declared and declared.isdigit() and int(declared) > max_bytes:
        raise ResponseTooLargeError(
            f"response exceeds {max_bytes} bytes (declared): {url}"
        )

    chunks: list[bytes] = []
    total = 0
    async for chunk in resp.aiter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise ResponseTooLargeError(f"response exceeds {max_bytes} bytes: {url}")
        chunks.append(chunk)
    return b"".join(chunks)


async def default_http_get(url: str) -> bytes:
    max_bytes = max_response_bytes()
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        # 手動跟隨重導向:httpx 的自動跟隨會先把中繼回應的 body 緩衝起來,
        # 等於繞過本函式的上限(姊妹專案 opendataCampus safe_http 已記錄同一陷阱)。
        # 故逐跳 stream,未讀即關閉中繼 body,只對最終回應做受控讀取。
        request = client.build_request("GET", url)
        redirects_used = 0
        while True:
            resp = await client.send(request, stream=True, follow_redirects=False)
            if resp.next_request is None:
                break
            next_request = resp.next_request
            await resp.aclose()
            redirects_used += 1
            if redirects_used > client.max_redirects:
                raise httpx.TooManyRedirects(
                    "Exceeded maximum allowed redirects.", request=request
                )
            request = next_request
        try:
            if resp.status_code in _BLOCKED_STATUS:
                raise BlockedError(f"blocked ({resp.status_code}): {url}")
            resp.raise_for_status()
            return await _read_capped(resp, url, max_bytes)
        finally:
            await resp.aclose()
