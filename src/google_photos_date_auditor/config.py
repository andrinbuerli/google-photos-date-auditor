"""Application configuration, composed with Hydra from ``configs/config.yaml``.

Precedence (lowest to highest): packaged YAML defaults, Hydra overrides (``--set key=value``),
dedicated CLI flags. HOT mode is intentionally not configurable here; only ``--hot`` enables it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import platformdirs
from hydra import compose, initialize_config_dir
from hydra.errors import HydraException
from omegaconf import OmegaConf
from omegaconf.errors import OmegaConfBaseException

CONFIG_DIR = Path(__file__).parent / "configs"
APP_NAME = "google-photos-date-auditor"


class ConfigError(ValueError):
    """A configuration value is invalid."""


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Validated settings. See ``configs/config.yaml`` for descriptions and units."""

    timezone: str | None
    tolerance_seconds: float
    num_workers: int
    num_download_workers: int
    num_write_workers: int
    output_dir: Path
    page_size: int
    details_batch_size: int
    requests_per_second: float
    max_attempts: int
    backoff_base_seconds: float
    backoff_max_seconds: float
    request_timeout_seconds: float
    include_uncertain: bool
    stop_on_failure: bool
    auth_dir: Path
    provider: str
    mock_library: Path | None
    remote_port: int

    def zone(self) -> ZoneInfo:
        """The configured default zone (for photos without a location).

        Raises:
            ConfigError: If none is set (``timezone: null``) or the name is not a known IANA
                zone.
        """
        if self.timezone is None:
            raise ConfigError("no default timezone is set; pass --timezone ZONE")
        try:
            return ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ConfigError(f"unknown timezone {self.timezone!r}") from exc

    def with_overrides(self, **values: Any) -> AppConfig:
        """Copy with non-``None`` values replaced, then validated.

        Raises:
            ConfigError: If a key is unknown or a value is invalid.
        """
        known = {f.name for f in fields(self)}
        unknown = set(values) - known
        if unknown:
            raise ConfigError(f"unknown setting(s): {', '.join(sorted(unknown))}")
        changes = {k: v for k, v in values.items() if v is not None}
        for key in ("output_dir", "auth_dir", "mock_library"):
            if key in changes:
                changes[key] = Path(changes[key]).expanduser()
        updated = replace(self, **changes)
        updated.validate()
        return updated

    def validate(self) -> None:
        """Check ranges and enumerations.

        Raises:
            ConfigError: On the first invalid value.
        """
        if self.timezone is not None:
            self.zone()
        positive_ints = (
            "num_workers",
            "num_download_workers",
            "num_write_workers",
            "page_size",
            "details_batch_size",
            "max_attempts",
        )
        for name in positive_ints:
            if getattr(self, name) < 1:
                raise ConfigError(f"{name} must be >= 1")
        for name in (
            "tolerance_seconds",
            "requests_per_second",
            "backoff_base_seconds",
            "backoff_max_seconds",
        ):
            if getattr(self, name) < 0:
                raise ConfigError(f"{name} must be >= 0")
        if self.request_timeout_seconds <= 0:
            raise ConfigError("request_timeout_seconds must be > 0")
        if not 1 <= self.remote_port <= 65535:
            raise ConfigError("remote_port must be between 1 and 65535")
        if self.provider not in ("google", "mock"):
            raise ConfigError("provider must be 'google' or 'mock'")
        if self.provider == "mock" and self.mock_library is None:
            raise ConfigError("provider 'mock' needs mock_library (path to a JSON library)")


def load_config(overrides: Sequence[str] = ()) -> AppConfig:
    """Compose the packaged defaults with Hydra overrides and validate.

    Args:
        overrides: Hydra override strings such as ``"requests_per_second=1"``.

    Raises:
        ConfigError: If an override is malformed or a value is invalid.
    """
    try:
        with initialize_config_dir(config_dir=str(CONFIG_DIR), version_base="1.3"):
            composed = compose(config_name="config", overrides=list(overrides))
    except (HydraException, OmegaConfBaseException) as exc:
        raise ConfigError(f"invalid configuration override: {exc}") from exc
    raw = OmegaConf.to_container(composed, resolve=True)
    if not isinstance(raw, dict):
        raise ConfigError("configuration root must be a mapping")
    data = {str(key): value for key, value in raw.items()}
    try:
        config = AppConfig(
            timezone=None if data["timezone"] is None else str(data["timezone"]),
            tolerance_seconds=float(data["tolerance_seconds"]),
            num_workers=int(data["num_workers"]),
            num_download_workers=int(data["num_download_workers"]),
            num_write_workers=int(data["num_write_workers"]),
            output_dir=Path(str(data["output_dir"])).expanduser(),
            page_size=int(data["page_size"]),
            details_batch_size=int(data["details_batch_size"]),
            requests_per_second=float(data["requests_per_second"]),
            max_attempts=int(data["max_attempts"]),
            backoff_base_seconds=float(data["backoff_base_seconds"]),
            backoff_max_seconds=float(data["backoff_max_seconds"]),
            request_timeout_seconds=float(data["request_timeout_seconds"]),
            include_uncertain=_bool(data["include_uncertain"], "include_uncertain"),
            stop_on_failure=_bool(data["stop_on_failure"], "stop_on_failure"),
            auth_dir=(
                Path(str(data["auth_dir"])).expanduser()
                if data.get("auth_dir")
                else Path(platformdirs.user_config_dir(APP_NAME)) / "auth"
            ),
            provider=str(data["provider"]),
            mock_library=(
                Path(str(data["mock_library"])).expanduser() if data.get("mock_library") else None
            ),
            remote_port=int(data["remote_port"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, ConfigError):
            raise
        raise ConfigError(f"invalid configuration: {exc}") from exc
    config.validate()
    return config


def _bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{name} must be true or false")
    return value
