from __future__ import annotations

import email
import email.policy
import json
import smtplib
import ssl
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.adapters.base import AdapterContext, PlatformError, QuerySpec
from app.adapters.memory import MemoryAdapter
from app.config import Settings
from app.v1.flow.channels import (
    ChannelSendResult,
    HttpSmsSender,
    SmtpEmailSender,
    resolve_channel_senders,
    resolve_env_ref,
)
from app.v1.flow.notifications import NotificationService
from app.v1.pack.base_tables import BASE_TABLE_SPECS


async def _setup(users=None, **adapter_kwargs):
    adapter = MemoryAdapter(platform="test", users=users, **adapter_kwargs)
    ctx = AdapterContext(tenant_id=1, platform="test", request_id="req-test")
    refs = {}
    for spec in BASE_TABLE_SPECS:
        refs[spec.key] = await adapter.create_table(ctx, spec)
    return adapter, ctx, refs


async def _rows(adapter, ctx, ref):
    page = await adapter.list_records(ctx, ref, QuerySpec(limit=1000))
    return page.items


class FakeSender:
    provider = "fake"

    def __init__(self, failures: int = 0):
        self.calls: list[dict] = []
        self.failures = failures

    async def send(self, **kwargs):
        self.calls.append(kwargs)
        if self.failures:
            self.failures -= 1
            raise PlatformError(code="PLATFORM_OPERATION_FAILED", message="sender down",
                                retryable=True, raw_status=0)
        return ChannelSendResult(message_id=f"msg-{len(self.calls)}", delivered=True,
                                 detail={"to": kwargs["to"]})


async def test_email_channel_success_updates_outbox_and_receipt():
    adapter, ctx, refs = await _setup()
    fake = FakeSender()
    svc = NotificationService(adapter, ctx, refs, channel_senders={"email": fake})
    now = datetime(2026, 3, 10, 10, 0, tzinfo=timezone.utc)
    await svc.resolve_recipients("rule_email", ["u001"], title="订单到期", body="请及时处理",
                                 object_ref="O1", channel="email", now=now)
    summary = await svc.dispatch_due(now=now)
    assert summary["delivered"] == 1
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["to"] == "admin@example.com"
    assert call["subject"] == "订单到期"
    assert call["body"] == "请及时处理"
    assert call["template"] == "notification"
    assert call["data"]["channel"] == "email"
    assert "simulated_channel" not in call["data"]
    fields = (await _rows(adapter, ctx, refs["base_notification_outbox"]))[0].fields
    assert fields["status"] == "delivered"
    assert fields["sent_at"] == now.isoformat()
    assert fields["delivered_at"] == now.isoformat()
    assert fields["error"] is None
    receipt = json.loads(fields["receipt_json"])
    assert receipt["message_id"] == "msg-1"
    assert receipt["delivered"] is True
    assert receipt["channel"] == "email"
    assert receipt["detail"]["provider"] == "fake"
    assert receipt["detail"]["to"] == "admin@example.com"


async def test_email_renders_template_title_body_from_payload():
    adapter, ctx, refs = await _setup()
    await adapter.create_record(ctx, refs["base_notification_template"], {
        "template_code": "T_ORDER_EMAIL", "channel": "email",
        "title_template": "订单 {order_no}", "body_template": "金额 {amount}",
        "variables_schema": {"order_no": {"type": "string", "required": True},
                             "amount": {"type": "number", "required": True}},
        "enabled": True,
    })
    fake = FakeSender()
    svc = NotificationService(adapter, ctx, refs, channel_senders={"email": fake})
    now = datetime(2026, 3, 10, 10, 0, tzinfo=timezone.utc)
    await svc.resolve_recipients("rule_tpl", ["u001"], template_code="T_ORDER_EMAIL",
                                 variables={"order_no": "PO-9", "amount": 12.5},
                                 object_ref="O-TPL", channel="email", now=now)
    summary = await svc.dispatch_due(now=now)
    assert summary["delivered"] == 1
    assert fake.calls[0]["subject"] == "订单 PO-9"
    assert fake.calls[0]["body"] == "金额 12.5"
    assert fake.calls[0]["template"] == "T_ORDER_EMAIL"


