"""Cog tạo embed cho link social (tắt mặc định).

Tiếng Việt: Bật `ZENE_MEDIA_LINKS_ENABLED=true`, bắt link X/IG/FB/TikTok → dò
nguồn trực tiếp/mirror → dựng Components V2 `MediaGallery`/`CarouselView` +
nút CTA "Xem bài gốc"; spoiler theo kênh; `||`,`~`,`文`,`^`,`lang:`; NSFW; cache.
日本語: `ZENE_MEDIA_LINKS_ENABLED=true`。X/IG/FB/TikTokリンクを探索し
Components V2 `MediaGallery`/`CarouselView` + CTAボタンで表示。ネタバレ・NSFW・キャッシュ対応。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Iterable
from io import BytesIO

import discord
from cachetools import TTLCache
from discord import app_commands
from discord.ext import commands

from ..avwiki import looks_vietnamese, to_vietnamese
from ..embedfix.adapters import MetaAdapter, YtDlpAdapter
from ..embedfix.guards import canonicalize, is_asset_url, rewrite_social_link, url_hash
from ..embedfix.models import LinkContext, ProbeResult
from ..embedfix.modifiers import LINK_RE, parse_modifiers
from ..embedfix.proxy_adapters import (
    FacebedAdapter,
    FxEmbedAdapter,
    IfxAdapter,
    OgInstagramAdapter,
    TiktokProxyAdapter,
    TikwmAdapter,
    XDirectAdapter,
)
from ..embedfix.router import route_for
from ..embedfix.views import build_view
from ..net import get_session

log = logging.getLogger(__name__)


def _bot_badge_url(bot) -> str:
    """Prefer the application icon — it stays recognisable at badge size."""
    app = getattr(bot, "application", None)
    icon = getattr(app, "icon", None)
    if icon is not None:
        return str(icon.url)
    user = getattr(bot, "user", None)
    return str(user.display_avatar.url) if user is not None else ""


def _compose_avatar_bytes(user_bytes: bytes, bot_bytes: bytes) -> bytes:
    """Composite the bot avatar over the user avatar at the status-dot corner.

    Discord's status dot is ~30% of the chat avatar diameter; the requested
    badge is 125% of that, i.e. 37.5% of the base. Everything runs in-memory.
    """
    from PIL import Image, ImageDraw

    size = 256
    badge_size = 96  # 37.5% of 256

    def circular(image: Image.Image, target: int) -> Image.Image:
        image = image.convert("RGBA").resize((target, target), Image.Resampling.LANCZOS)
        mask = Image.new("L", (target, target), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, target - 1, target - 1), fill=255)
        image.putalpha(mask)
        return image

    with Image.open(BytesIO(user_bytes)) as image:
        base = circular(image, size)
    with Image.open(BytesIO(bot_bytes)) as image:
        badge = circular(image, badge_size)

    border = 4
    ring = Image.new("RGBA", (badge_size + border * 2, badge_size + border * 2), (0, 0, 0, 0))
    ImageDraw.Draw(ring).ellipse((0, 0, ring.width - 1, ring.height - 1), fill=(43, 45, 49, 255))
    ring.alpha_composite(badge, (border, border))

    # Keep the badge fully inside the circular base. At 45°, the farthest
    # point is centre_distance + ring_radius; solve for a small edge gap.
    edge_gap = 6
    distance = size / 2 - ring.width / 2 - edge_gap  # 70 on a 256px base
    offset = distance / (2**0.5)
    centre = size / 2 + offset
    base.alpha_composite(
        ring,
        (round(centre - ring.width / 2), round(centre - ring.height / 2)),
    )
    out = BytesIO()
    base.save(out, format="PNG")
    return out.getvalue()


class EmbedFixCog(commands.Cog):
    def __init__(self, bot) -> None:
        self.bot = bot
        cfg = bot.config
        self.queue: asyncio.Queue[LinkContext] = asyncio.Queue(maxsize=cfg.media_queue_size)
        self.semaphore = asyncio.Semaphore(cfg.media_workers)
        self.cache: TTLCache = TTLCache(maxsize=512, ttl=max(1, cfg.media_cache_ttl))
        self.video_cache: TTLCache = TTLCache(maxsize=512, ttl=max(60, cfg.media_direct_video_ttl))
        self.cooldown = commands.CooldownMapping.from_cooldown(1, 3.0, commands.BucketType.user)
        self._webhooks: dict[int, discord.Webhook] = {}
        self.adapter_pool: dict[str, object] = {"meta": MetaAdapter()}
        if cfg.media_use_proxies:
            self.adapter_pool.update(
                {
                    "fxtwitter": FxEmbedAdapter(),
                    "x-direct": XDirectAdapter(),
                    "ifx": IfxAdapter(),
                    "oginstagram": OgInstagramAdapter(),
                    "tnktok": TiktokProxyAdapter(),
                    "tikwm": TikwmAdapter(),
                    "facebed": FacebedAdapter(),
                }
            )
        if cfg.media_use_ytdlp:
            self.adapter_pool["ytdlp"] = YtDlpAdapter()
        self._task: asyncio.Task | None = None

    @property
    def cfg(self):
        return self.bot.config

    async def cog_load(self) -> None:
        if not self.cfg.media_links_enabled:
            log.info("embedfix tắt (ZENE_MEDIA_LINKS_ENABLED=false)")
            return
        if not self.cfg.media_allowed_domains:
            log.warning(
                "embedfix bật nhưng ZENE_MEDIA_ALLOWED_DOMAINS trống — không xử lý link nào"
            )
            return
        self._task = asyncio.create_task(self._worker())
        log.info(
            "embedfix ready: %d adapter, %d worker", len(self.adapter_pool), self.cfg.media_workers
        )

    async def cog_unload(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()

    def _embed_hints(self, message: discord.Message, raw: str) -> tuple[tuple[str, ...], str, str]:
        """Reuse media Discord already resolved in its native link embed."""
        urls: list[str] = []
        title = ""
        context = ""
        for embed in message.embeds:
            embed_url = str(getattr(embed, "url", "") or "")
            if embed_url and raw not in embed_url and embed_url not in raw:
                continue
            image = getattr(embed, "image", None)
            media_url = str(getattr(image, "url", "") or "") if image is not None else ""
            if media_url and is_asset_url(
                media_url, self.cfg.media_allowed_domains, self.cfg.media_proxy_hosts
            ):
                urls.append(media_url)
            if not title:
                title = str(getattr(embed, "title", "") or "")
            if not context:
                context = str(getattr(embed, "description", "") or "")
        return tuple(dict.fromkeys(urls)), title, context

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if not self.cfg.media_links_enabled or not self.cfg.media_allowed_domains:
            return
        if message.author.bot or message.guild is None:
            return
        if self.cooldown.update_rate_limit(message) is not None:
            return

        raw_links = [match.group(0) for match in LINK_RE.finditer(message.content or "")]
        if not raw_links:
            # Links that arrive only as an auto-embed (no visible content).
            raw_links = [str(embed.url) for embed in message.embeds if getattr(embed, "url", None)]
        if not raw_links or len(raw_links) > self.cfg.media_max_links:
            return

        content = message.content or ""
        for raw in raw_links:
            position = content.find(raw)
            _, mods, lang = parse_modifiers(content[:position] if position >= 0 else "")
            try:
                canonical = await canonicalize(
                    raw,
                    self.cfg.media_allowed_domains,
                    timeout=self.cfg.media_timeout,
                )
            except ValueError:
                continue
            hints, hint_title, hint_context = self._embed_hints(message, raw)
            try:
                self.queue.put_nowait(
                    LinkContext(
                        message,
                        raw,
                        canonical,
                        mods,
                        lang,
                        media_hints=hints,
                        hint_title=hint_title,
                        hint_context=hint_context,
                    )
                )
            except asyncio.QueueFull:
                self.bot.stats["embedfix_dropped"] += 1
                return
            self.bot.stats["embedfix_seen"] += 1

    async def _worker(self) -> None:
        while True:
            ctx = await self.queue.get()
            try:
                async with self.semaphore:
                    await self._process(ctx)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - worker boundary
                log.warning("embedfix failed: %s", exc)
                self.bot.stats["embedfix_error"] += 1
            finally:
                self.queue.task_done()

    async def _probe(self, ctx: LinkContext) -> ProbeResult | None:
        allowed: Iterable[str] = self.cfg.media_allowed_domains
        proxies: Iterable[str] = self.cfg.media_proxy_hosts
        names = route_for(ctx.canonical, self.cfg.media_use_proxies)
        if "ytdlp" in self.adapter_pool:
            names = (*names, "ytdlp")
        best: ProbeResult | None = None
        started = time.monotonic()
        ran = 0

        # Instagram: ifx sometimes 500s on reels while oginstagram exposes a
        # direct og:image. Run both at once; fall through to meta if both fail.
        if (
            names[:2] == ("ifx", "oginstagram")
            and {"ifx", "oginstagram"} <= self.adapter_pool.keys()
        ):
            ifx, og = await asyncio.gather(
                self.adapter_pool["ifx"].probe(
                    ctx.canonical,
                    allowed,
                    self.cfg.media_timeout,
                    proxy_hosts=proxies,
                    max_bytes=self.cfg.media_max_bytes,
                ),
                self.adapter_pool["oginstagram"].probe(
                    ctx.canonical,
                    allowed,
                    self.cfg.media_timeout,
                    proxy_hosts=proxies,
                    max_bytes=self.cfg.media_max_bytes,
                ),
                return_exceptions=True,
            )
            ran = 2
            results = [item for item in (ifx, og) if isinstance(item, ProbeResult)]
            best = (
                next((item for item in results if item.kind in {"video", "gallery"}), None)
                or next((item for item in results if item.kind == "image"), None)
                or next((item for item in results if item.kind == "link"), None)
            )
            if best is not None:
                self._record_probe(started, ran)
                return best
            names = ("meta",)

        # TikTok: tnktok is fast when alive, tikwm is a backup. Run together so
        # a dead proxy cannot add its full timeout to every TikTok link.
        if names[:2] == ("tnktok", "tikwm") and {"tnktok", "tikwm"} <= self.adapter_pool.keys():
            tnktok, tikwm = await asyncio.gather(
                self.adapter_pool["tnktok"].probe(
                    ctx.canonical,
                    allowed,
                    self.cfg.media_timeout,
                    proxy_hosts=proxies,
                    max_bytes=self.cfg.media_max_bytes,
                ),
                self.adapter_pool["tikwm"].probe(
                    ctx.canonical,
                    allowed,
                    self.cfg.media_timeout,
                    proxy_hosts=proxies,
                    max_bytes=self.cfg.media_max_bytes,
                ),
                return_exceptions=True,
            )
            ran = 2
            results = [item for item in (tnktok, tikwm) if isinstance(item, ProbeResult)]
            best = next((item for item in results if item.kind == "video"), None) or next(
                (item for item in results if item.kind in {"gallery", "image"}), None
            )
            if best is not None:
                self._record_probe(started, ran)
                return best
            names = ("meta",)

        for name in names:
            adapter = self.adapter_pool.get(name)
            if adapter is None:
                continue
            ran += 1
            result = await adapter.probe(
                ctx.canonical,
                allowed,
                self.cfg.media_timeout,
                proxy_hosts=proxies,
                max_bytes=self.cfg.media_max_bytes,
            )
            if result.kind in {"video", "gallery"}:
                self._record_probe(started, ran)
                return result
            if (result.kind == "image" and (best is None or best.kind in {"none", "link"})) or (
                result.kind == "link" and best is None
            ):
                best = result
        self._record_probe(started, ran)
        return best

    def _record_probe(self, started: float, adapters: int) -> None:
        elapsed = max(0.0, time.monotonic() - started)
        self.bot.stats["embedfix_probe_ms"] += int(elapsed * 1000)
        self.bot.stats["embedfix_probe_count"] += 1
        self.bot.stats["embedfix_adapters_run"] += adapters

    async def _process(self, ctx: LinkContext) -> None:
        key = url_hash(ctx.canonical)
        # Native Discord embeds already contain the full carousel. Prefer them
        # over re-probing (ifx is often down) and never reuse a stale single
        # image from cache when fresh hints are available.
        result = None if ctx.media_hints else (self.video_cache.get(key) or self.cache.get(key))
        if result is None:
            if ctx.media_hints:
                kind = "gallery" if len(ctx.media_hints) > 1 else "image"
                result = ProbeResult(
                    kind,
                    ctx.hint_title,
                    "",
                    ctx.media_hints,
                    ctx.hint_context,
                    False,
                    ctx.canonical,
                )
                self.bot.stats["embedfix_native_hints"] += 1
            else:
                result = await self._probe(ctx)
            if result is None:
                # Last resort for TikTok: let Discord unfurl the fxTikTok
                # mirror itself instead of telling the user we failed.
                rewritten = rewrite_social_link(ctx.canonical)
                if rewritten:
                    await ctx.message.channel.send(content=rewritten)
                    await self._replace(ctx.message)
                    self.bot.stats["embedfix_link_rewrite"] += 1
                    return
                await ctx.message.channel.send(content="Không lấy được media từ link này.")
                self.bot.stats["embedfix_no_media"] += 1
                return
            if result.kind in {"video", "gallery"}:
                self.video_cache[key] = result
            else:
                self.cache[key] = result

        if result.kind == "link":
            await ctx.message.channel.send(content=result.page_url)
            self.bot.stats["embedfix_link_embed"] += 1
            return

        if not self._nsfw_allowed(ctx, result):
            return

        spoiler = "spoiler" in ctx.modifiers or (
            ctx.message.channel.id in self.cfg.media_spoiler_default_channels
        )
        hide_quote = "hide_quote" in ctx.modifiers
        title = result.title
        body = result.context
        if self.cfg.media_auto_translate or "translate" in ctx.modifiers or ctx.lang:
            target = ctx.lang or self.cfg.media_lang
            combined = "\n".join(part for part in (title, body) if part)
            if combined and not (target == "vi" and looks_vietnamese(combined)):
                # One API call for both fields instead of two.
                translated = await to_vietnamese(combined)
                if translated != combined:
                    parts = translated.split("\n", 1)
                    if title:
                        title = parts[0]
                    if body:
                        body = parts[1] if len(parts) > 1 else ""
            log.debug("embedfix translate target=%s", target)

        view = build_view(
            result,
            spoiler=spoiler,
            hide_quote=hide_quote,
            title=title,
            context=body,
            send_cta=self.cfg.media_cta,
        )
        if self.cfg.media_suppress:
            await self._suppress(ctx.message)

        impersonated = False
        if self.cfg.media_mode == "impersonate":
            impersonated = await self._send_impersonated(ctx, view)
        if not impersonated:
            await ctx.message.channel.send(view=view)
        self.bot.stats["embedfix_ok"] += 1
        if result.kind in {"video", "gallery"}:
            self.bot.stats["embedfix_video_ok"] += 1

        if self.cfg.media_mode == "replace" or impersonated:
            await self._replace(ctx.message)

    def _nsfw_allowed(self, ctx: LinkContext, result: ProbeResult) -> bool:
        # Tiếng Việt: NSFW đã tắt cho Instagram; Discord vẫn có thể đòi kênh age-restricted.
        # 日本語: InstagramはNSFW判定を無効化（Discordのチャンネル規制は別）。
        if not self.cfg.nsfw_enabled or "instagram.com" in (getattr(ctx, "canonical", "") or ""):
            return True
        sensitive = result.nsfw is True or (result.nsfw is None and self.cfg.media_strict_nsfw)
        message = getattr(ctx, "message", None)
        return not sensitive or bool(message is not None and message.channel.is_nsfw())

    async def _get_webhook(self, channel) -> discord.Webhook:
        cached = self._webhooks.get(channel.id)
        if cached is not None:
            return cached
        if self.cfg.media_webhook_url:
            webhook = discord.Webhook.from_url(self.cfg.media_webhook_url, client=self.bot)
        else:
            webhook = await channel.create_webhook(name="zene-embed")
        self._webhooks[channel.id] = webhook
        return webhook

    async def _avatar_bytes(self, url: str) -> bytes:
        session = await get_session()
        async with session.get(url, timeout=10) as response:
            response.raise_for_status()
            return await response.read()

    async def _send_impersonated(self, ctx: LinkContext, view) -> bool:
        """Send as the author with the bot badge on their avatar, then remove theirs."""
        message = ctx.message
        author = message.author
        guild = message.guild
        can_create_webhook = (
            guild is None or message.channel.permissions_for(guild.me).manage_webhooks
        )
        temp_webhook: discord.Webhook | None = None

        try:
            composed: bytes | None = None
            badge_url = _bot_badge_url(self.bot)
            if can_create_webhook and badge_url:
                try:
                    user_bytes = await self._avatar_bytes(author.display_avatar.url)
                    bot_bytes = await self._avatar_bytes(badge_url)
                    composed = await asyncio.to_thread(_compose_avatar_bytes, user_bytes, bot_bytes)
                except Exception as exc:  # noqa: BLE001 - avatar is cosmetic
                    log.debug("không ghép được badge avatar: %s", exc)

            if composed is not None:
                # Webhook.send only accepts an avatar URL, so a temporary
                # webhook with the composed bytes is the per-message solution.
                temp_webhook = await message.channel.create_webhook(
                    name="zene-embed", avatar=composed
                )
                await temp_webhook.send(username=author.display_name, view=view, wait=True)
                self.bot.stats["embedfix_avatar_badge"] += 1
            else:
                webhook = await self._get_webhook(message.channel)
                await webhook.send(
                    username=author.display_name,
                    avatar_url=author.display_avatar.url,
                    view=view,
                    wait=True,
                )
            self.bot.stats["embedfix_impersonated"] += 1
            return True
        except (discord.HTTPException, discord.Forbidden, TypeError, ValueError) as exc:
            log.warning("impersonate thất bại, gửi thường: %s", exc)
            return False
        finally:
            if temp_webhook is not None:
                with contextlib.suppress(discord.HTTPException, discord.Forbidden):
                    await temp_webhook.delete()

    async def _suppress(self, message: discord.Message) -> None:
        guild = message.guild
        if guild is None or not message.channel.permissions_for(guild.me).manage_messages:
            return
        with contextlib.suppress(discord.HTTPException, discord.Forbidden):
            await message.edit(suppress=True)

    async def _replace(self, message: discord.Message) -> None:
        guild = message.guild
        if guild is None or not message.channel.permissions_for(guild.me).manage_messages:
            return
        with contextlib.suppress(discord.HTTPException, discord.Forbidden):
            await message.delete()


    async def _embed_one(self, ctx, raw: str, hosts: tuple[str, ...], label: str, *, native: bool = False) -> None:
        """Tiếng Việt: dựng embed cho 1 link, chỉ cho hosts chỉ định; nsfw/spoiler giữ."""
        if not self.cfg.media_links_enabled:
            await ctx.send("Tính năng embed social chưa bật (ZENE_MEDIA_LINKS_ENABLED=true).")
            return
        raw = (raw or "").strip()
        if not raw:
            await ctx.send(f"Hãy cung cấp link {label}.")
            return
        try:
            canonical = await canonicalize(raw, self.cfg.media_allowed_domains, timeout=self.cfg.media_timeout)
        except ValueError as exc:
            await ctx.send(f"Link không hợp lệ hoặc domain không được phép: {exc}")
            return
        if hosts and not any(canonical.startswith("https://" + h + "/") for h in hosts):
            await ctx.send(f"Chỉ chấp nhận link {label}.")
            return

        with contextlib.suppress(discord.HTTPException):
            await ctx.defer()

        if native:
            # Tiếng Việt: YouTube dùng native Discord embed player; không custom gallery.
            # 日本語: YouTubeはDiscordネイティブプレーヤー。
            await ctx.send(content=canonical)
            self.bot.stats["embedfix_link_rewrite"] += 1
            return

        probe_ctx = LinkContext(message=getattr(ctx, "message", None), raw_url=raw, canonical=canonical)
        result = await self._probe(probe_ctx)
        if result is None or not result.has_media:
            rewritten = rewrite_social_link(canonical)
            if rewritten:
                await ctx.send(content=rewritten)
                self.bot.stats["embedfix_link_rewrite"] += 1
                return
            await ctx.send("Không lấy được media từ link này.")
            self.bot.stats["embedfix_no_media"] += 1
            return

        sensitive = result.nsfw is True or (result.nsfw is None and self.cfg.media_strict_nsfw)
        channel = getattr(ctx, "channel", None)
        is_nsfw_channel = bool(channel is not None and channel.is_nsfw())
        allowed = self._nsfw_allowed(probe_ctx, result)
        if self.cfg.nsfw_enabled and sensitive and not is_nsfw_channel and not allowed:
            await ctx.send("Nội dung nhạy cảm — chỉ hiển thị trong kênh age-restricted.")
            return

        spoiler = (
            ctx.channel.id in self.cfg.media_spoiler_default_channels
            if getattr(ctx, "channel", None) is not None
            else False
        )
        view = build_view(
            result, spoiler=spoiler, title=result.title, context=result.context, send_cta=self.cfg.media_cta
        )
        await ctx.send(view=view)
        self.bot.stats["embedfix_ok"] += 1

    @commands.hybrid_command(name="embed", description="Tạo embed media từ link social bất kỳ")
    @app_commands.describe(link="Link X / Instagram / Facebook / TikTok / ...")
    @app_commands.checks.cooldown(1, 3)
    async def embed(self, ctx, link: str) -> None:
        await self._embed_one(ctx, link, (), "social")

    @commands.hybrid_command(name="x", description="Tạo embed link X (Twitter) ngay")
    @app_commands.describe(link="Link X: https://x.com/.../status/...")
    @app_commands.checks.cooldown(1, 3)
    async def x(self, ctx, link: str) -> None:
        await self._embed_one(ctx, link, ("x.com", "twitter.com"), "X")

    @commands.hybrid_command(name="fb", description="Tạo embed link Facebook ngay")
    @app_commands.describe(link="Link Facebook")
    @app_commands.checks.cooldown(1, 3)
    async def fb(self, ctx, link: str) -> None:
        await self._embed_one(ctx, link, ("facebook.com", "fb.com"), "Facebook")

    @commands.hybrid_command(name="tt", description="Tạo embed link TikTok ngay")
    @app_commands.describe(link="Link TikTok")
    @app_commands.checks.cooldown(1, 3)
    async def tt(self, ctx, link: str) -> None:
        await self._embed_one(ctx, link, ("tiktok.com",), "TikTok")

    @commands.hybrid_command(name="youtube", description="Hiện video YouTube (native Discord player)")
    @app_commands.describe(link="Link YouTube")
    @app_commands.checks.cooldown(1, 3)
    async def youtube(self, ctx, link: str) -> None:
        await self._embed_one(ctx, link, ("youtube.com", "youtu.be"), "YouTube", native=True)

    @commands.hybrid_command(
        name="insta",
        description="Tạo embed Instagram từ link (xử lý ngay, không cần chờ auto)",
    )
    @app_commands.describe(link="Link Instagram (post/reel/IGTV): https://www.instagram.com/...")
    @app_commands.checks.cooldown(1, 3)
    async def insta(self, ctx, link: str) -> None:
        """/insta <link Instagram> → dựng embed media ngay."""
        if not self.cfg.media_links_enabled:
            await ctx.send("Tính năng embed social chưa bật (ZENE_MEDIA_LINKS_ENABLED=true).")
            return
        raw = (link or "").strip()
        if not raw:
            await ctx.send("Hãy cung cấp link Instagram. Ví dụ: `/insta https://www.instagram.com/p/...`")
            return
        try:
            canonical = await canonicalize(
                raw, self.cfg.media_allowed_domains, timeout=self.cfg.media_timeout
            )
        except ValueError as exc:
            await ctx.send(f"Link không hợp lệ hoặc domain không được phép: {exc}")
            return
        if not canonical.startswith("https://instagram.com/"):
            await ctx.send("Chỉ chấp nhận link Instagram (https://www.instagram.com/...).")
            return

        with contextlib.suppress(discord.HTTPException):
            await ctx.defer()

        probe_ctx = LinkContext(
            message=getattr(ctx, "message", None),
            raw_url=raw,
            canonical=canonical,
        )
        result = await self._probe(probe_ctx)
        if result is None or not result.has_media:
            rewritten = rewrite_social_link(canonical)
            if rewritten:
                await ctx.send(content=rewritten)
                self.bot.stats["embedfix_link_rewrite"] += 1
                return
            await ctx.send("Không lấy được media từ link này.")
            self.bot.stats["embedfix_no_media"] += 1
            return

        # Tiếng Việt: /insta không lọc NSFW (đã tắt NSFW cho Instagram).
        # 日本語: /insta はNSFW判定なし。

        spoiler = (
            ctx.channel.id in self.cfg.media_spoiler_default_channels
            if getattr(ctx, "channel", None) is not None
            else False
        )
        view = build_view(
            result,
            spoiler=spoiler,
            title=result.title,
            context=result.context,
            send_cta=self.cfg.media_cta,
        )
        await ctx.send(view=view)
        self.bot.stats["embedfix_ok"] += 1


async def setup(bot) -> None:
    await bot.add_cog(EmbedFixCog(bot))
