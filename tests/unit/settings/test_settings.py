from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from content_factory.config.settings import (
    GeneratorSettings,
    Settings,
    SupplierSettings,
    TitlesSettings,
    build_supplier_config,
    get_settings,
    load_settings,
    load_supplier_settings,
    prepare_data_dirs,
)
from content_factory.constants import (
    ARCHIVE_DIR,
    CONFIG_DIR,
    CONTENT_DIR,
    DB_DIR,
    GENERATED_DIR,
    INCIDENTS_DIR,
    PREVIEW_DIR,
    QUERIES_DIR,
    SUPPLIERS_DIR,
)
from content_factory.exceptions import ConfigError
from content_factory.schemas.config.runtime import (
    CaptchaConfig,
    DeliveryConfig,
    DownloadConfig,
    FilterConfig,
    GeneratorConfig,
    LanguageConfig,
    RunConfig,
    RuntimeConfig,
    SearchConfig,
    SessionConfig,
)

_ENV_NAMES = (
    "CONTENT_FACTORY_DATA_DIR",
    "CONTENT_FACTORY_LOG_LEVEL",
    "CONTENT_FACTORY_DELIVERY_TOKEN",
    "CONTENT_FACTORY_DELIVERY_RETENTION_HOURS",
    "CONTENT_FACTORY_INCIDENTS_DATA_DIR",
    "CONTENT_FACTORY_INCIDENTS_RETENTION_DAYS",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
)

_DATA_DIRS = (
    CONFIG_DIR,
    DB_DIR,
    CONTENT_DIR,
    ARCHIVE_DIR,
    QUERIES_DIR,
    GENERATED_DIR,
    PREVIEW_DIR,
    INCIDENTS_DIR,
    SUPPLIERS_DIR,
)

_SUPPLIER_ENV_NAMES = (
    "SUPPLIER_MCP_URL",
    "SUPPLIER_PROFILE_ID",
    "SUPPLIER_BITBROWSER_URL",
    "SUPPLIER_MAX_VIEWS",
    "SUPPLIER_MAX_FOLLOWERS",
    "SUPPLIER_MIN_DURATION",
    "SUPPLIER_MAX_VIDEO_DURATION",
    "SUPPLIER_MIN_AGE_DAYS",
    "SUPPLIER_MAX_VIDEOS_PER_AUTHOR",
    "SUPPLIER_PAUSE_SCROLL_MIN",
    "SUPPLIER_PAUSE_SCROLL_MAX",
    "SUPPLIER_PAGE_SETTLE_MIN",
    "SUPPLIER_PAGE_SETTLE_MAX",
    "SUPPLIER_CAPTCHA_COOLDOWN_MIN",
    "SUPPLIER_CAPTCHA_COOLDOWN_MAX",
    "SUPPLIER_PROBE_WORKERS",
    "SUPPLIER_PROXY",
    "SUPPLIER_HTTP_DIRECT",
    "SUPPLIER_HEADLESS",
    "SUPPLIER_MCP_TIMEOUT",
    "SUPPLIER_CLOSE_PROFILE_AFTER_CRAWL",
)


def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def _clear_supplier_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _SUPPLIER_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def test_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)

    settings = Settings()

    assert settings.data_dir == Path("app_data")
    assert settings.log_level == "INFO"
    assert settings.telegram_bot_token is None
    assert settings.telegram_chat_id is None
    assert settings.delivery_token is None
    assert settings.delivery_retention_hours == 24
    assert settings.incidents_data_dir is None
    assert settings.incidents_retention_days == 14


def test_environment_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CONTENT_FACTORY_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")

    settings = Settings()

    assert settings.data_dir == tmp_path
    assert settings.log_level == "DEBUG"
    assert settings.telegram_bot_token == "token"
    assert settings.telegram_chat_id == "42"


def test_delivery_environment_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("CONTENT_FACTORY_DELIVERY_TOKEN", "secret")
    monkeypatch.setenv("CONTENT_FACTORY_DELIVERY_RETENTION_HOURS", "6")

    settings = Settings()

    assert settings.delivery_token == "secret"
    assert settings.delivery_retention_hours == 6


