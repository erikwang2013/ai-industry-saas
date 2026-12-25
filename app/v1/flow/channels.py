"""Pluggable notification channel senders: SMTP email and HTTP SMS gateway.

Each sender exposes ``async send(*, to, subject, body, template, data)`` and
returns a normalized result (``ChannelSendResult`` or mapping with
``message_id`` / ``delivered`` / ``detail``). Failures raise ``PlatformError``
so the notification dispatch retry/backoff and fallback path applies.
Credentials are resolved from ``env:NAME`` references and never logged.
"""
from __future__ import annotations

import asyncio
import os
import smtplib
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import make_msgid
from typing import Any, Mapping, Protocol, runtime_checkable

import httpx

from app.adapters.base import PlatformError

_DELIVERED_STATUSES = frozenset({"delivered", "sent", "ok", "success", "queued", "accepted"})


@dataclass
class ChannelSendResult:
    message_id: str = ""
    delivered: bool = True
    detail: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class EmailSender(Protocol):
    async def send(self, *, to: str, subject: str, body: str, template: str,
                   data: Mapping[str, Any] | None = None) -> Any: ...


class SmtpEmailSender:
    """SMTP email sender using stdlib smtplib on a worker thread."""

    provider = "smtp"

    def __init__(self, host: str, port: int = 587, username: str = "", password: str = "",
                 from_addr: str = "", starttls: bool = True, timeout: float = 10.0) -> None:
        self.host = str(host or "").strip()
        self.port = int(port or 587)
        self.username = str(username or "")
        self.password = str(password or "")
        self.from_addr = str(from_addr or "").strip()
        self.starttls = bool(starttls)
        self.timeout = float(timeout or 10.0)

    async def send(self, *, to: str, subject: str, body: str = "", template: str = "",
                   data: Mapping[str, Any] | None = None) -> ChannelSendResult:
        recipient = str(to or "").strip()
        if not recipient:
            raise PlatformError(code="VALIDATION_ERROR", message="recipient address missing",
                                retryable=False, raw_status=0)
        message = EmailMessage()
        message["Subject"] = str(subject or "")
        message["From"] = self.from_addr
        message["To"] = recipient
        message_id = make_msgid()
        message["Message-ID"] = message_id
        message.set_content(str(body or ""))
        try:
            await asyncio.to_thread(self._send_sync, recipient, message)
        except PlatformError:
            raise
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"
            if self.password:
                detail = detail.replace(self.password, "***")
            raise PlatformError(code="PLATFORM_OPERATION_FAILED",
                                message=f"SMTP delivery failed: {detail}",
                                retryable=True, raw_status=0) from exc
        return ChannelSendResult(
            message_id=message_id,
            delivered=True,
            detail={"provider": "smtp", "to": recipient, "subject": str(subject or "")},
        )

    def _send_sync(self, recipient: str, message: EmailMessage) -> None:
        smtp = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
        try:
            smtp.ehlo()
            if self.starttls:
                smtp.starttls()
                smtp.ehlo()
            if self.username and self.password:
                smtp.login(self.username, self.password)
            smtp.sendmail(self.from_addr, [recipient], message.as_string())
        finally:
            try:
                smtp.quit()
            except Exception:
                pass


