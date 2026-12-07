"""云端出站 HTTP 客户端。传输层可注入，单测不碰网络。

只用标准库：本切片不需要 httpx；配对/领英段再按需引入。
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Callable

# transport(method, path, body, timeout) -> (status, parsed_json_or_None)
Transport = Callable[[str, str, dict | None, float], tuple[int, Any]]

# 这些 4xx 是「正常停止」而非故障：云端关写、设备被撤。
CLOUD_STOP_CODES = {
    401: "device_revoked",
    409: "write_disabled",
}


class CloudError(Exception):
    """云端拒绝或不可达。code 对齐 change 的错误码枚举。"""

    def __init__(self, code: str, status: int | None = None):
        super().__init__(code)
        self.code = code
        self.status = status


class CloudClient:
    def __init__(self, base_url: str, token: str, transport: Transport | None = None):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self._transport = transport or self._http

    def _http(self, method: str, path: str, body: dict | None, timeout: float):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            self.base_url + path, data=data, method=method,
            headers={"Authorization": f"Bearer {self.token}",
                     "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read()
            return e.code, (json.loads(raw) if raw else None)

    def claim(self, timeout: float = 25.0) -> dict | None:
        """长轮询领取一个意图。204 = 无活。"""
        status, body = self._transport("POST", "/v1/bridge/intents/claim", None, timeout)
        if status == 204:
            return None
        if status == 200 and isinstance(body, dict):
            return body
        raise CloudError(CLOUD_STOP_CODES.get(status, "claim_failed"), status)

    def heartbeat(self, intent_id: str, lease_id: str, timeout: float = 10.0) -> str | None:
        """续租心跳。200 = OK, 409 = lease_expired 或 already_recorded。"""
        status, body = self._transport(
            "POST", f"/v1/bridge/intents/{intent_id}/heartbeat",
            {"lease_id": lease_id}, timeout)
        if status in (200, 201) and isinstance(body, dict):
            return None
        if status == 409 and isinstance(body, dict):
            return body.get("error", "lease_expired")
        raise CloudError("heartbeat_failed", status)

    def report(self, intent_id: str, result: dict, timeout: float = 15.0) -> dict:
        """回传结果。重复回传由服务端返回 already_recorded，不重试。"""
        status, body = self._transport(
            "POST", f"/v1/bridge/intents/{intent_id}/result", result, timeout)
        if status in (200, 201, 409) and isinstance(body, dict):
            return body
        raise CloudError("report_failed", status)

    def pair(self, code: str, timeout: float = 15.0) -> dict:
        """用一次性配对码换取设备凭证。明文 token 只在本次响应出现，随后只存本机。"""
        try:
            status, body = self._transport(
                "POST", "/v1/bridge/pair", {"code": code}, timeout)
        except OSError as e:
            raise CloudError("cloud_unreachable") from e
        if status in (200, 201) and isinstance(body, dict) and body.get("token"):
            return body
        if status == 409:
            raise CloudError("pairing_code_used", status)
        if status == 410:
            raise CloudError("pairing_code_expired", status)
        if status in (400, 401, 404):
            raise CloudError("pairing_code_invalid", status)
        raise CloudError("pair_failed", status)

    def probe(self, timeout: float = 5.0) -> dict:
        """GET 设备状态。网络不可达抛 cloud_unreachable，如实上报不假装在线。"""
        try:
            status, body = self._transport("GET", "/v1/bridge/status", None, timeout)
        except OSError as e:
            raise CloudError("cloud_unreachable") from e
        if status == 200 and isinstance(body, dict):
            return body
        if status == 401:
            raise CloudError("device_revoked", status)
        raise CloudError("status_unavailable", status)

    def revoke(self, timeout: float = 10.0) -> bool:
        """通知云端撤销本设备；令牌仍需本机侧删除。"""
        try:
            status, _ = self._transport("POST", "/v1/bridge/revoke", None, timeout)
        except OSError as e:
            raise CloudError("cloud_unreachable") from e
        if status in (200, 204):
            return True
        raise CloudError("revoke_failed", status)
