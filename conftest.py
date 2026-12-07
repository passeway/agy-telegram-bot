"""Pytest global fixtures isolating runtime state/audit/marker files during tests."""

from __future__ import annotations

from pathlib import Path

import pytest

import bot as bot_mod


@pytest.fixture(autouse=True)
def _isolate_bot_runtime_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bot_mod, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(bot_mod, "AUDIT_LOG_FILE", tmp_path / "approval_audit.jsonl")
    monkeypatch.setattr(bot_mod, "RESTART_MARKER", tmp_path / ".restart_notify.json")
