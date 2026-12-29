import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import discord

from cogs.bot_raid import BotRaidCog
from cogs.external_apps import ExternalAppsCog
from cogs.panel import PanelView, panel_embed
from cogs.spam import SpamCog
from core.messages import MessageCleaner, signature, similar
from core.recovery import RecoveryCoordinator
from core.settings import GuildSettings
from core.texts import TextCatalog


class Defenses(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        settings = GuildSettings(root / "guilds.json")
        self.config = settings.get(1)
        self.config.update(enabled=True, authorized_action="ban_bot")
        self.bot = NS(user=NS(id=999), settings=settings, fetch_webhook=AsyncMock(),
                      texts=TextCatalog(Path("locales/zh_TW.json")),
                      recovery=RecoveryCoordinator(root, NS(restore=AsyncMock()), settings))
        self.channel = NS(id=50, mention="<#50>", delete_messages=AsyncMock(), send=AsyncMock())
        self.author = NS(id=42, bot=False, mention="<@42>", timeout=AsyncMock(), roles=[], top_role=2)
        self.channels = {}
        self.guild = NS(id=1, owner_id=10, ban=AsyncMock(), kick=AsyncMock(), get_member=lambda _: self.author,
                        fetch_member=AsyncMock(return_value=self.author), get_channel=self.channels.get,
                        me=NS(top_role=4, guild_permissions=discord.Permissions.all()),
                        text_channels=[], voice_channels=[])
        self.spam = SpamCog(self.bot)
        self.external = ExternalAppsCog(self.bot)
        self.raid = BotRaidCog(self.bot)
        self.raid.reporter.queue = Mock()
        self.alert = AsyncMock()
        for module in ("spam", "external_apps", "bot_raid"):
            mock = patch(f"cogs.{module}.send_alert", self.alert)
            mock.start()
            self.addCleanup(mock.stop)

    def message(self, index, text="買一送一優惠活動", hook=None, app=None):
        metadata = NS(user=self.author, is_user_integration=lambda: True) if app else None
        return NS(id=index, content=text, author=self.author, channel=self.channel, guild=self.guild,
                  application_id=app, application=None, interaction_metadata=metadata,
                  webhook_id=hook, mention_everyone=False, attachments=[], delete=AsyncMock())

    async def test_similar_cluster_only(self):
        for i, value in enumerate(["正常對話", "買一送一優惠活動1", "買一送一優惠活動2",
                                   "買一送一優惠活動３", "買一送一優惠活\u200b動4"]):
            await self.spam.on_message(self.message(i, value))
        self.author.timeout.assert_awaited_once()
        batch = self.channel.delete_messages.await_args.args[0]
        self.assertEqual([m.id for m in batch], [1, 2, 3, 4])
        self.assertTrue(similar("a" * 1000, "a" * 999 + "b", .92))
        self.assertEqual(signature(self.message(1, "Ａ\u200bＢ")), "ab")

    async def test_fast_unrelated_chat_and_empty_messages(self):
        for i, text in enumerate(["早安", "你好", "今天去看電影", "好的", "幾點鐘", "不知道", "六點吧"] + [""] * 8):
            await self.spam.on_message(self.message(i, text))
        self.author.timeout.assert_not_awaited()
        self.channel.delete_messages.assert_not_awaited()

    async def test_malicious_webhook_without_text(self):
        hook = NS(id=99, guild_id=1, type=discord.WebhookType.incoming, delete=AsyncMock())
        self.bot.fetch_webhook.return_value = hook
        for i in range(15):
            await self.spam.on_message(self.message(i, "", hook=99))
        hook.delete.assert_awaited_once()
        self.author.timeout.assert_not_awaited()
        self.channel.delete_messages.assert_awaited_once()
        self.alert.assert_awaited_once()

    async def test_webhook_exemption_and_type(self):
        self.config["whitelist_ids"] = [99]
        hook = NS(id=88, guild_id=1, type=discord.WebhookType.channel_follower, delete=AsyncMock())
        self.bot.fetch_webhook.return_value = hook
        for i in range(5):
            await self.spam.on_message(self.message(i, hook=99))
        self.bot.fetch_webhook.assert_not_awaited()
        self.channel.delete_messages.assert_not_awaited()
        for i in range(5):
            await self.spam.on_message(self.message(i, hook=88))
        hook.delete.assert_not_awaited()

    async def test_webhook_mentions_and_delete_permission_failure(self):
        hook = NS(id=99, guild_id=1, type=discord.WebhookType.incoming, delete=AsyncMock())
        self.bot.fetch_webhook.return_value = hook
        self.channel.delete_messages.side_effect = discord.Forbidden(NS(status=403, reason="Denied"), "Denied")
        for i in range(3):
            message = self.message(i, "通知", hook=99)
            message.mention_everyone = True
            await self.spam.on_message(message)
        hook.delete.assert_awaited_once()
        self.assertIn("失敗 3", self.alert.await_args.args[2])

    async def test_external_punishment_starts_before_cleanup_finishes(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def blocked(*args, **kwargs):
            started.set()
            await release.wait()

        self.channel.delete_messages.side_effect = blocked
        for i in range(4):
            await self.external.on_message(self.message(i, app=55))
        self.guild.kick.assert_not_awaited()
        task = asyncio.create_task(self.external.on_message(self.message(4, app=55)))
        try:
            await asyncio.wait_for(started.wait(), 1)
            self.guild.kick.assert_awaited_once()
            self.assertFalse(task.done())
        finally:
            release.set()
            await task
        next_message = self.message(5, app=55)
        await self.external.on_message(next_message)
        next_message.delete.assert_awaited_once()
        self.guild.kick.assert_awaited_once()

    async def test_external_isolation_duplicates_and_alert(self):
        for i in range(4):
            for app in (66, 77):
                message = self.message(i, app=app)
                await self.external.on_message(message)
                await self.external.on_message(message)
        self.alert.assert_not_awaited()
        self.config["unauthorized_action"] = "alert"
        await self.external.on_message(self.message(4, app=66))
        self.alert.assert_awaited_once()
        self.guild.kick.assert_not_awaited()
        self.channel.delete_messages.assert_not_awaited()

    async def test_bulk_limits_and_deduplication(self):
        batch = [self.message(i) for i in range(201)]
        self.assertEqual(await MessageCleaner().delete(batch + batch), (201, 0))
        self.assertEqual([len(c.args[0]) for c in self.channel.delete_messages.await_args_list], [100, 100])
        batch[-1].delete.assert_awaited_once()

    async def create(self, target):
        self.author.bot = True
        self.channels[target] = NS(id=target, delete=AsyncMock())
        await self.raid.record_audit(NS(id=target, guild=self.guild, user_id=42, user=self.author,
                                        target=self.channels[target], created_at=discord.utils.utcnow(),
                                        action=discord.AuditLogAction.channel_create))

    async def test_higher_role_deletes_only_confirmed_channels(self):
        self.author.top_role = 5
        self.config["log_channel_id"] = 51
        self.channels[81] = NS(delete=AsyncMock())
        for target in (51, 52, 53, 54):
            await self.create(target)
        self.guild.ban.assert_not_awaited()
        self.channels[51].delete.assert_not_awaited()
        self.channels[81].delete.assert_not_awaited()
        for target in (52, 53, 54):
            self.channels[target].delete.assert_awaited_once()
        journal = self.bot.recovery.read(1, 42)
        self.assertEqual(journal["cleaned"]["channels"], 3)
        self.assertEqual(journal["restriction"], "hierarchy")

    async def test_urgent_cleanup_precedes_slow_ban_and_recovery(self):
        release = asyncio.Event()
        deleted = asyncio.Event()
        async def wait(*args, **kwargs):
            await release.wait()
        self.guild.ban.side_effect = wait
        await self.create(51)
        await self.create(52)
        self.channels[51].delete.side_effect = lambda **kw: deleted.set()
        lock = self.bot.recovery.locks.setdefault(1, asyncio.Lock())
        await lock.acquire()
        job = asyncio.create_task(self.create(53))
        try:
            await asyncio.wait_for(deleted.wait(), 1)
            self.assertFalse(job.done())
        finally:
            lock.release()
            release.set()
            await job
        self.channels[51].delete.assert_awaited_once()

    async def test_invite_policy_and_panel(self):
        self.author.bot = True
        self.author.guild_permissions = discord.Permissions(administrator=True)
        entry = NS(guild=self.guild, id=100, action=discord.AuditLogAction.bot_add, user_id=3,
                   target=self.author, created_at=discord.utils.utcnow())
        await self.raid.record_audit(entry)
        self.alert.assert_awaited_once()
        self.guild.kick.assert_not_awaited()
        self.config["kick_risky_bots"] = True
        self.assertIn("自動踢出", str(panel_embed(self.bot, self.guild).to_dict()))
        self.assertEqual(len(PanelView(self.bot, 1).to_components()[0]["components"]), 5)
        await self.raid.review_invite(self.guild, 42, 3)
        self.guild.kick.assert_awaited_once()
        self.config["authorized_action"] = "alert"
        await self.raid.review_invite(self.guild, 42, 3)
        self.config.update(authorized_action="ban_pair", whitelist_ids=[42])
        await self.raid.review_invite(self.guild, 42, 3)
        self.guild.kick.assert_awaited_once()
        self.guild.ban.assert_not_awaited()

    async def test_audit_before_channel_cache(self):
        fresh = NS(id=70, delete=AsyncMock())
        self.guild.fetch_channel = AsyncMock(return_value=fresh)
        result = await self.bot.recovery.remove_channel(self.guild, 42, 70, urgent=True)
        self.assertEqual(result, "removed")
        fresh.delete.assert_awaited_once()

    async def test_channel_burst_under_alert_mode(self):
        self.config["authorized_action"] = "alert"
        for target in (51, 52, 53):
            await self.create(target)
        self.guild.ban.assert_not_awaited()
        for channel in self.channels.values():
            channel.delete.assert_not_awaited()
        self.assertIsNone(self.bot.recovery.read(1, 42))

    async def test_cross_channel_app_with_whitelisted_source(self):
        self.config["whitelist_ids"] = [55]
        for index in range(3):
            message = self.message(index, app=55)
            message.channel = NS(id=index, mention=f"<#{index}>")
            await self.external.on_message(message)
            message.delete.assert_not_awaited()
        self.alert.assert_awaited_once()
        self.guild.kick.assert_not_awaited()

    async def test_parallel_burst_has_one_ban_and_no_duplicate_channel_deletes(self):
        await asyncio.gather(*(self.create(i) for i in range(100, 130)))
        self.guild.ban.assert_awaited_once()
        for channel in self.channels.values():
            channel.delete.assert_awaited_once()
        self.assertEqual(self.bot.recovery.read(1, 42)["cleaned"]["channels"], 30)