class HttpSmsSender:
    """Generic HTTP SMS gateway sender (JSON POST with optional bearer key)."""

    provider = "http_sms"

    def __init__(self, api_url: str, api_key: str = "", sender_name: str = "",
                 timeout: float = 10.0,
                 transport: httpx.AsyncBaseTransport | None = None,
                 client: httpx.AsyncClient | None = None) -> None:
        self.api_url = str(api_url or "").strip()
        self.api_key = str(api_key or "")
        self.sender_name = str(sender_name or "")
        self.timeout = float(timeout or 10.0)
        self._transport = transport
        self._client = client
        self._owns_client = client is None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            kwargs: dict[str, Any] = {"timeout": self.timeout}
            if self._transport is not None:
                kwargs["transport"] = self._transport
            self._client = httpx.AsyncClient(**kwargs)
        return self._client

    async def send(self, *, to: str, subject: str = "", body: str = "",
                   text: str | None = None, template: str = "",
                   data: Mapping[str, Any] | None = None) -> ChannelSendResult:
        recipient = str(to or "").strip()
        if not recipient:
            raise PlatformError(code="VALIDATION_ERROR", message="recipient phone number missing",
                                retryable=False, raw_status=0)
        if not self.api_url:
            raise PlatformError(code="VALIDATION_ERROR", message="SMS gateway api_url missing",
                                retryable=False, raw_status=0)
        message_text = str(text if text is not None else (body or subject or ""))
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else None
        payload = {"to": recipient, "text": message_text, "sender": self.sender_name}
        client = self._get_client()
        try:
            response = await client.post(self.api_url, json=payload, headers=headers,
                                         timeout=self.timeout)
        except httpx.TimeoutException as exc:
            raise PlatformError(code="PLATFORM_OPERATION_FAILED",
                                message=f"SMS gateway timeout: {type(exc).__name__}",
                                retryable=True, raw_status=0) from exc
        except httpx.HTTPError as exc:
            raise PlatformError(code="PLATFORM_OPERATION_FAILED",
                                message=f"SMS gateway transport error: {type(exc).__name__}",
                                retryable=True, raw_status=0) from exc
        status = response.status_code
        if not (200 <= status < 300):
            raise self._normalize_error(response)
        try:
            parsed = response.json()
        except ValueError as exc:
            raise PlatformError(code="PLATFORM_OPERATION_FAILED",
                                message="non-JSON SMS gateway response",
                                retryable=False, raw_status=status) from exc
        if not isinstance(parsed, dict):
            raise PlatformError(code="PLATFORM_OPERATION_FAILED",
                                message="unexpected SMS gateway response shape",
                                retryable=False, raw_status=status)
        message_id = str(parsed.get("message_id") or parsed.get("id") or "")
        raw_status = parsed.get("status")
        if "delivered" in parsed:
            delivered = bool(parsed.get("delivered"))
        elif raw_status is not None:
            delivered = str(raw_status).strip().lower() in _DELIVERED_STATUSES
        else:
            delivered = True
        detail: dict[str, Any] = {"provider": self.provider, "to": recipient}
        if raw_status is not None:
            detail["status"] = str(raw_status)
        return ChannelSendResult(message_id=message_id, delivered=delivered, detail=detail)

    @staticmethod
    def _normalize_error(response: httpx.Response) -> PlatformError:
        status = response.status_code
        detail = _response_message(response)
        if status in (401, 403):
            return PlatformError(code="PLATFORM_AUTH_FAILED", retryable=False, raw_status=status,
                                 message=detail or f"SMS gateway auth failed ({status})")
        if status == 429:
            return PlatformError(code="PLATFORM_RATE_LIMITED", retryable=True, raw_status=status,
                                 message=detail or "SMS gateway rate limited")
        if status == 404:
            return PlatformError(code="NOT_FOUND", retryable=False, raw_status=status,
                                 message=detail or "SMS gateway endpoint not found")
        if status >= 500:
            return PlatformError(code="PLATFORM_OPERATION_FAILED", retryable=True, raw_status=status,
                                 message=detail or f"SMS gateway server error ({status})")
        return PlatformError(code="PLATFORM_OPERATION_FAILED", retryable=False, raw_status=status,
                             message=detail or f"SMS gateway request failed ({status})")

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None


def _response_message(response: httpx.Response) -> str | None:
    try:
        body = response.json()
    except ValueError:
        text = (response.text or "").strip()
        return text[:200] or None
    if isinstance(body, Mapping):
        message = body.get("msg") or body.get("message") or body.get("error") or body.get("code")
        return str(message) if message else None
    return None


def resolve_env_ref(ref: Any) -> str | None:
    if not isinstance(ref, str) or not ref.startswith("env:"):
        return None
    return os.environ.get(ref[4:])


def resolve_channel_senders(settings: Any) -> dict[str, Any]:
    """Return configured senders only; empty config yields {} (simulated path)."""
    senders: dict[str, Any] = {}
    host = str(_setting(settings, "smtp_host", "") or "").strip()
    from_addr = str(_setting(settings, "smtp_from", "") or "").strip()
    if host and from_addr:
        senders["email"] = SmtpEmailSender(
            host=host,
            port=int(_setting(settings, "smtp_port", 587) or 587),
            username=str(_setting(settings, "smtp_username", "") or ""),
            password=resolve_env_ref(_setting(settings, "smtp_password_ref", "")) or "",
            from_addr=from_addr,
            starttls=bool(_setting(settings, "smtp_starttls", True)),
            timeout=float(_setting(settings, "smtp_timeout_seconds", 10.0) or 10.0),
        )
    api_url = str(_setting(settings, "sms_api_url", "") or "").strip()
    if api_url:
        senders["sms"] = HttpSmsSender(
            api_url=api_url,
            api_key=resolve_env_ref(_setting(settings, "sms_api_key_ref", "")) or "",
            sender_name=str(_setting(settings, "sms_sender", "") or ""),
        )
    return senders


def _setting(settings: Any, name: str, default: Any = None) -> Any:
    if isinstance(settings, Mapping):
        return settings.get(name, default)
    return getattr(settings, name, default)


__all__ = [
    "ChannelSendResult",
    "EmailSender",
    "HttpSmsSender",
    "SmtpEmailSender",
    "resolve_channel_senders",
    "resolve_env_ref",
]