async def test_email_failure_retries_and_falls_back_to_sms_sender():
    adapter, ctx, refs = await _setup()
    email_sender = FakeSender(failures=10)
    sms_sender = FakeSender()
    svc = NotificationService(adapter, ctx, refs,
                              channel_senders={"email": email_sender, "sms": sms_sender})
    now = datetime(2026, 3, 10, 10, 0, tzinfo=timezone.utc)
    await svc.resolve_recipients("rule_fail", ["u001"], title="T", body="B", object_ref="O2",
                                 channel="email", fallback_channel="sms", now=now)
    first = await svc.dispatch_due(now=now)
    assert first["processed"] == 1
    assert first["retried"] == 1
    assert first["fallback"] == 1
    assert first["delivered"] == 1
    assert len(email_sender.calls) == 1
    assert len(sms_sender.calls) == 1
    assert sms_sender.calls[0]["to"] == "13800000001"
    assert sms_sender.calls[0]["subject"] == "T"
    assert sms_sender.calls[0]["body"] == "B"

    rows = await _rows(adapter, ctx, refs["base_notification_outbox"])
    primary = [r.fields for r in rows if not r.fields.get("is_fallback")][0]
    fallback = [r.fields for r in rows if r.fields.get("is_fallback")][0]
    assert primary["status"] == "pending"
    assert primary["retry_count"] == 1
    assert primary["next_retry_at"] == (now + timedelta(seconds=60)).isoformat()
    assert primary["alert_flag"] is False
    assert "PLATFORM_OPERATION_FAILED" in primary["error"]
    assert fallback["status"] == "delivered"
    assert fallback["channel"] == "sms"
    fallback_receipt = json.loads(fallback["receipt_json"])
    assert fallback_receipt["channel"] == "sms"
    assert fallback_receipt["detail"]["provider"] == "fake"

    cfg_rows = await _rows(adapter, ctx, refs["base_sys_config"])
    health = {r.fields["config_key"]: json.loads(r.fields["value_json"]) for r in cfg_rows}
    assert health["notification.channel_health.email"]["status"] == "degraded"
    assert health["notification.channel_health.email"]["consecutive_failures"] == 1
    assert health["notification.channel_health.sms"]["status"] == "ok"

    mid = await svc.dispatch_due(now=now + timedelta(seconds=30))
    assert mid["processed"] == 0
    second = await svc.dispatch_due(now=now + timedelta(seconds=61), max_retries=1)
    assert second["dead"] == 1
    rows = await _rows(adapter, ctx, refs["base_notification_outbox"])
    primary = [r.fields for r in rows if not r.fields.get("is_fallback")][0]
    fallbacks = [r for r in rows if r.fields.get("is_fallback")]
    assert primary["status"] == "failed"
    assert primary["retry_count"] == 2
    assert primary["alert_flag"] is True
    assert len(fallbacks) == 1
    assert len(sms_sender.calls) == 1


async def test_missing_recipient_address_retries_and_falls_back():
    users = [{"user_id": "u_mail", "name": "NoEmail", "mobile": "13900000000", "email": "",
              "roles": ["operator"], "status": "active"}]
    adapter, ctx, refs = await _setup(users=users)
    email_sender = FakeSender()
    sms_sender = FakeSender()
    svc = NotificationService(adapter, ctx, refs,
                              channel_senders={"email": email_sender, "sms": sms_sender})
    now = datetime(2026, 3, 10, 10, 0, tzinfo=timezone.utc)
    await svc.resolve_recipients("rule_missing", ["u_mail"], title="T", body="B",
                                 object_ref="O3", channel="email", fallback_channel="sms",
                                 now=now)
    result = await svc.dispatch_due(now=now)
    assert len(email_sender.calls) == 0
    assert len(sms_sender.calls) == 1
    assert sms_sender.calls[0]["to"] == "13900000000"
    assert result["retried"] == 1
    assert result["fallback"] == 1
    assert result["delivered"] == 1
    rows = await _rows(adapter, ctx, refs["base_notification_outbox"])
    primary = [r.fields for r in rows if not r.fields.get("is_fallback")][0]
    fallback = [r.fields for r in rows if r.fields.get("is_fallback")][0]
    assert primary["status"] == "pending"
    assert primary["retry_count"] == 1
    assert "address missing" in primary["error"]
    assert fallback["status"] == "delivered"


