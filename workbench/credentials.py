"""One user-protected DashScope key shared by the CPU and GPU desks."""

import ctypes
import os
from uuid import uuid4

import anyio
import httpx

from .intake import Gate


class AccountRejected(Gate):
    """An explicit authentication, authorization or quota rejection."""


def _validate(key):
    key = key.strip()
    if not 1 <= len(key) <= 512 or not all("!" <= c <= "~" for c in key):
        raise Gate("请输入有效的阿里云百炼 API Key，不能包含空格或换行。")
    return key


async def _check_connection(key):
    # Use the engines' fixed Beijing endpoint. Never return provider bodies or headers.
    try:
        with anyio.fail_after(10):
            async with httpx.AsyncClient(trust_env=False, timeout=7, follow_redirects=False) as client:
                response = await client.get(
                    "https://dashscope.aliyuncs.com/compatible-mode/v1/models",
                    headers={"Authorization": f"Bearer {key}"},
                )
    except (TimeoutError, httpx.TimeoutException):
        raise Gate("连接百炼超时，请稍后重试。") from None
    except httpx.HTTPError:
        raise Gate("无法连接百炼，请检查网络和证书后重试。") from None

    if response.status_code == 401:
        raise AccountRejected("鉴权失败，请检查 API Key 是否有效、是否属于北京地域。")
    if response.status_code == 402:
        raise AccountRejected("百炼额度不可用，请检查账户余额。")
    if response.status_code == 403:
        raise AccountRejected("百炼拒绝访问，请检查 API Key 的授权和业务空间。")
    if response.status_code == 429:
        raise AccountRejected("百炼请求受限，请检查额度或稍后重试。")
    if response.status_code != 200:
        raise Gate(f"百炼返回 HTTP {response.status_code}，暂时无法验证，请稍后重试。")
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list) or "error" in payload:
        raise Gate("百炼返回的模型列表格式异常，暂时无法确认鉴权结果。")


class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def _dpapi(data, *, decrypt=False):
    crypt = ctypes.windll.crypt32
    transform = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    buffer = ctypes.create_string_buffer(data)
    source = _Blob(len(data), ctypes.addressof(buffer))
    result = _Blob()
    # CRYPTPROTECT_UI_FORBIDDEN, current user scope. No desktop prompts.
    if not transform(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise Gate("Windows 无法处理 API Key，请检查当前用户账户。")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.memset(result.data, 0, result.size)
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(result.data))


class ApiKey:
    def __init__(self, base):
        self.path = base / "dashscope.dpapi"
        self.environment = os.environ.get("DASHSCOPE_API_KEY", "").strip()
        self.source = "custom" if self.path.exists() else "environment"
        self.value = self.environment
        if self.source == "custom":
            try:
                self.value = _dpapi(self.path.read_bytes(), decrypt=True).decode("ascii")
            except (Gate, OSError, UnicodeError):
                # Require an explicit choice before billing a different account.
                self.value = ""

    def status(self):
        return {"source": self.source, "environment": bool(self.environment),
                "configured": bool(self.value)}

    async def check_connection(self, source, key):
        if source == "environment":
            if key or not self.environment:
                raise Gate("请先配置环境变量 DASHSCOPE_API_KEY。")
            key = self.environment
        elif not key and self.source == "custom":
            key = self.value
        await _check_connection(_validate(key))

    def save(self, source, key):
        if source == "environment":
            if key or not self.environment:
                raise Gate("未检测到 DASHSCOPE_API_KEY，请设置后重新启动工作台。")
            self.path.unlink(missing_ok=True)
            return
        if source != "custom":
            raise Gate("请选择有效的密钥来源。")
        encrypted = _dpapi(_validate(key).encode("ascii"))
        temp = self.path.with_name("dashscope-" + uuid4().hex + ".tmp")
        try:
            temp.write_bytes(encrypted)
            os.replace(temp, self.path)
        finally:
            temp.unlink(missing_ok=True)
