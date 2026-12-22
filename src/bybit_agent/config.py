"""Validated configuration; CLI > environment > dotenv > TOML > defaults."""

from decimal import Decimal
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict, TomlConfigSettingsSource


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class ExchangeSettings(Model):
    name: Literal["bybit"] = "bybit"
    environment: Literal["demo"] = "demo"
    market_type: Literal["linear_perpetual"] = "linear_perpetual"
    symbol: str = "BTC/USDT:USDT"
    position_mode: Literal["one_way"] = "one_way"
    margin_mode: Literal["cross"] = "cross"


class AnalysisSettings(Model):
    trigger_timeframe: Literal["15m"] = "15m"
    context_timeframes: list[Literal["1h", "4h"]] = ["1h", "4h"]
    timeout_seconds: int = Field(default=60, gt=0)
    max_tool_calls: int = Field(default=8, gt=0)
    plan_ttl_seconds: int = Field(default=90, gt=0)
    max_quote_age_seconds: int = Field(default=5, gt=0)
    max_entry_deviation_fraction: float = Field(default=0.0015, gt=0, lt=1)
    max_output_tokens: int = Field(default=5000, ge=256, le=16000)
    max_review_output_tokens: int = Field(default=4096, ge=256, le=16000)
    max_provider_retries: int = Field(default=1, ge=0, le=3)
    provider_retry_delay_seconds: float = Field(default=1.0, ge=0, le=5)
    daily_token_budget: int | None = Field(default=None, ge=0)


class RiskSettings(Model):
    per_trade_equity_fraction: float = Field(default=0.0025, gt=0, le=0.01)
    max_notional_equity_fraction: float = Field(default=0.5, gt=0, le=1)
    daily_loss_equity_fraction: float = Field(default=0.01, gt=0, le=0.05)
    max_positions: Literal[1] = 1
    max_im_rate: Decimal = Field(default=Decimal("0.5"), gt=0, lt=1)
    max_mm_rate: Decimal = Field(default=Decimal("0.3"), gt=0, lt=1)
    max_mark_deviation_bps: Decimal = Field(default=Decimal(50), gt=0, le=500)
    min_stop_bps: Decimal = Field(default=Decimal(10), gt=0, le=1000)
    gap_stress_bps: Decimal = Field(default=Decimal(50), ge=0, le=1000)
    stress_equity_fraction: Decimal = Field(default=Decimal("0.005"), gt=0, le=0.05)
    min_reward_risk: Decimal = Field(default=Decimal("1.2"), gt=0)
    max_spread_bps: Decimal = Field(default=Decimal(10), gt=0)
    fee_bps: Decimal = Field(default=Decimal(6), ge=0, lt=1000)
    slippage_bps: Decimal = Field(default=Decimal(3), ge=0, lt=1000)


class PaperSettings(Model):
    initial_equity: Decimal = Field(default=Decimal(1000), gt=0)
    wait_minutes: int = Field(default=60, ge=1, le=10080)
    funding_bps_per_8h: Decimal = Field(default=Decimal(0), ge=-100, le=100)


class PricingSettings(Model):
    input_usd_per_million: Decimal | None = Field(default=None, ge=0)
    output_usd_per_million: Decimal | None = Field(default=None, ge=0)


class ScheduleSettings(Model):
    close_buffer_seconds: int = Field(default=5, ge=1, le=60)
    candidates: int = Field(default=3, ge=1, le=10)
    exclude_bases: list[str] = ["BTC", "ETH", "SOL"]
    analysis_concurrency: int = Field(default=3, ge=1, le=5)
    prefetch_evidence: bool = True
    ranking_timeout_seconds: int = Field(default=20, ge=1, le=60)
    rescan_seconds: int = Field(default=300, ge=60, le=3600)
    display_seconds: int = Field(default=5, ge=1, le=60)
    min_turnover_usdt: Decimal = Field(default=Decimal(10000000), ge=0)
    min_range_pct: Decimal = Field(default=Decimal(1), ge=0)

    @field_validator("exclude_bases")
    @classmethod
    def normalized_bases(cls, values):
        bases = [v.strip().upper() for v in values]
        if any(not base or "/" in base or ":" in base for base in bases):
            raise ValueError(
                "Use base asset names without a quote or settlement currency"
            )
        return list(dict.fromkeys(bases))


class ExecutionSettings(Model):
    demo_enabled: bool = False
    private_stream: bool = True
    max_close_attempts: int = Field(default=3, ge=1, le=5)
    max_signal_age_seconds: int = Field(default=180, ge=10, le=899)
    max_heartbeat_age_seconds: int = Field(default=45, ge=10, le=300)
    entry_order_type: Literal["market"] = "market"
    pending_poll_seconds: int = Field(default=2, gt=0)
    position_poll_seconds: int = Field(default=5, gt=0)
    protection_deadline_seconds: int = Field(default=10, ge=3, le=60)