def test_channel_message_resolution_and_fallback():
    subject, body = NotificationService._channel_message({"title": "T", "body": "B"}, "tpl")
    assert (subject, body) == ("T", "B")
    subject, body = NotificationService._channel_message({"subject": "S", "content": "C"}, "tpl")
    assert (subject, body) == ("S", "C")
    subject, body = NotificationService._channel_message(
        {"title": "T2", "amount": 5, "channel": "email", "dedupe_key": "k", "rule_id": "r",
         "actions": [], "simulated_channel": "email", "recipient_address": "a@b.c"}, "tpl")
    assert subject == "T2"
    assert json.loads(body) == {"amount": 5, "title": "T2"}
    assert NotificationService._channel_message({}, "rule_fallback") == (
        "rule_fallback", "rule_fallback")


async def test_sms_http_sender_dispatches_through_notification_service():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"id": "sms-42", "status": "delivered"})

    sender = HttpSmsSender("https://sms.example/send", api_key="key-1", sender_name="AIIS",
                           transport=httpx.MockTransport(handler))
    adapter, ctx, refs = await _setup()
    svc = NotificationService(adapter, ctx, refs, channel_senders={"sms": sender})
    now = datetime(2026, 3, 10, 10, 0, tzinfo=timezone.utc)
    await svc.resolve_recipients("rule_sms", ["u002"], title="审批提醒", body="请审批",
                                 object_ref="O4", channel="sms", now=now)
    result = await svc.dispatch_due(now=now)
    assert result["delivered"] == 1
    assert len(seen) == 1
    assert seen[0].method == "POST"
    assert str(seen[0].url) == "https://sms.example/send"
    assert json.loads(seen[0].content) == {
        "to": "13800000002", "text": "请审批", "sender": "AIIS"}
    assert seen[0].headers["authorization"] == "Bearer key-1"
    fields = (await _rows(adapter, ctx, refs["base_notification_outbox"]))[0].fields
    receipt = json.loads(fields["receipt_json"])
    assert receipt["message_id"] == "sms-42"
    assert receipt["delivered"] is True
    assert receipt["detail"]["provider"] == "http_sms"
    assert receipt["detail"]["status"] == "delivered"
    await sender.aclose()


async def test_http_sms_success_payload_and_status_parsing():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"message_id": "sms-1", "delivered": True})

    sender = HttpSmsSender("https://sms.example/v1/send", api_key="k-123", sender_name="AIIS",
                           transport=httpx.MockTransport(handler))
    result = await sender.send(to="13800000001", body="验证码 123")
    assert result.message_id == "sms-1"
    assert result.delivered is True
    assert result.detail == {"provider": "http_sms", "to": "13800000001",
                             "message_id": "sms-1"}
    assert json.loads(seen[0].content) == {
        "to": "13800000001", "text": "验证码 123", "sender": "AIIS"}
    assert seen[0].headers["authorization"] == "Bearer k-123"
    client = sender._get_client()
    await sender.aclose()
    assert client.is_closed

    failed = HttpSmsSender(
        "https://sms.example/send",
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"id": "s2", "status": "failed"})),
    )
    res2 = await failed.send(to="13800000001", subject="S", body="B")
    assert res2.message_id == "s2"
    assert res2.delivered is False
    assert res2.detail["status"] == "failed"
    await failed.aclose()


@pytest.mark.parametrize(("status", "code", "retryable"), [
    (401, "PLATFORM_AUTH_FAILED", False),
    (403, "PLATFORM_AUTH_FAILED", False),
    (429, "PLATFORM_RATE_LIMITED", True),
    (404, "NOT_FOUND", False),
    (400, "PLATFORM_OPERATION_FAILED", False),
    (500, "PLATFORM_OPERATION_FAILED", True),
    (503, "PLATFORM_OPERATION_FAILED", True),
])
async def test_http_sms_error_normalization(status, code, retryable):
    sender = HttpSmsSender(
        "https://sms.example/send",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(status, json={"message": "gateway said no"})),
    )
    with pytest.raises(PlatformError) as exc:
        await sender.send(to="13800000001", body="x")
    assert exc.value.code == code
    assert exc.value.retryable is retryable
    assert exc.value.raw_status == status
    assert "gateway said no" in exc.value.message
    await sender.aclose()


