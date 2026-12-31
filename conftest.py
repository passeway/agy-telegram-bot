"""Pytest global fixtures isolating runtime state/audit/marker files during tests."""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("PTB_TIMEDELTA", "1")

import pytest

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import bot as bot_mod  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_bot_runtime_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bot_mod, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(bot_mod, "SCHEDULES_FILE", tmp_path / "schedules.json")
    monkeypatch.setattr(bot_mod, "AUDIT_LOG_FILE", tmp_path / "approval_audit.jsonl")
    monkeypatch.setattr(bot_mod, "RESTART_MARKER", tmp_path / ".restart_notify.json")