def test_blank_delivery_token_becomes_none(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("CONTENT_FACTORY_DELIVERY_TOKEN", "   ")

    assert Settings().delivery_token is None


def test_delivery_retention_must_be_positive(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("CONTENT_FACTORY_DELIVERY_RETENTION_HOURS", "0")

    with pytest.raises(ValidationError):
        Settings()


def test_blank_telegram_values_become_none(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "   ")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "")

    settings = Settings()

    assert settings.telegram_bot_token is None
    assert settings.telegram_chat_id is None


def test_unknown_log_level_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("CONTENT_FACTORY_LOG_LEVEL", "TRACE")

    with pytest.raises(ValidationError):
        Settings()


def test_llm_endpoint_is_shared_and_models_are_per_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "TITLES_MODEL", "GENERATOR_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "shared-secret")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://llm.test/v1")
    monkeypatch.setenv("TITLES_MODEL", "titles-model")
    monkeypatch.setenv("GENERATOR_MODEL", "generator-model")

    titles = TitlesSettings()
    generator = GeneratorSettings()

    for settings in (titles, generator):
        assert settings.api_key is not None
        assert settings.api_key.get_secret_value() == "shared-secret"
        assert settings.api_url == "http://llm.test/v1"
    assert titles.model == "titles-model"
    assert generator.model == "generator-model"


def test_titles_model_does_not_change_the_generator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GENERATOR_MODEL", raising=False)
    monkeypatch.setenv("TITLES_MODEL", "titles-model")

    assert GeneratorSettings().model == "deepseek-v4.1-flash"


def test_generator_model_does_not_change_titles(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TITLES_MODEL", raising=False)
    monkeypatch.setenv("GENERATOR_MODEL", "generator-model")

    assert TitlesSettings().model == "deepseek-v4.1-flash"


_GENERATOR_ENV_NAMES = (
    "GENERATOR_MAX_SERVERS",
    "GENERATOR_ITEMS_PER_SERVER",
    "GENERATOR_SERVER_READY_TIMEOUT",
    "GENERATOR_COMFY_HEALTH_TIMEOUT",
    "GENERATOR_COLD_START_TIMEOUT",
    "GENERATOR_VIDEO_TIMEOUT",
    "GENERATOR_MAX_COST_PER_HOUR",
    "GENERATOR_MAX_INET_COST_PER_GB",
    "GENERATOR_INET_DOWN",
    "GENERATOR_IMAGE_GB",
    "GENERATOR_VIDEO_GB",
    "GENERATOR_AVG_VIDEO_MIN",
)


def test_generator_rent_and_traffic_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _GENERATOR_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)

    settings = GeneratorSettings()

    assert settings.max_servers == 1
    assert settings.items_per_server == 50
    assert settings.server_ready_timeout == 3600
    assert settings.comfy_health_timeout == 300
    assert settings.cold_start_timeout == 900
    assert settings.video_timeout == 600
    assert settings.max_cost_per_hour == 1.0
    assert settings.max_inet_cost_per_gb == 0.004
    assert settings.inet_down == 500
    assert settings.image_gb == 8.0
    assert settings.video_gb == 0.005
    assert settings.avg_video_min == 5.0


def test_generator_rent_and_traffic_environment_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in _GENERATOR_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GENERATOR_MAX_SERVERS", "2")
    monkeypatch.setenv("GENERATOR_ITEMS_PER_SERVER", "10")
    monkeypatch.setenv("GENERATOR_SERVER_READY_TIMEOUT", "7200")
    monkeypatch.setenv("GENERATOR_COMFY_HEALTH_TIMEOUT", "120")
    monkeypatch.setenv("GENERATOR_COLD_START_TIMEOUT", "1200")
    monkeypatch.setenv("GENERATOR_VIDEO_TIMEOUT", "900")
    monkeypatch.setenv("GENERATOR_MAX_COST_PER_HOUR", "0.8")
    monkeypatch.setenv("GENERATOR_MAX_INET_COST_PER_GB", "0.002")
    monkeypatch.setenv("GENERATOR_INET_DOWN", "1000")
    monkeypatch.setenv("GENERATOR_IMAGE_GB", "6.5")
    monkeypatch.setenv("GENERATOR_VIDEO_GB", "0.01")
    monkeypatch.setenv("GENERATOR_AVG_VIDEO_MIN", "7.5")

    settings = GeneratorSettings()

    assert settings.max_servers == 2
    assert settings.items_per_server == 10
    assert settings.server_ready_timeout == 7200
    assert settings.comfy_health_timeout == 120
    assert settings.cold_start_timeout == 1200
    assert settings.video_timeout == 900
    assert settings.max_cost_per_hour == 0.8
    assert settings.max_inet_cost_per_gb == 0.002
    assert settings.inet_down == 1000
    assert settings.image_gb == 6.5
    assert settings.video_gb == 0.01
    assert settings.avg_video_min == 7.5


def test_load_settings_creates_data_directories(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_env(monkeypatch)
    data_dir = tmp_path / "data"
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(data_dir))

    settings = load_settings()

    assert settings.data_dir == data_dir
    for name in _DATA_DIRS:
        assert (data_dir / name).is_dir()