async def test_http_sms_transport_timeout_and_bad_response():
    def connect_error(request):
        raise httpx.ConnectError("refused")

    sender = HttpSmsSender("https://sms.example/send",
                           transport=httpx.MockTransport(connect_error))
    with pytest.raises(PlatformError) as exc:
        await sender.send(to="13800000001", body="x")
    assert exc.value.code == "PLATFORM_OPERATION_FAILED"
    assert exc.value.retryable is True
    assert exc.value.raw_status == 0
    await sender.aclose()

    def timeout(request):
        raise httpx.ReadTimeout("slow")

    timed = HttpSmsSender("https://sms.example/send",
                          transport=httpx.MockTransport(timeout))
    with pytest.raises(PlatformError) as exc:
        await timed.send(to="13800000001", body="x")
    assert exc.value.code == "PLATFORM_OPERATION_FAILED"
    assert exc.value.retryable is True
    assert exc.value.raw_status == 0
    await timed.aclose()

    for response in (httpx.Response(200, json=["unexpected"]),):
        bad = HttpSmsSender("https://sms.example/send",
                            transport=httpx.MockTransport(lambda req, r=response: r))
        with pytest.raises(PlatformError) as exc:
            await bad.send(to="13800000001", body="x")
        assert exc.value.code == "PLATFORM_OPERATION_FAILED"
        assert exc.value.retryable is False
        await bad.aclose()

    plain = HttpSmsSender(
        "https://sms.example/send",
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text="<html>ok</html>")),
    )
    res = await plain.send(to="13800000001", body="x")
    assert res.message_id == ""
    assert res.delivered is True
    assert res.detail == {"provider": "http_sms", "raw_status": "<html>ok</html>"}
    await plain.aclose()

    missing_to = HttpSmsSender("https://sms.example/send")
    with pytest.raises(PlatformError) as exc:
        await missing_to.send(to=" ", body="x")
    assert exc.value.code == "VALIDATION_ERROR"
    assert exc.value.retryable is False
    no_url = HttpSmsSender("")
    with pytest.raises(PlatformError) as exc:
        await no_url.send(to="13800000001", body="x")
    assert exc.value.code == "VALIDATION_ERROR"


@pytest.mark.parametrize(("payload", "expected_id", "expected_delivered"), [
    ({"msgid": "flat-1", "status": "sent"}, "flat-1", True),
    ({"errcode": 0, "errmsg": "ok", "msgid": "wecom-1"}, "wecom-1", True),
    ({"code": "0", "data": {"message_id": "nested-1", "status": "ok"}}, "nested-1", True),
    ({"code": 200, "data": {"id": "nested-2", "delivered": True}}, "nested-2", True),
    ({"code": 0, "data": {"msgid": "nested-3", "status": "failed"}}, "nested-3", False),
    ({"msgid": "explicit-1", "delivered": False}, "explicit-1", False),
    ({"msgid": "explicit-2", "delivered": "false", "status": "sent"}, "explicit-2", False),
])
async def test_http_sms_flexible_envelopes(payload, expected_id, expected_delivered):
    sender = HttpSmsSender(
        "https://sms.example/send",
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload)),
    )
    result = await sender.send(to="13800000001", body="x")
    assert result.message_id == expected_id
    assert result.delivered is expected_delivered
    assert result.detail["provider"] == "http_sms"
    assert result.detail["message_id"] == expected_id
    if isinstance(payload.get("status"), str):
        assert result.detail["status"] == payload["status"]
    await sender.aclose()


@pytest.mark.parametrize(("payload", "expected_code", "retryable"), [
    ({"errcode": 40001, "errmsg": "invalid credential"}, "PLATFORM_AUTH_FAILED", False),
    ({"errcode": 40013, "errmsg": "invalid appid"}, "PLATFORM_AUTH_FAILED", False),
    ({"errcode": 40014, "errmsg": "invalid access_token"}, "PLATFORM_AUTH_FAILED", False),
    ({"errcode": 41001, "errmsg": "missing access_token"}, "PLATFORM_AUTH_FAILED", False),
    ({"errcode": 42001, "errmsg": "access_token expired"}, "PLATFORM_AUTH_FAILED", False),
    ({"code": 401, "message": "unauthorized"}, "PLATFORM_AUTH_FAILED", False),
    ({"code": 429, "msg": "too many"}, "PLATFORM_RATE_LIMITED", True),
    ({"errcode": 45009, "errmsg": "api freq out of limit"}, "PLATFORM_RATE_LIMITED", True),
    ({"errcode": 40003, "errmsg": "invalid openid"}, "PLATFORM_OPERATION_FAILED", False),
])
async def test_http_sms_envelope_error_mapping(payload, expected_code, retryable):
    sender = HttpSmsSender(
        "https://sms.example/send",
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=payload)),
    )
    with pytest.raises(PlatformError) as exc:
        await sender.send(to="13800000001", body="x")
    assert exc.value.code == expected_code
    assert exc.value.retryable is retryable
    assert exc.value.raw_status == 200
    msg = payload.get("errmsg") or payload.get("msg") or payload.get("message")
    assert msg in exc.value.message
    await sender.aclose()


