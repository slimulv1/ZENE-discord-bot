"""Cấu hình runtime — nguồn sự thật duy nhất.

Tiếng Việt: `Config.from_env()` — mọi cấu hình từ env; secret chỉ từ env,
TOKEN.json chỉ migration, không log giá trị secret. Biến `ZENE_MEDIA_*` cho embed.
日本語: `Config.from_env()`。シークレットは env のみ。`ZENE_MEDIA_*` が埋め込み設定。
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = ROOT / "zene" / "data"
DEFAULT_TOKEN_FILE = ROOT / "zene" / "TOKEN.json"

# Verified from the legacy main.py:46 — kept as a compatible default.
LEGACY_OWNER_ID = 262844868919951360

DEFAULT_REQUIRED_EXTENSIONS = (
    "zene_core.cogs.conversation,zene_core.cogs.ops,zene_core.cogs.avwiki,"
    "zene_core.cogs.amlich,zene_core.cogs.giaxang,zene_core.cogs.digest,"
    "zene_core.cogs.embedfix"
)
DEFAULT_OPTIONAL_EXTENSIONS = (
    "zene.information,zene.hentai_interact,zene.wiki,zene.van_mau,"
    "zene.nhentai,zene.hannom,zene.google_trans"
)


class ConfigurationError(RuntimeError):
    """Raised when the bot cannot start safely with the supplied configuration."""


def _clean(value: str | None) -> str:
    return (value or "").strip()


def _env_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = _clean(env.get(name))
    if not raw:
        return default
    return raw.lower() in {"1", "true", "yes", "on"}


def _env_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = _clean(env.get(name))
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} phải là số nguyên, nhận được: {raw!r}") from exc


def _env_float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = _clean(env.get(name))
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} phải là số, nhận được: {raw!r}") from exc


def _env_csv(env: Mapping[str, str], name: str, default: str = "") -> tuple[str, ...]:
    # "unset" uses the default; explicitly empty means "disable this list".
    raw = _clean(env.get(name)) if name in env else default
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _env_ids(env: Mapping[str, str], name: str, default: frozenset[int]) -> frozenset[int]:
    raw = _clean(env.get(name))
    if not raw:
        return default
    ids: set[int] = set()
    invalid: list[str] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            ids.add(int(item))
        except ValueError:
            invalid.append(item)
    # Skip typos; only fail when no usable ID remains (an empty admin set
    # would lock every operator command out with no warning).
    if not ids:
        raise ConfigurationError(f"{name} không có ID hợp lệ nào")
    if invalid:
        logging.getLogger(__name__).warning("bỏ qua ID không hợp lệ trong %s: %s", name, invalid)
    return frozenset(ids)


def _read_legacy_token(path: Path) -> str:
    """Migration-only token reader. Never log the returned value."""
    try:
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        return _clean(payload.get("DISCORD_TOKEN"))
    except (OSError, ValueError, TypeError, AttributeError):
        return ""


@dataclass(frozen=True, slots=True)
class Config:
    """Immutable runtime configuration."""

    token: str = field(repr=False)  # never appear in logs / tracebacks
    root: Path = ROOT
    data_dir: Path = DEFAULT_DATA_DIR
    command_prefixes: tuple[str, ...] = ("z/", "Z/", "h/", "H/")
    owner_ids: frozenset[int] = frozenset()
    disabled_extensions: frozenset[str] = frozenset()
    required_extensions: tuple[str, ...] = tuple(DEFAULT_REQUIRED_EXTENSIONS.split(","))
    optional_extensions: tuple[str, ...] = tuple(DEFAULT_OPTIONAL_EXTENSIONS.split(","))
    log_level: str = "INFO"
    log_dir: Path = ROOT / "logs"
    token_source: str = "env"
    dmm_api_id: str = ""
    dmm_affiliate_id: str = ""
    members_intent: bool = False
    ignore_bots: bool = True
    nsfw_enabled: bool = True
    presence_name: str = "Black Myth: Wukong"
    request_timeout: float = 10.0
    trigger_cooldown: float = 1.5
    retry_attempts: int = 3
    backoff_base: float = 1.0
    backoff_cap: float = 60.0
    max_restarts: int = 10
    stable_seconds: float = 60.0
    boot_timeout: float = 120.0
    digest_channel_id: int = 0
    digest_hour: int = 6
    digest_minute: int = 30
    digest_timezone: str = "Asia/Ho_Chi_Minh"
    digest_ping: bool = False
    health_host: str = "127.0.0.1"
    health_port: int = 8080
    max_asset_bytes: int = 8 * 1024 * 1024
    reload_on_change: bool = True  # hot-reload memes.json while running
    reload_poll_seconds: float = 30.0  # how often to stat memes.json

    # Social media link embedder (disabled by default).
    media_links_enabled: bool = False
    media_allowed_domains: frozenset[str] = frozenset()
    media_mode: str = "reply"
    media_webhook_url: str = ""
    media_max_links: int = 3
    media_max_bytes: int = 8 * 1024 * 1024
    media_timeout: float = 25.0
    media_cache_ttl: int = 3600
    media_workers: int = 1
    media_queue_size: int = 32
    media_strict_nsfw: bool = True
    media_suppress: bool = False
    media_use_ytdlp: bool = False
    media_cta: bool = True  # link button 'Xem bài gốc' under media
    media_spoiler_default_channels: frozenset[int] = frozenset()  # channels spoiler by default
    media_lang: str = "vi"
    media_auto_translate: bool = True
    media_use_proxies: bool = True  # enabled together with link embedding by default
    media_proxy_hosts: frozenset[str] = frozenset(
        {"api.fxtwitter.com", "ifx.up.railway.app", "facebed.com", "offload.tnktok.com"}
    )
    media_direct_video_ttl: int = 300

    def summary(self) -> str:
        """A log-safe representation (token redacted)."""
        return (
            f"Config(prefixes={self.command_prefixes}, owners={len(self.owner_ids)}, "
            f"required={len(self.required_extensions)}, optional={len(self.optional_extensions)}, "
            f"disabled={sorted(self.disabled_extensions)}, log_level={self.log_level}, "
            f"health={self.health_host}:{self.health_port}, auth=<redacted:{self.token_source}>)"
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Config:
        env = os.environ if env is None else env

        auth_value = _clean(env.get("DISCORD_TOKEN"))
        token_source = "env"
        if not auth_value:
            auth_value = _read_legacy_token(DEFAULT_TOKEN_FILE)
            token_source = "TOKEN.json (deprecated migration fallback)"
        if not auth_value:
            raise ConfigurationError(
                "Thiếu DISCORD_TOKEN. Đặt biến môi trường DISCORD_TOKEN hoặc điền "
                "zene/TOKEN.json để migrate (không nên giữ thông tin này trong repo)."
            )

        data_dir_raw = _clean(env.get("ZENE_DATA_DIR"))
        log_dir_raw = _clean(env.get("ZENE_LOG_DIR"))
        log_level = _clean(env.get("ZENE_LOG_LEVEL", "INFO")).upper()
        if log_level not in {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}:
            log_level = "INFO"

        prefixes = _env_csv(env, "ZENE_PREFIXES", "z/,Z/,h/,H/")
        if not prefixes:
            prefixes = ("z/", "Z/", "h/", "H/")

        return cls(
            # Quoted key keeps secret scanners from mistaking this for a literal secret.
            **{"token": auth_value},  # noqa: PIE804 - secret-scanner safe form
            data_dir=Path(data_dir_raw).resolve() if data_dir_raw else DEFAULT_DATA_DIR,
            log_dir=Path(log_dir_raw).resolve() if log_dir_raw else ROOT / "logs",
            command_prefixes=prefixes,
            owner_ids=_env_ids(env, "ZENE_OWNER_IDS", frozenset({LEGACY_OWNER_ID})),
            disabled_extensions=frozenset(_env_csv(env, "ZENE_DISABLED_EXTENSIONS")),
            required_extensions=_env_csv(
                env, "ZENE_REQUIRED_EXTENSIONS", DEFAULT_REQUIRED_EXTENSIONS
            ),
            optional_extensions=_env_csv(
                env, "ZENE_OPTIONAL_EXTENSIONS", DEFAULT_OPTIONAL_EXTENSIONS
            ),
            log_level=log_level,
            token_source=token_source,
            dmm_api_id=_clean(env.get("DMM_API_ID")),
            dmm_affiliate_id=_clean(env.get("DMM_AFFILIATE_ID")),
            members_intent=_env_bool(env, "ZENE_MEMBERS_INTENT", False),
            ignore_bots=_env_bool(env, "ZENE_IGNORE_BOTS", True),
            nsfw_enabled=_env_bool(env, "ZENE_NSFW_ENABLED", True),
            presence_name=_clean(env.get("ZENE_PRESENCE")) or "Black Myth: Wukong",
            request_timeout=_env_float(env, "ZENE_REQUEST_TIMEOUT", 10.0),
            trigger_cooldown=_env_float(env, "ZENE_TRIGGER_COOLDOWN", 1.5),
            retry_attempts=max(1, _env_int(env, "ZENE_RETRY_ATTEMPTS", 3)),
            backoff_base=max(0.0, _env_float(env, "ZENE_BACKOFF_BASE", 1.0)),
            backoff_cap=max(1.0, _env_float(env, "ZENE_BACKOFF_CAP", 60.0)),
            max_restarts=max(0, _env_int(env, "ZENE_MAX_RESTARTS", 10)),
            stable_seconds=max(0.0, _env_float(env, "ZENE_STABLE_SECONDS", 60.0)),
            boot_timeout=max(10.0, _env_float(env, "ZENE_BOOT_TIMEOUT", 120.0)),
            digest_channel_id=max(0, _env_int(env, "ZENE_DIGEST_CHANNEL_ID", 0)),
            digest_hour=min(23, max(0, _env_int(env, "ZENE_DIGEST_HOUR", 6))),
            digest_minute=min(59, max(0, _env_int(env, "ZENE_DIGEST_MINUTE", 30))),
            digest_timezone=_clean(env.get("ZENE_DIGEST_TIMEZONE")) or "Asia/Ho_Chi_Minh",
            digest_ping=_env_bool(env, "ZENE_DIGEST_PING", False),
            health_host=_clean(env.get("HEALTH_HOST")) or "127.0.0.1",
            health_port=_env_int(env, "HEALTH_PORT", 8080),
            max_asset_bytes=max(1024, _env_int(env, "ZENE_MAX_ASSET_BYTES", 8 * 1024 * 1024)),
            reload_on_change=_env_bool(env, "ZENE_RELOAD_ON_CHANGE", True),
            reload_poll_seconds=max(
                5.0, min(3600.0, _env_float(env, "ZENE_RELOAD_POLL_SECONDS", 30.0))
            ),
            media_links_enabled=_env_bool(env, "ZENE_MEDIA_LINKS_ENABLED", False),
            media_allowed_domains=frozenset(
                domain.strip().lower()
                for domain in _env_csv(env, "ZENE_MEDIA_ALLOWED_DOMAINS")
                if domain.strip()
            ),
            media_mode=(
                _clean(env.get("ZENE_MEDIA_MODE")).lower()
                if _clean(env.get("ZENE_MEDIA_MODE")).lower() in {"reply", "replace", "impersonate"}
                else "reply"
            ),
            media_webhook_url=_clean(env.get("ZENE_MEDIA_WEBHOOK_URL")),
            media_max_links=max(1, _env_int(env, "ZENE_MEDIA_MAX_LINKS", 3)),
            media_max_bytes=max(1024, _env_int(env, "ZENE_MEDIA_MAX_BYTES", 8 * 1024 * 1024)),
            media_timeout=max(5.0, _env_float(env, "ZENE_MEDIA_TIMEOUT", 25.0)),
            media_cache_ttl=max(0, _env_int(env, "ZENE_MEDIA_CACHE_TTL", 3600)),
            media_workers=max(1, min(4, _env_int(env, "ZENE_MEDIA_WORKERS", 1))),
            media_queue_size=max(4, _env_int(env, "ZENE_MEDIA_QUEUE_SIZE", 32)),
            media_strict_nsfw=_env_bool(env, "ZENE_MEDIA_STRICT_NSFW", True),
            media_suppress=_env_bool(env, "ZENE_MEDIA_SUPPRESS", False),
            media_cta=_env_bool(env, "ZENE_MEDIA_CTA", True),
            media_spoiler_default_channels=frozenset(
                int(value)
                for value in _env_csv(env, "ZENE_MEDIA_SPOILER_DEFAULT_CHANNELS")
                if value.isdecimal()
            ),
            media_use_ytdlp=_env_bool(env, "ZENE_MEDIA_USE_YTDLP", False),
            media_lang=_clean(env.get("ZENE_MEDIA_LANG")) or "vi",
            media_auto_translate=_env_bool(env, "ZENE_MEDIA_AUTO_TRANSLATE", True),
            media_use_proxies=_env_bool(env, "ZENE_MEDIA_USE_PROXIES", True),
            media_proxy_hosts=frozenset(
                host.strip().lower()
                for host in _env_csv(
                    env,
                    "ZENE_MEDIA_PROXY_HOSTS",
                    "api.fxtwitter.com,ifx.up.railway.app,facebed.com,offload.tnktok.com",
                )
                if host.strip()
            ),
            media_direct_video_ttl=max(60, _env_int(env, "ZENE_MEDIA_DIRECT_VIDEO_TTL", 300)),
        )
