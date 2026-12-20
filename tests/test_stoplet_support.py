from __future__ import annotations

from types import SimpleNamespace

import pytest
import requests
from fastapi.testclient import TestClient

from relay import main, stoplet_support as support

BASIC = {"feature": "departures", "problem": "load"}
VERSIONS = {"app_version": "0.2.3", "build": "7", "ios_version": "26"}
ORIGIN = {"origin": "https://beacontools.cc"}


@pytest.fixture
def intake(monkeypatch):
    calls = []
    monkeypatch.setenv("STOPLET_LINEAR_API_KEY", "lin_api_fake_stoplet")
    monkeypatch.setenv("STOPLET_LINEAR_TEAM_ID", "only-stoplet")
    monkeypatch.setenv("LINEAR_REPORTER_API_KEY", "lin_api_fake_other")
    monkeypatch.setenv("LINEAR_TEAM_DEFAULT_ID", "never-this-team")
    monkeypatch.setattr(support, "reports", support.Intake())
    monkeypatch.setattr(support, "contacts", support.Intake())
    for name in ("_client_ip", "_network_tag", "_connect", "_post_linear_issue"):
        monkeypatch.setattr(main, name, lambda *a, **kw: pytest.fail("Used shared identity/storage/routing"))

    def fake_post(url, **kwargs):
        assert url == "https://api.linear.app/graphql"
        assert kwargs["headers"] == {"Authorization": "lin_api_fake_stoplet"}
        assert kwargs["allow_redirects"] is False
        calls.append(kwargs["json"]["variables"]["input"])
        return SimpleNamespace(status_code=200, json=lambda: {"data": {"issueCreate": {"success": True}}})

    monkeypatch.setattr(support.requests, "post", fake_post)
    return TestClient(main.app), calls


def test_only_reviewed_operational_data(intake):
    client, calls = intake
    response = client.post(support.PATH, json=BASIC, headers={"fly-client-ip": "192.0.2.1"})
    assert response.json() == {"ok": True}
    assert response.headers["cache-control"] == "no-store"
    assert client.post(support.PATH, json={**BASIC, "place": "  "}, headers=ORIGIN).json() == response.json()
    assert calls == [{
        "title": "[Stoplet] Departures — Board fails to load",
        "teamId": "only-stoplet",
        "description": "**Feature** · Departures\n\n**Problem** · Board fails to load",
    }]
    response = client.post(support.PATH, headers=ORIGIN, json={**BASIC, "place": " Zürich HB ", "details": VERSIONS})
    assert response.status_code == 200
    assert calls[1] == {**calls[0], "description": calls[0]["description"] +
                       "\n\n**Affected station or place** · Zürich HB\n\n**App version** · 0.2.3 (7)\n\n**iOS version** · 26"}


@pytest.mark.parametrize("name", ["Oslo S", "Shinjuku Station", "新宿駅", "محطة القاهرة", "Gare de l’Est", "東" * 100])
def test_public_place(intake, name):
    client, calls = intake
    assert client.post(support.PATH, json={**BASIC, "place": name}).status_code == 200
    assert calls[0]["description"].endswith(name)


@pytest.mark.parametrize("extra", [
    {"feature": "unknown"}, {"problem": "crash"}, {"problem": "custom title"}, {"reply_email": "omit@example.test"},
    {"details": {**VERSIONS, "id": "private"}}, {"details": {**VERSIONS, "ios_version": "my phone"}},
    {"details": {**VERSIONS, "build": "123456789"}}, {"details": {"app_version": "0.2.3"}},
    {"feature": "website", "details": VERSIONS}, {"location": "here"}, {"logs": []}, {"install_id": "fake"},
    *[{"place": p} for p in ["user@example.test", "https://example.test", "example.test", "+41 44 123 45 67",
        "Station 47.3, 8.5", "47.37 8.55", "47° N 8° E", "lin_api_example", "API key example", "token secret",
        "Bearer test", "password=example", "a\nb", "東" * 101, "＠example", "foo\u200bbar", "１２３４５６７foo"]],
])
def test_rejected_data_never_echoed_or_delivered(intake, extra):
    client, calls = intake
    response = client.post(support.PATH, json={**BASIC, **extra})
    assert response.status_code == 422
    assert response.json() == {"detail": "Check the report choices and public place name."}
    assert calls == []


def test_boundaries(intake, monkeypatch):
    client, calls = intake
    assert client.post(support.PATH, content=b"x" * 2049).status_code == 413
    assert client.post(support.PATH, files={"file": ("secret.log", b"fake")}).status_code == 422
    assert client.post(support.PATH, json=BASIC, headers={"origin": "https://invalid.example"}).status_code == 403
    assert client.post("/v1/site/bug-report", data={"title": "test", "description": "old", "product": "stoplet"}).status_code == 422
    for key in ("STOPLET_LINEAR_API_KEY", "STOPLET_LINEAR_TEAM_ID"):
        with monkeypatch.context() as patch:
            patch.delenv(key)
            assert client.post(support.PATH, json=BASIC).status_code == 503
    assert not calls


