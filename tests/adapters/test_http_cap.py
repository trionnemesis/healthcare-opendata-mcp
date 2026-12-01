"""共用 HTTP getter 的回應位元組上限(CWE-400 回歸)。

原本 default_http_get 直接回 resp.content,httpx 會把整份 body 讀進記憶體後
才交給呼叫端;上游(或其重導向目標)回傳超大檔時,單次 hcmcp-sync 即可
耗盡記憶體。兩個姊妹專案(g0VMCP cf_http 8MB、opendataCampus safe_http 5MB)
已各自設上限,本專案的共用 getter 先前漏掉。
"""
import httpx
import pytest

from health_opendata_mcp.adapters import _http
from health_opendata_mcp.adapters._http import (
    ResponseTooLargeError,
    default_http_get,
    max_response_bytes,
)
from health_opendata_mcp.contracts import BlockedError


def _patch_transport(monkeypatch, handler):
    """讓 default_http_get 內部建立的 AsyncClient 走 MockTransport。"""
    original = httpx.AsyncClient.__init__

    def patched(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        original(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", patched)


class TestResponseCap:
    async def test_declared_content_length_over_cap_rejected(self, monkeypatch):
        # Content-Length 已宣告超量 → 連 body 都不該開始下載
        monkeypatch.setenv("HCMCP_MAX_RESPONSE_BYTES", "1000")
        _patch_transport(
            monkeypatch,
            lambda r: httpx.Response(
                200, headers={"Content-Length": "999999"}, content=b"x" * 999999
            ),
        )
        with pytest.raises(ResponseTooLargeError):
            await default_http_get("https://example.invalid/big.xml")

    async def test_streamed_body_over_cap_rejected(self, monkeypatch):
        # 未宣告 Content-Length 時,串流累計超量仍須中止
        monkeypatch.setenv("HCMCP_MAX_RESPONSE_BYTES", "1000")

        def handler(request):
            return httpx.Response(
                200, stream=httpx.ByteStream(b"y" * 50_000)
            )

        _patch_transport(monkeypatch, handler)
        with pytest.raises(ResponseTooLargeError):
            await default_http_get("https://example.invalid/big.xml")

    async def test_response_within_cap_unchanged(self, monkeypatch):
        # 上限之下行為完全不變:回傳完整 bytes
        monkeypatch.setenv("HCMCP_MAX_RESPONSE_BYTES", "1000")
        _patch_transport(
            monkeypatch, lambda r: httpx.Response(200, content=b"<TENDER/>")
        )
        assert await default_http_get("https://example.invalid/ok.xml") == b"<TENDER/>"

    async def test_redirect_does_not_bypass_cap(self, monkeypatch):
        # httpx 自動跟隨會緩衝中繼 body;手動逐跳跟隨才讓上限對最終回應生效
        monkeypatch.setenv("HCMCP_MAX_RESPONSE_BYTES", "1000")

        def handler(request):
            if request.url.path == "/start":
                return httpx.Response(
                    302, headers={"Location": "https://example.invalid/big.xml"}
                )
            return httpx.Response(200, content=b"z" * 50_000)

        _patch_transport(monkeypatch, handler)
        with pytest.raises(ResponseTooLargeError):
            await default_http_get("https://example.invalid/start")

    async def test_blocked_status_still_raises_blocked_error(self, monkeypatch):
        # 既有行為保留:403/429 仍是 BlockedError,不被新護欄改寫
        _patch_transport(monkeypatch, lambda r: httpx.Response(429))
        with pytest.raises(BlockedError):
            await default_http_get("https://example.invalid/throttled.xml")

    async def test_too_large_is_not_blocked_error(self):
        # 刻意不繼承 BlockedError:單檔過大不是限流訊號,
        # 不應讓 pipeline break 掉該來源其餘的 ref
        assert not issubclass(ResponseTooLargeError, BlockedError)


class TestCapConfiguration:
    def test_default_cap(self, monkeypatch):
        monkeypatch.delenv("HCMCP_MAX_RESPONSE_BYTES", raising=False)
        assert max_response_bytes() == _http._DEFAULT_MAX_RESPONSE_BYTES

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("HCMCP_MAX_RESPONSE_BYTES", "4096")
        assert max_response_bytes() == 4096

    @pytest.mark.parametrize("bad", ["0", "-1", "abc", ""])
    def test_invalid_override_falls_back_to_default(self, monkeypatch, bad):
        # 設錯環境變數不等於關閉護欄
        monkeypatch.setenv("HCMCP_MAX_RESPONSE_BYTES", bad)
        assert max_response_bytes() == _http._DEFAULT_MAX_RESPONSE_BYTES
