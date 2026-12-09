from pathlib import Path

import pytest

from google_photos_date_auditor.config import ConfigError, load_config


def test_defaults() -> None:
    config = load_config()
    assert config.timezone is None  # asked for during the audit
    assert config.tolerance_seconds == 2.0
    assert config.num_workers == 8
    assert config.num_write_workers == 1
    assert config.output_dir == Path("photo_audit")
    assert not config.include_uncertain
    with pytest.raises(ConfigError, match="--timezone"):
        config.zone()


def test_config_has_no_hot_switch() -> None:
    assert not hasattr(load_config(), "hot")
    with pytest.raises(ConfigError):
        load_config(["hot=true"])


def test_hydra_overrides() -> None:
    config = load_config(["requests_per_second=0.5", "timezone=America/New_York"])
    assert config.requests_per_second == 0.5
    assert config.zone().key == "America/New_York"


def test_cli_overrides_take_precedence() -> None:
    config = load_config(["num_workers=3", "timezone=Europe/Zurich"]).with_overrides(
        num_workers=5, timezone=None
    )
    assert config.num_workers == 5
    assert config.timezone == "Europe/Zurich"


@pytest.mark.parametrize(
    "overrides",
    [
        ["timezone=Mars/Base"],
        ["num_workers=0"],
        ["tolerance_seconds=-1"],
        ["provider=other"],
        ["provider=mock"],
        ["include_uncertain=maybe"],
        ["include_whatsapp=true"],  # removed: WhatsApp fixes follow the confidence rules
        ["request_timeout_seconds=0"],
        ["===bad"],
    ],
)
def test_invalid_values(overrides) -> None:
    with pytest.raises(ConfigError):
        load_config(overrides)


def test_unknown_cli_override() -> None:
    with pytest.raises(ConfigError):
        load_config().with_overrides(bogus=1)


def test_remote_port_default_and_range() -> None:
    assert load_config().remote_port == 3333
    assert load_config(["remote_port=8080"]).remote_port == 8080
    for bad in ("0", "65536"):
        with pytest.raises(ConfigError, match="remote_port"):
            load_config([f"remote_port={bad}"])