def test_retry_after_failure_and_aggregate_expiry(intake, monkeypatch):
    client, calls = intake
    now = 0
    monkeypatch.setattr(support, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(support, "reports", support.Intake(limit=3))
    with monkeypatch.context() as patch:
        patch.setattr(support.requests, "post", lambda *a, **kw: SimpleNamespace(
            status_code=200, json=lambda: {"errors": [{"message": "private"}], "data": {"issueCreate": {"success": True}}}))
        response = client.post(support.PATH, json=BASIC)
        assert response.status_code == 502 and "private" not in response.text
        def timeout(*args, **kwargs):
            raise requests.Timeout("private")
        patch.setattr(support.requests, "post", timeout)
        assert client.post(support.PATH, json=BASIC).status_code == 502
    assert client.post(support.PATH, json=BASIC).status_code == 200
    assert client.post(support.PATH, json={**BASIC, "place": "Oslo S"}).status_code == 429
    now = 121
    assert client.post(support.PATH, json=BASIC).status_code == 200
    assert len(calls) == 2


def test_contact_is_separate_and_private(intake, monkeypatch):
    client, calls = intake
    sent = []

    class Mail:
        def __init__(self, *args, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def starttls(self): pass
        def send_message(self, message): sent.append(message)

    monkeypatch.setattr(main.smtplib, "SMTP", Mail)
    monkeypatch.setenv("RELAY_CONTACT_SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("RELAY_CONTACT_FROM", "support@example.test")
    monkeypatch.setenv("RELAY_CONTACT_TO_GENERAL", "other@example.test")
    monkeypatch.setenv("RELAY_CONTACT_TO_PRIVACY", "privacy@example.test")
    monkeypatch.setenv("RELAY_CONTACT_TO_STOPLET", "feedback@example.test")
    for topic in ("general", "mobile_testing", "privacy"):
        payload = {"category": topic, "subject": "[Stoplet] Question", "message": "Test", "product": "stoplet"}
        for _ in range(2):
            assert client.post("/v1/site/contact", json=payload).status_code == 200
    assert [m["To"] for m in sent] == ["feedback@example.test", "feedback@example.test", "privacy@example.test"]
    assert all("Routing reference" not in m.get_body(preferencelist=("plain",)).get_content() for m in sent)
    assert not calls


def test_optional_diagnostics_are_preview_values_only(intake):
    client, calls = intake
    info = dict(VERSIONS, device_family="iPhone", device_model="iPhone17,3",
                catalogue_date="2026-10-03", error_code="BOARD_LOAD_FAILED", network_failure="timeout")
    assert client.post(support.PATH, json={**BASIC, "details": info}).status_code == 200
    assert calls[0]["description"].split("\n\n")[4:] == [
        "**Device family** · iPhone", "**Model code** · iPhone17,3",
        "**Transport catalogue** · 2026-10-03", "**Recent error** · BOARD_LOAD_FAILED",
        "**Network failure** · timeout",
    ]
    assert client.post(support.PATH, json={**BASIC, "details": dict(VERSIONS, device_family="iPad")}).status_code == 200
    assert calls[1]["description"].endswith("**Device family** · iPad")


@pytest.mark.parametrize("fields", [
    {"device_model": "iPhone17,3"}, {"device_family": "iPhone", "device_model": "iPad15,1"},
    {"device_family": "Jane’s iPhone"}, {"device_family": "iPhone", "device_model": "iPhone17,3-1234"},
    {"catalogue_date": "2026-02-31"}, {"catalogue_date": "local-source"},
    {"network_failure": "offline"}, {"error_code": "ROUTE_LOAD_FAILED"},
    {"error_code": "BOARD_LOAD_FAILED", "network_failure": "example.test"},
    {"error_code": "stack trace"}, {"crash_report": "log"}, {"device_id": "1234"},
])
def test_unsafe_or_unrelated_diagnostics_are_rejected(intake, fields):
    client, calls = intake
    response = client.post(support.PATH, json={**BASIC, "details": {**VERSIONS, **fields}})
    assert response.status_code == 422
    assert not calls


def test_stoplet_crash_category_requires_supported_crash_report(intake):
    client, calls = intake
    details = {**VERSIONS, "ios_version": "27.0", "crash_category": "Watchdog"}
    body = {"feature": "stability", "problem": "crash", "details": details}
    for invalid in [
        {**body, **BASIC}, {**body, "problem": "freeze"},
        {**body, "details": {**details, "ios_version": "26.5"}},
        {**body, "details": {**details, "crash_category": "arbitrary text"}},
        {**body, "details": {**details, "stack": "raw"}},
    ]:
        assert client.post(support.PATH, json=invalid).status_code == 422
    assert not calls
    assert client.post(support.PATH, json=body).json() == {"ok": True}
    assert calls[0]["description"].endswith("**Crash category** · Watchdog")
