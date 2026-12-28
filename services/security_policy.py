"""Declarative security policy loading and hot-restart freeze enforcement."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from services.session_service import parse_allowed_workdirs
from session_runtime import parse_bool, resolve_agy_bin

logger = logging.getLogger("agy-telegram-bot")

FreezeDirection = Literal["no_escalate", "no_downgrade"]


@dataclass(frozen=True)
class BoolFreezeSpec:
    attr: str
    env_key: str
    prev_env_key: str
    direction: FreezeDirection
    default: bool = False


FROZEN_BOOL_SPECS: tuple[BoolFreezeSpec, ...] = (
    BoolFreezeSpec(
        attr="require_approval_hook",
        env_key="REQUIRE_APPROVAL_HOOK",
        prev_env_key="AGY_TG_PREV_REQUIRE_HOOK",
        direction="no_downgrade",
    ),
    BoolFreezeSpec(
        attr="require_file_approval",
        env_key="AGY_REQUIRE_FILE_APPROVAL",
        prev_env_key="AGY_TG_PREV_REQUIRE_FILE_APPROVAL",
        direction="no_downgrade",
    ),
    BoolFreezeSpec(
        attr="deny_unknown_tools",
        env_key="AGY_DENY_UNKNOWN_TOOLS",
        prev_env_key="AGY_TG_PREV_DENY_UNKNOWN_TOOLS",
        direction="no_downgrade",
    ),
    BoolFreezeSpec(
        attr="strict_env",
        env_key="AGY_STRICT_ENV",
        prev_env_key="AGY_TG_PREV_STRICT_ENV",
        direction="no_downgrade",
    ),
    BoolFreezeSpec(
        attr="allow_sandbox_off",
        env_key="ALLOW_SANDBOX_OFF",
        prev_env_key="AGY_TG_PREV_ALLOW_SANDBOX_OFF",
        direction="no_escalate",
    ),
    BoolFreezeSpec(
        attr="allow_unsafe_mode",
        env_key="ALLOW_UNSAFE_MODE",
        prev_env_key="AGY_TG_PREV_ALLOW_UNSAFE",
        direction="no_escalate",
    ),
)

HOT_RESTART_PREV_KEYS: frozenset[str] = frozenset(
    {
        "AGY_TG_HOT_RESTART",
        "AGY_TG_PREV_PATH",
        "AGY_TG_PREV_ALLOWED_USERS",
        "AGY_TG_PREV_AGY_BIN",
        "AGY_TG_PREV_ALLOWED_WORKDIRS",
        *(spec.prev_env_key for spec in FROZEN_BOOL_SPECS),
    }
)


@dataclass(frozen=True)
class SecurityPolicySnapshot:
    startup_path: str
    allowed_users: set[int]
    agy_bin: str
    allowed_workdirs: tuple[Path, ...]
    require_approval_hook: bool
    require_file_approval: bool
    deny_unknown_tools: bool
    strict_env: bool
    allow_sandbox_off: bool
    allow_unsafe_mode: bool
    env_sandbox: bool
    env_skip_perms: bool


def pop_hot_restart_prev_state() -> tuple[bool, dict[str, str | None]]:
    """Pop all hot-restart marker and previous-baseline env vars before loading .env."""
    hot_restart = os.environ.pop("AGY_TG_HOT_RESTART", "") == "1"
    prev: dict[str, str | None] = {
        key: os.environ.pop(key, None)
        for key in HOT_RESTART_PREV_KEYS
        if key != "AGY_TG_HOT_RESTART"
    }
    return hot_restart, prev


def _apply_bool_freeze(
    spec: BoolFreezeSpec,
    raw_value: bool,
    *,
    hot_restart: bool,
    prev_val: str | None,
) -> bool:
    if not hot_restart:
        return raw_value
    if spec.direction == "no_downgrade" and prev_val == "1" and not raw_value:
        logger.warning(
            "Blocked %s downgrade across hot /restart; requires SSH systemctl restart.",
            spec.env_key,
        )
        return True
    if spec.direction == "no_escalate" and prev_val == "0" and raw_value:
        logger.warning(
            "Blocked %s escalation across hot /restart; requires SSH systemctl restart.",
            spec.env_key,
        )
        return False
    return raw_value


def resolve_security_policy(
    hot_restart: bool, prev: dict[str, str | None]
) -> SecurityPolicySnapshot:
    """Resolve runtime security settings while enforcing monotonic hot-restart freezes."""
    prev_path = prev.get("AGY_TG_PREV_PATH")
    if hot_restart and prev_path is not None:
        if os.environ.get("PATH", "") != prev_path:
            logger.warning(
                "Blocked PATH modification across hot /restart; requires SSH systemctl restart."
            )
        os.environ["PATH"] = prev_path
    startup_path = os.environ.get("PATH", "")

    raw_allowed = os.environ.get("ALLOWED_USER_IDS", "").strip()
    parsed_allowed: set[int] = {
        int(part.strip()) for part in raw_allowed.split(",") if part.strip()
    }
    prev_allowed_users = prev.get("AGY_TG_PREV_ALLOWED_USERS")
    if hot_restart and prev_allowed_users is not None:
        frozen_allowed = {
            int(part.strip())
            for part in prev_allowed_users.split(",")
            if part.strip()
        }
        if frozen_allowed:
            if parsed_allowed != frozen_allowed:
                logger.warning(
                    "Blocked ALLOWED_USER_IDS change across hot /restart; requires SSH systemctl restart."
                )
            parsed_allowed = frozen_allowed
    if not parsed_allowed:
        raise RuntimeError(
            "ALLOWED_USER_IDS must be set with at least one numeric Telegram user ID."
        )

    resolved_bin = resolve_agy_bin()
    prev_agy_bin = prev.get("AGY_TG_PREV_AGY_BIN")
    if hot_restart and prev_agy_bin:
        if resolved_bin != prev_agy_bin:
            logger.warning(
                "Blocked AGY_BIN change across hot /restart; requires SSH systemctl restart."
            )
        resolved_bin = prev_agy_bin

    allowed_workdirs = parse_allowed_workdirs(os.environ.get("ALLOWED_WORKDIRS"))
    prev_allowed_workdirs = prev.get("AGY_TG_PREV_ALLOWED_WORKDIRS")
    if hot_restart and prev_allowed_workdirs:
        frozen_workdirs = parse_allowed_workdirs(prev_allowed_workdirs)
        if frozen_workdirs and allowed_workdirs != frozen_workdirs:
            logger.warning(
                "Blocked ALLOWED_WORKDIRS modification across hot /restart; requires SSH systemctl restart."
            )
            allowed_workdirs = frozen_workdirs

    env_sandbox = parse_bool(os.environ.get("AGY_SANDBOX"), default=True)
    env_skip_perms = parse_bool(os.environ.get("AGY_SKIP_PERMISSIONS"), default=False)

    raw_bools: dict[str, bool] = {}
    for spec in FROZEN_BOOL_SPECS:
        val = parse_bool(os.environ.get(spec.env_key), default=spec.default)
        if spec.attr == "allow_sandbox_off":
            val = val or (not env_sandbox)
        elif spec.attr == "allow_unsafe_mode":
            val = val or env_skip_perms
        raw_bools[spec.attr] = _apply_bool_freeze(
            spec,
            val,
            hot_restart=hot_restart,
            prev_val=prev.get(spec.prev_env_key),
        )

    return SecurityPolicySnapshot(
        startup_path=startup_path,
        allowed_users=parsed_allowed,
        agy_bin=resolved_bin,
        allowed_workdirs=allowed_workdirs,
        require_approval_hook=raw_bools["require_approval_hook"],
        require_file_approval=raw_bools["require_file_approval"],
        deny_unknown_tools=raw_bools["deny_unknown_tools"],
        strict_env=raw_bools["strict_env"],
        allow_sandbox_off=raw_bools["allow_sandbox_off"],
        allow_unsafe_mode=raw_bools["allow_unsafe_mode"],
        env_sandbox=env_sandbox,
        env_skip_perms=env_skip_perms,
    )


def export_hot_restart_env(bot: object) -> None:
    """Export current security baseline into os.environ before os.execv hot restart."""
    os.environ["AGY_TG_HOT_RESTART"] = "1"
    os.environ["AGY_TG_PREV_PATH"] = str(getattr(bot, "_startup_path", ""))
    allowed_users = getattr(bot, "allowed_users", set())
    os.environ["AGY_TG_PREV_ALLOWED_USERS"] = ",".join(
        str(uid) for uid in sorted(allowed_users)
    )
    os.environ["AGY_TG_PREV_AGY_BIN"] = str(getattr(bot, "agy_bin", ""))
    allowed_workdirs = getattr(bot, "allowed_workdirs", ())
    os.environ["AGY_TG_PREV_ALLOWED_WORKDIRS"] = ",".join(
        str(p) for p in allowed_workdirs
    )
    for spec in FROZEN_BOOL_SPECS:
        os.environ[spec.prev_env_key] = "1" if getattr(bot, spec.attr, False) else "0"