def test_prepare_data_dirs_creates_all_data_directories(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_env(monkeypatch)
    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir)

    prepare_data_dirs(settings)

    for name in _DATA_DIRS:
        assert (data_dir / name).is_dir()


def test_get_settings_reads_environment_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path / "first"))

    first = get_settings()
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path / "second"))

    assert get_settings() is first
    get_settings.cache_clear()
    assert get_settings().data_dir == tmp_path / "second"


def test_get_settings_leaves_data_directory_untouched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_env(monkeypatch)
    data_dir = tmp_path / "data"
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(data_dir))

    settings = get_settings()

    assert settings.data_dir == data_dir
    assert not data_dir.exists()


def test_load_settings_wraps_filesystem_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("CONTENT_FACTORY_DATA_DIR", str(tmp_path / "data"))

    def _deny(self: Path, *args: object, **kwargs: object) -> None:
        raise OSError("permission denied")

    monkeypatch.setattr(Path, "mkdir", _deny)

    with pytest.raises(ConfigError, match="permission denied"):
        load_settings()


def test_supplier_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_supplier_env(monkeypatch)

    settings = load_supplier_settings()

    assert settings.mcp_url == "http://127.0.0.1:8765"
    assert settings.profile_id == ""
    assert settings.max_video_duration == 60
    assert settings.max_videos_per_author == 1
    assert settings.proxy == ""
    assert settings.http_direct is False
    assert settings.close_profile_after_crawl is True


def test_supplier_environment_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_supplier_env(monkeypatch)
    monkeypatch.setenv("SUPPLIER_PROFILE_ID", "profile-9")
    monkeypatch.setenv("SUPPLIER_PROXY", "socks5://proxy:1080")
    monkeypatch.setenv("SUPPLIER_HTTP_DIRECT", "true")
    monkeypatch.setenv("SUPPLIER_MAX_VIDEO_DURATION", "120")
    monkeypatch.setenv("SUPPLIER_MAX_VIEWS", "5000")

    settings = load_supplier_settings()

    assert settings.profile_id == "profile-9"
    assert settings.proxy == "socks5://proxy:1080"
    assert settings.http_direct is True
    assert settings.max_video_duration == 120
    assert settings.max_views == 5000


def test_supplier_duration_order_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_supplier_env(monkeypatch)
    monkeypatch.setenv("SUPPLIER_MIN_DURATION", "90")
    monkeypatch.setenv("SUPPLIER_MAX_VIDEO_DURATION", "60")

    with pytest.raises(ConfigError, match="настройки поставщика"):
        load_supplier_settings()


@pytest.mark.parametrize(
    ("minimum", "maximum", "label"),
    [
        (
            "SUPPLIER_PAUSE_SCROLL_MIN",
            "SUPPLIER_PAUSE_SCROLL_MAX",
            "SUPPLIER_PAUSE_SCROLL",
        ),
        ("SUPPLIER_PAGE_SETTLE_MIN", "SUPPLIER_PAGE_SETTLE_MAX", "SUPPLIER_PAGE_SETTLE"),
        (
            "SUPPLIER_CAPTCHA_COOLDOWN_MIN",
            "SUPPLIER_CAPTCHA_COOLDOWN_MAX",
            "SUPPLIER_CAPTCHA_COOLDOWN",
        ),
    ],
)
def test_supplier_range_pairs_are_checked(
    monkeypatch: pytest.MonkeyPatch,
    minimum: str,
    maximum: str,
    label: str,
) -> None:
    _clear_supplier_env(monkeypatch)
    monkeypatch.setenv(minimum, "20")
    monkeypatch.setenv(maximum, "10")

    with pytest.raises(ConfigError, match=label):
        load_supplier_settings()