def default_database():
    # Existing workspaces retain their journal. New installs default outside the repository.
    legacy = Path("data/demo.sqlite3")
    return (
        legacy
        if legacy.is_file()
        else Path.home() / ".bybit-demo-agent" / "demo.sqlite3"
    )


class StorageSettings(Model):
    database_path: Path = Field(default_factory=default_database)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TRADING_",
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="forbid",
        populate_by_name=True,
    )
    exchange: ExchangeSettings = Field(default_factory=ExchangeSettings)
    analysis: AnalysisSettings = Field(default_factory=AnalysisSettings)
    risk: RiskSettings = Field(default_factory=RiskSettings)
    paper: PaperSettings = Field(default_factory=PaperSettings)
    pricing: PricingSettings = Field(default_factory=PricingSettings)
    schedule: ScheduleSettings = Field(default_factory=ScheduleSettings)
    execution: ExecutionSettings = Field(default_factory=ExecutionSettings)
    storage: StorageSettings = Field(default_factory=StorageSettings)
    api_key: SecretStr | None = Field(
        default=None, validation_alias="BYBIT_DEMO_API_KEY", exclude=True
    )
    api_secret: SecretStr | None = Field(
        default=None, validation_alias="BYBIT_DEMO_API_SECRET", exclude=True
    )
    llm_provider: str | None = Field(default=None, validation_alias="LLM_PROVIDER")
    llm_model_id: str | None = Field(default=None, validation_alias="LLM_MODEL_ID")
    llm_base_url: str | None = Field(default=None, validation_alias="LLM_BASE_URL")
    llm_structured_outputs: bool = Field(
        default=False, validation_alias="LLM_STRUCTURED_OUTPUTS"
    )
    llm_temperature: float | None = Field(
        default=None, validation_alias="LLM_TEMPERATURE", ge=0, le=2
    )
    llm_top_p: float | None = Field(
        default=None, validation_alias="LLM_TOP_P", gt=0, le=1
    )
    llm_frequency_penalty: float | None = Field(
        default=None, validation_alias="LLM_FREQUENCY_PENALTY", ge=-2, le=2
    )
    llm_presence_penalty: float | None = Field(
        default=None, validation_alias="LLM_PRESENCE_PENALTY", ge=-2, le=2
    )
    llm_seed: int | None = Field(default=None, validation_alias="LLM_SEED")
    llm_reasoning_effort: (
        Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"] | None
    ) = Field(default=None, validation_alias="LLM_REASONING_EFFORT")
    llm_api_key: SecretStr | None = Field(
        default=None, validation_alias="LLM_API_KEY", exclude=True
    )

    @field_validator(
        "llm_temperature",
        "llm_top_p",
        "llm_frequency_penalty",
        "llm_presence_penalty",
        "llm_seed",
        "llm_reasoning_effort",
        mode="before",
    )
    @classmethod
    def optional_generation_value(cls, value):
        if isinstance(value, str):
            return value.strip() or None
        if isinstance(value, bool):
            # Pydantic converts ValueError into a field error. TypeError escapes validation.
            raise ValueError("Expected a numeric or text model parameter")  # noqa: TRY004
        return value

    def generation_options(self) -> dict:
        """Only forward explicitly configured, non-secret generation parameters."""
        return {
            key: value
            for key, value in {
                "temperature": self.llm_temperature,
                "top_p": self.llm_top_p,
                "frequency_penalty": self.llm_frequency_penalty,
                "presence_penalty": self.llm_presence_penalty,
                "seed": self.llm_seed,
                "reasoning_effort": self.llm_reasoning_effort,
            }.items()
            if value is not None
        }

    @field_validator("api_key", "api_secret", "llm_api_key", mode="before")
    @classmethod
    def empty_secret(cls, value):
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("llm_base_url")
    @classmethod
    def endpoint(cls, value):
        if not value or not value.strip():
            return None
        value = value.strip()
        parsed = urlsplit(value)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "LLM_BASE_URL must be an API root without credentials or query"
            )
        if parsed.scheme == "http" and parsed.hostname not in (
            "localhost",
            "127.0.0.1",
            "::1",
        ):
            raise ValueError("Remote LLM endpoints require HTTPS")
        if parsed.path.rstrip("/").endswith(("/chat/completions", "/responses")):
            raise ValueError("Use the API root, not the completion endpoint")
        return value.rstrip("/")

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings,
        env_settings,
        dotenv_settings,
        file_secret_settings,
    ):
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            TomlConfigSettingsSource(settings_cls),
        )


def load_settings(config: Path | None = None, **overrides) -> Settings:
    if config is None:
        return Settings(**overrides)
    if not config.is_file():
        raise ValueError("Selected configuration file does not exist")

    class FileSettings(Settings):
        model_config = SettingsConfigDict(
            **{**Settings.model_config, "toml_file": config}
        )

    return FileSettings(**overrides)
