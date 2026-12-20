"""Stoplet operational reports. This path has no install, network or storage dependency."""
from __future__ import annotations

from collections import deque
from collections.abc import Callable
from datetime import date
from typing import Literal
import hashlib
import json
from pathlib import Path
import re
import threading
import time
import unicodedata

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
import requests

PATH = "/v1/stoplet/bug-report"
_CONTRACT = json.loads(Path(__file__).with_name("stoplet-report.json").read_text(encoding="utf-8"))
_FEATURES = {item["id"]: item for item in _CONTRACT["features"]}
_FORBIDDEN = [re.compile(pattern, re.IGNORECASE) for pattern in _CONTRACT["forbidden"]]


_ERRORS = {
    ("map", "blank"): "MAP_REFRESH_FAILED",
    ("search", "load"): "SEARCH_LOAD_FAILED",
    ("departures", "load"): "BOARD_LOAD_FAILED",
    ("departures", "stale"): "BOARD_UPDATE_FAILED",
    ("routes", "load"): "ROUTE_LOAD_FAILED",
}


class Versions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    app_version: str = Field(pattern=r"^[0-9]{1,3}\.[0-9]{1,3}(?:\.[0-9]{1,3})?$")
    build: str = Field(pattern=r"^[0-9]{1,6}$")
    ios_version: str = Field(pattern=r"^[0-9]{1,2}(?:\.[0-9]{1,2}){0,2}$")
    device_family: Literal["iPhone", "iPad"] | None = None
    device_model: str | None = Field(None, pattern=r"^(iPhone|iPad)[0-9]{1,2},[0-9]{1,2}$")
    catalogue_date: str | None = Field(None, pattern=r"^20[0-9]{2}-[0-9]{2}-[0-9]{2}$")
    error_code: str | None = None
    crash_category: Literal[
        "Bad access", "Abnormal termination", "Illegal instruction", "Watchdog", "Task timeout", "File lock"
    ] | None = None
    network_failure: Literal["timeout", "offline", "disconnected", "dns", "connection", "tls"] | None = None

    @model_validator(mode="after")
    def validate_context(self) -> Versions:
        if self.device_model and (not self.device_family or not self.device_model.startswith(self.device_family)):
            raise ValueError("Device model requires its matching family.")
        if self.catalogue_date:
            date.fromisoformat(self.catalogue_date)
        if self.network_failure and not self.error_code:
            raise ValueError("Network category requires an operational error.")
        return self


class Report(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    feature: str
    problem: str
    place: str = Field(default="", max_length=100)
    details: Versions | None = None

    @field_validator("place")
    @classmethod
    def public_place(cls, value: str) -> str:
        name = unicodedata.normalize("NFC", value).strip(" ")
        if not name:
            return ""
        check = unicodedata.normalize("NFKC", name)
        if (
            not any(c.isalpha() for c in check)
            or any(
                unicodedata.category(c)[0] not in "LM" and not c.isdecimal()
                and c not in _CONTRACT["punctuation"] for c in check
            )
            or sum(c.isdecimal() for c in check) >= 7
            or any(pattern.search(check) for pattern in _FORBIDDEN)
        ):
            raise ValueError("Enter a public station or place name only.")
        return name

    @model_validator(mode="after")
    def check_choices(self) -> Report:
        if self.problem not in _FEATURES.get(self.feature, {}).get("problems", {}):
            raise ValueError("Choose an affected feature and problem.")
        if self.feature == "website" and self.details is not None:
            raise ValueError("Website reports have no app details.")
        if self.details:
            if self.details.crash_category and (
                (self.feature, self.problem) != ("stability", "crash")
                or int(self.details.ios_version.split(".")[0]) < 27
            ):
                raise ValueError("Unexpected crash category.")
            code = self.details.error_code
            if code is not None and code != _ERRORS.get((self.feature, self.problem)):
                raise ValueError("Error does not match this problem.")
            if self.details.catalogue_date and self.feature not in {"map", "departures", "routes"}:
                raise ValueError("Unexpected catalogue information.")
        return self

    def issue(self) -> tuple[str, str]:
        feature = _FEATURES[self.feature]
        problem = feature["problems"][self.problem]
        lines = [f"**Feature** · {feature['label']}", f"**Problem** · {problem}"]
        if self.place:
            lines.append(f"**Affected station or place** · {self.place}")
        if self.details:
            version = self.details
            lines.extend([
                f"**App version** · {version.app_version} ({version.build})",
                f"**iOS version** · {version.ios_version}",
            ])
            for label, value in (
                ("Device family", version.device_family),
                ("Model code", version.device_model),
                ("Transport catalogue", version.catalogue_date),
                ("Recent error", version.error_code),
                ("Crash category", version.crash_category),
                ("Network failure", version.network_failure),
            ):
                if value:
                    lines.append(f"**{label}** · {value}")
        return f"[Stoplet] {feature['label']} — {problem}", "\n\n".join(lines)


class Intake:
    """Per-process rolling limits. Never key a request on a person, network or device."""

    def __init__(self, limit: int = 30) -> None:
        self.limit = limit
        self._lock = threading.Lock()
        self._attempts: deque[float] = deque()
        self._pending: set[bytes] = set()
        self._sent: dict[bytes, float] = {}

    def deliver(self, content: str, send: Callable[[], None]) -> None:
        key = hashlib.sha256(content.encode()).digest()
        with self._lock:
            now = time.monotonic()
            while self._attempts and self._attempts[0] <= now - 60:
                self._attempts.popleft()
            self._sent = {k: until for k, until in self._sent.items() if until > now}
            if key in self._sent:
                return
            if key in self._pending or len(self._attempts) >= self.limit:
                raise HTTPException(429, "Please wait a minute and try again.")
            self._attempts.append(now)
            self._pending.add(key)
        try:
            send()
            with self._lock:
                self._sent[key] = time.monotonic() + 120
        finally:
            with self._lock:
                self._pending.discard(key)


reports = Intake()
contacts = Intake(limit=12)

_CREATE = """mutation StopletReport($input: IssueCreateInput!) {
  issueCreate(input: $input) { success }
}"""


def submit(report: Report, *, key: str, team: str) -> None:
    if not key or not team:
        raise HTTPException(503, "Reporting is unavailable. Please try again later.")
    title, description = report.issue()

    def send() -> None:
        try:
            response = requests.post(
                "https://api.linear.app/graphql",
                headers={"Authorization": key},
                json={"query": _CREATE, "variables": {"input": {
                    "teamId": team, "title": title, "description": description,
                }}},
                timeout=10,
                allow_redirects=False,
            )
            if response.status_code == 200:
                data = response.json()
                if not data.get("errors") and data["data"]["issueCreate"]["success"] is True:
                    return
        except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError):
            pass
        raise HTTPException(502, "We couldn’t confirm delivery. Please try again.")

    reports.deliver(description, send)