def test_supplier_accepts_single_video_per_author(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_supplier_env(monkeypatch)
    monkeypatch.setenv("SUPPLIER_MAX_VIDEOS_PER_AUTHOR", "1")

    assert load_supplier_settings().max_videos_per_author == 1


def test_supplier_rejects_more_than_one_video_per_author(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_supplier_env(monkeypatch)
    monkeypatch.setenv("SUPPLIER_MAX_VIDEOS_PER_AUTHOR", "2")

    with pytest.raises(ConfigError, match="MAX_VIDEOS_PER_AUTHOR"):
        load_supplier_settings()


def test_supplier_rejects_proxy_with_whitespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_supplier_env(monkeypatch)
    monkeypatch.setenv("SUPPLIER_PROXY", "http://user:secret@ho st:9")

    with pytest.raises(ConfigError, match="пробелы"):
        load_supplier_settings()


def test_supplier_accepts_proxy_with_surrounding_whitespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_supplier_env(monkeypatch)
    monkeypatch.setenv("SUPPLIER_PROXY", "  http://127.0.0.1:8080  ")

    assert load_supplier_settings().proxy.strip() == "http://127.0.0.1:8080"


def test_supplier_validation_hides_raw_values(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_supplier_env(monkeypatch)
    monkeypatch.setenv("SUPPLIER_MAX_VIEWS", "secret-value")

    with pytest.raises(ConfigError) as error:
        load_supplier_settings()

    message = str(error.value)
    assert "SUPPLIER_MAX_VIEWS" in message
    assert "secret-value" not in message


def test_supplier_rejects_unknown_proxy_scheme(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_supplier_env(monkeypatch)
    monkeypatch.setenv("SUPPLIER_PROXY", "ftp://proxy:21")

    with pytest.raises(ConfigError, match="должен начинаться"):
        load_supplier_settings()


def test_supplier_rejects_proxy_without_host(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_supplier_env(monkeypatch)
    monkeypatch.setenv("SUPPLIER_PROXY", "http:///path")

    with pytest.raises(ConfigError, match="хост"):
        load_supplier_settings()


def test_supplier_rejects_unparsable_proxy_port(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_supplier_env(monkeypatch)
    monkeypatch.setenv("SUPPLIER_PROXY", "http://proxy:not-a-port")

    with pytest.raises(ConfigError, match="порт"):
        load_supplier_settings()


def test_build_supplier_config_merges_env_runtime_and_paths(tmp_path: Path) -> None:
    supplier = SupplierSettings(
        mcp_url=" http://mcp:8765/ ",
        profile_id=" profile-1 ",
        bitbrowser_url=" http://bb:54529/ ",
        max_video_duration=90,
        proxy=" http://proxy:8080 ",
    )
    runtime = RuntimeConfig(
        run=RunConfig(
            batch=20,
            interval=900.0,
            max_duration=600.0,
            pause_between_languages=1.0,
        ),
        session=SessionConfig(queries=7, duration=300.0),
        search=SearchConfig(max_queries=7, pause=2.0, scrolls=8),
        filter=FilterConfig(max=11, pause=0.5),
        download=DownloadConfig(workers=3, max=60, pause=0.25),
        captcha=CaptchaConfig(streak=3, pause=1800.0, long_pause=21600.0),
        languages={"ru": LanguageConfig(enabled=True, stock_target=100)},
        generator=GeneratorConfig(target=20, refill_at=2),
        delivery=DeliveryConfig(max_count=100),
    )

    cfg = build_supplier_config(
        supplier,
        runtime,
        db_path=tmp_path / "db.sqlite3",
        content_dir=tmp_path / "content" / "ru",
        language="ru",
    )

    assert cfg.profile_id == "profile-1"
    assert cfg.bitbrowser_url == "http://bb:54529"
    assert cfg.max_duration == 90
    assert cfg.max_queries == 7
    assert cfg.scrolls == 8
    assert cfg.session_queries == 7
    assert cfg.session_duration == 300.0
    assert cfg.search_pause == 2.0
    assert cfg.filter_pause == 0.5
    assert cfg.download_workers == 3
    assert cfg.download_pause == 0.25
    assert cfg.proxy == "http://proxy:8080"
    assert cfg.db_path == tmp_path / "db.sqlite3"
    assert cfg.content_dir == tmp_path / "content" / "ru"
    assert cfg.language == "ru"


def test_incidents_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)

    settings = Settings()

    assert settings.incidents_data_dir is None
    assert settings.incidents_retention_days == 14


def test_blank_incidents_data_dir_becomes_none(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("CONTENT_FACTORY_INCIDENTS_DATA_DIR", "   ")

    assert Settings().incidents_data_dir is None


def test_incidents_data_dir_is_read_as_a_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("CONTENT_FACTORY_INCIDENTS_DATA_DIR", str(tmp_path / "custom"))

    assert Settings().incidents_data_dir == tmp_path / "custom"


@pytest.mark.parametrize("value", ["0", "3651"])
def test_incidents_retention_days_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
    value: str,
) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("CONTENT_FACTORY_INCIDENTS_RETENTION_DAYS", value)

    with pytest.raises(ValidationError):
        Settings()


def test_prepare_data_dirs_creates_the_incidents_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _clear_env(monkeypatch)
    settings = Settings(data_dir=tmp_path / "data")

    prepare_data_dirs(settings)

    assert (tmp_path / "data" / INCIDENTS_DIR).is_dir()