@pytest.mark.parametrize(("status", "payload", "expected_code", "retryable"), [
    (400, {"errcode": 40014, "errmsg": "invalid token"}, "PLATFORM_AUTH_FAILED", False),
    (400, {"errcode": 45009, "errmsg": "freq limit"}, "PLATFORM_RATE_LIMITED", True),
    (500, {"errcode": 1, "errmsg": "backend down"}, "PLATFORM_OPERATION_FAILED", True),
    (400, {"errcode": 40003, "errmsg": "bad request"}, "PLATFORM_OPERATION_FAILED", False),
])
async def test_http_sms_envelope_error_on_http_error_status(status, payload, expected_code,
                                                            retryable):
    sender = HttpSmsSender(
        "https://sms.example/send",
        transport=httpx.MockTransport(lambda req: httpx.Response(status, json=payload)),
    )
    with pytest.raises(PlatformError) as exc:
        await sender.send(to="13800000001", body="x")
    assert exc.value.code == expected_code
    assert exc.value.retryable is retryable
    assert exc.value.raw_status == status
    assert payload["errmsg"] in exc.value.message
    await sender.aclose()


class _FakeSMTP:
    instances: list["_FakeSMTP"] = []
    fail_on: str | None = None
    fail_login: bytes | None = None

    def __init__(self, host, port, timeout=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.calls = []
        _FakeSMTP.instances.append(self)

    def ehlo(self):
        self.calls.append("ehlo")

    def starttls(self):
        self.calls.append("starttls")

    def login(self, username, password):
        self.calls.append(("login", username, password))
        if _FakeSMTP.fail_login is not None:
            raise smtplib.SMTPAuthenticationError(535, _FakeSMTP.fail_login)

    def sendmail(self, from_addr, to_addrs, message):
        self.calls.append(("sendmail", from_addr, to_addrs, message))
        if _FakeSMTP.fail_on == "sendmail":
            raise smtplib.SMTPServerDisconnected("connection lost")
        return {}

    def quit(self):
        self.calls.append("quit")


class _FakeSMTPSSL(_FakeSMTP):
    instances: list["_FakeSMTPSSL"] = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.context = context
        self.calls = []
        _FakeSMTPSSL.instances.append(self)


async def test_smtp_sender_delivers_utf8_and_maps_errors(monkeypatch):
    _FakeSMTP.instances.clear()
    _FakeSMTP.fail_on = None
    _FakeSMTP.fail_login = None
    monkeypatch.setattr(smtplib, "SMTP", _FakeSMTP)
    sender = SmtpEmailSender("smtp.example.com", 587, "mailer@example.com", "s3cret",
                             "noreply@example.com", starttls=True, timeout=5)
    result = await sender.send(to="to@example.com", subject="主题 Subject",
                               body="正文 Body 你好", template="tpl", data={"x": 1})
    assert result.delivered is True
    assert result.message_id
    assert result.detail == {"provider": "smtp", "to": "to@example.com",
                             "subject": "主题 Subject"}
    assert "s3cret" not in json.dumps(result.detail, ensure_ascii=False)
    fake = _FakeSMTP.instances[-1]
    assert (fake.host, fake.port, fake.timeout) == ("smtp.example.com", 587, 5)
    assert fake.calls.count("ehlo") == 2
    assert "starttls" in fake.calls
    assert ("login", "mailer@example.com", "s3cret") in fake.calls
    sendmails = [c for c in fake.calls if isinstance(c, tuple) and c[0] == "sendmail"]
    assert len(sendmails) == 1
    _, from_addr, to_addrs, raw = sendmails[0]
    assert from_addr == "noreply@example.com"
    assert to_addrs == ["to@example.com"]
    assert "s3cret" not in raw
    parsed = email.message_from_string(raw, policy=email.policy.default)
    assert parsed["Subject"] == "主题 Subject"
    assert parsed["Message-ID"] == result.message_id
    charset = parsed.get_content_charset() or "utf-8"
    assert "正文 Body 你好" in parsed.get_payload(decode=True).decode(charset)
    assert "quit" in fake.calls

    plain = SmtpEmailSender("smtp.example.com", 25, from_addr="a@b.c", starttls=False)
    await plain.send(to="x@y.z", subject="s", body="b")
    fake2 = _FakeSMTP.instances[-1]
    assert "starttls" not in fake2.calls
    assert not [c for c in fake2.calls if isinstance(c, tuple) and c[0] == "login"]

    _FakeSMTP.fail_on = "sendmail"
    with pytest.raises(PlatformError) as exc:
        await sender.send(to="to@example.com", subject="s", body="b")
    assert exc.value.code == "PLATFORM_OPERATION_FAILED"
    assert exc.value.retryable is True
    assert exc.value.raw_status == 0
    assert "connection lost" in exc.value.message
    assert "s3cret" not in str(exc.value)

    _FakeSMTP.instances.clear()
    _FakeSMTP.fail_on = None
    with pytest.raises(PlatformError) as exc:
        await sender.send(to="  ", subject="s", body="b")
    assert exc.value.code == "VALIDATION_ERROR"
    assert exc.value.retryable is False
    assert _FakeSMTP.instances == []


async def test_smtp_sender_use_ssl_skips_starttls_and_uses_ssl_context(monkeypatch):
    _FakeSMTP.instances.clear()
    _FakeSMTPSSL.instances.clear()
    _FakeSMTP.fail_on = None
    _FakeSMTP.fail_login = None
    monkeypatch.setattr(smtplib, "SMTP", _FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", _FakeSMTPSSL)
    sender = SmtpEmailSender("smtp.example.com", 465, "mailer@example.com", "s3cret",
                             "noreply@example.com", starttls=True, timeout=7.5, use_ssl=True)
    result = await sender.send(to="to@example.com", subject="SSL 主题", body="正文 SSL")
    assert result.delivered is True
    assert _FakeSMTP.instances == []
    fake = _FakeSMTPSSL.instances[-1]
    assert (fake.host, fake.port, fake.timeout) == ("smtp.example.com", 465, 7.5)
    assert isinstance(fake.context, ssl.SSLContext)
    assert "starttls" not in fake.calls
    assert fake.calls.count("ehlo") == 1
    assert ("login", "mailer@example.com", "s3cret") in fake.calls
    assert "quit" in fake.calls
    sendmails = [c for c in fake.calls if isinstance(c, tuple) and c[0] == "sendmail"]
    assert len(sendmails) == 1
    parsed = email.message_from_string(sendmails[0][3], policy=email.policy.default)
    assert parsed["Subject"] == "SSL 主题"
    assert parsed["Message-ID"] == result.message_id
    assert "s3cret" not in json.dumps(result.detail, ensure_ascii=False)

    no_login = SmtpEmailSender("smtp.example.com", 465, from_addr="a@b.c", use_ssl=True)
    await no_login.send(to="x@y.z", subject="s", body="b")
    fake2 = _FakeSMTPSSL.instances[-1]
    assert not [c for c in fake2.calls if isinstance(c, tuple) and c[0] == "login"]
    assert "starttls" not in fake2.calls


async def test_smtp_sender_maps_auth_error_and_missing_sender(monkeypatch):
    _FakeSMTP.instances.clear()
    _FakeSMTP.fail_on = None
    _FakeSMTP.fail_login = b"5.7.8 bad credentials s3cret"
    monkeypatch.setattr(smtplib, "SMTP", _FakeSMTP)
    sender = SmtpEmailSender("smtp.example.com", 587, "mailer", "s3cret",
                             "noreply@example.com")
    with pytest.raises(PlatformError) as exc:
        await sender.send(to="to@example.com", subject="s", body="b")
    assert exc.value.code == "PLATFORM_AUTH_FAILED"
    assert exc.value.retryable is False
    assert exc.value.raw_status == 0
    assert "s3cret" not in exc.value.message
    assert "s3cret" not in str(exc.value)
    assert "***" in exc.value.message
    assert "quit" in _FakeSMTP.instances[-1].calls
    _FakeSMTP.fail_login = None

    _FakeSMTP.instances.clear()
    missing = SmtpEmailSender("smtp.example.com", 587, from_addr="")
    with pytest.raises(PlatformError) as exc:
        await missing.send(to="to@example.com", subject="s", body="b")
    assert exc.value.code == "VALIDATION_ERROR"
    assert exc.value.retryable is False
    assert _FakeSMTP.instances == []


async def test_smtp_sender_ssl_connect_error_is_retryable(monkeypatch):
    def boom(*args, **kwargs):
        raise TimeoutError("timed out")

    monkeypatch.setattr(smtplib, "SMTP_SSL", boom)
    sender = SmtpEmailSender("smtp.example.com", 465, from_addr="a@b.c", use_ssl=True)
    with pytest.raises(PlatformError) as exc:
        await sender.send(to="x@y.z", subject="s", body="b")
    assert exc.value.code == "PLATFORM_OPERATION_FAILED"
    assert exc.value.retryable is True
    assert exc.value.raw_status == 0


def test_resolve_channel_senders_config_and_env_refs(monkeypatch):
    assert resolve_channel_senders(Settings()) == {}
    assert resolve_channel_senders({}) == {}
    monkeypatch.setenv("SMTP_PASSWORD", "smtp-secret")
    monkeypatch.setenv("SMS_KEY", "sms-secret")
    assert resolve_env_ref("env:SMTP_PASSWORD") == "smtp-secret"
    assert resolve_env_ref("env:SMTP_MISSING") is None
    assert resolve_env_ref("raw-value") is None

    cfg = Settings(smtp_host="smtp.example.com", smtp_port=2525, smtp_username="mailer",
                   smtp_password_ref="env:SMTP_PASSWORD", smtp_from="noreply@example.com",
                   smtp_starttls=False, smtp_timeout_seconds=4.5,
                   sms_api_url="https://sms.example/send", sms_api_key_ref="env:SMS_KEY",
                   sms_sender="AIIS")
    senders = resolve_channel_senders(cfg)
    assert set(senders) == {"email", "sms"}
    email_sender = senders["email"]
    assert isinstance(email_sender, SmtpEmailSender)
    assert email_sender.host == "smtp.example.com"
    assert email_sender.port == 2525
    assert email_sender.username == "mailer"
    assert email_sender.password == "smtp-secret"
    assert email_sender.from_addr == "noreply@example.com"
    assert email_sender.starttls is False
    assert email_sender.timeout == 4.5
    assert email_sender.use_ssl is False

    ssl_cfg = Settings(smtp_host="smtp.example.com", smtp_port=465, smtp_from="a@b.c",
                       smtp_use_ssl=True)
    assert Settings().smtp_use_ssl is False
    ssl_sender = resolve_channel_senders(ssl_cfg)["email"]
    assert ssl_sender.use_ssl is True
    assert ssl_sender.port == 465
    sms_sender = senders["sms"]
    assert isinstance(sms_sender, HttpSmsSender)
    assert sms_sender.api_url == "https://sms.example/send"
    assert sms_sender.api_key == "sms-secret"
    assert sms_sender.sender_name == "AIIS"

    partial = resolve_channel_senders({"smtp_host": "h", "smtp_from": "f@x",
                                       "smtp_password_ref": "env:SMTP_MISSING"})
    assert set(partial) == {"email"}
    assert partial["email"].password == ""
    assert resolve_channel_senders(Settings(smtp_host="smtp.example.com")) == {}


async def test_simulated_channel_path_preserved_when_no_senders_configured():
    adapter, ctx, refs = await _setup()
    svc = NotificationService(adapter, ctx, refs, channel_senders={})
    now = datetime(2026, 3, 10, 10, 0, tzinfo=timezone.utc)
    await svc.resolve_recipients("rule_sim", ["u001"], title="T", body="B",
                                 object_ref="O5", channel="email", now=now)
    summary = await svc.dispatch_due(now=now)
    assert summary["delivered"] == 1
    fields = (await _rows(adapter, ctx, refs["base_notification_outbox"]))[0].fields
    receipt = json.loads(fields["receipt_json"])
    assert receipt["delivered"] is True
    assert receipt["detail"]["type"] == "app_message"
    inspect = await adapter.inspect_assets(ctx)
    assert len(inspect["messages"]) == 1
    message = inspect["messages"][0]
    assert message["data"]["simulated_channel"] == "email"
    assert message["data"]["recipient_address"] == "admin@example.com"
