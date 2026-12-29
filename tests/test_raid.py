import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import discord

from cogs.bot_raid import BotRaidCog
from cogs.panel import PanelView, panel_embed
from core.recovery import RecoveryCoordinator
from core.settings import GuildSettings
from core.texts import TextCatalog
from core.ui import OwnerConfirmation


class RaidTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.settings = GuildSettings(self.root / "guilds.json")
        self.backups = NS(restore=AsyncMock(return_value=dict(status="ok", created=0, updated=1, failed=0)))
        self.recovery = RecoveryCoordinator(self.root, self.backups, self.settings)
        self.bot = NS(settings=self.settings, recovery=self.recovery, user=NS(id=99),
                      texts=TextCatalog(Path("locales/zh_TW.json")))
        self.message_id = 0
        self.cog = BotRaidCog(self.bot)
        self.cog.reporter.queue = Mock()
        self.cog.find_bot_inviter = AsyncMock(return_value=44)
        self.guild = NS(id=1, owner_id=10, ban=AsyncMock(), kick=AsyncMock(),
                        get_member=Mock(return_value=None), text_channels=[], voice_channels=[],
                        me=NS(guild_permissions=discord.Permissions.all()),
                        get_channel=Mock(return_value=NS(id=9, mention="<#9>", delete=AsyncMock(),
                                                        permissions_for=lambda _: discord.Permissions.all())))
        self.config = self.settings.get(1)
        self.config.update(enabled=True, log_channel_id=9)
        self.interaction = NS(guild=self.guild, guild_id=1, user=NS(id=10), response=AsyncMock())

    async def audit(self, actor=20, action=discord.AuditLogAction.channel_delete):
        entry = NS(guild=self.guild, id=actor, user=NS(bot=True), user_id=actor,
                   created_at=discord.utils.utcnow(), action=action, target=NS(id=31))
        await self.cog.record_audit(entry)

    async def flood(self, actor=20):
        author = Mock(spec=discord.Member, id=actor, bot=True, roles=[])
        for _ in range(15):
            self.message_id += 1
            message = NS(guild=self.guild, author=author, content="repeat", channel=NS(id=31),
                         id=self.message_id, mention_everyone=False, delete=AsyncMock())
            await self.cog.on_message(message)

    async def test_panel_persists_and_refreshes_action(self):
        view = PanelView(self.bot, 1)
        self.assertTrue(await view.interaction_check(self.interaction))
        await PanelView.authorized_action(view, self.interaction, NS(values=["kick_bot"]))
        edited = self.interaction.response.edit_message.await_args.kwargs
        options = edited["view"].authorized_action.options
        self.assertEqual([o.value for o in options if o.default], ["kick_bot"])
        self.assertIn("踢出", edited["embed"].fields[0].value)
        self.assertEqual(len(edited["view"].to_components()), 5)
        self.assertEqual(GuildSettings(self.settings.path).get(1)["authorized_action"], "kick_bot")
        await self.audit()
        self.guild.kick.assert_awaited_once()
        self.guild.ban.assert_not_awaited()

    async def test_audit_and_flood_follow_all_actions(self):
        for source in (self.audit, self.flood):
            for action in ("alert", "kick_bot", "ban_bot", "ban_pair"):
                with self.subTest(source=source.__name__, action=action):
                    self.config["authorized_action"] = action
                    actor = 100 + self.cog.reporter.queue.call_count
                    self.guild.ban.reset_mock()
                    self.guild.kick.reset_mock()
                    self.backups.restore.reset_mock()
                    self.cog.find_bot_inviter.reset_mock()
                    await source(actor)
                    self.cog.reporter.queue.assert_called_with(self.guild)
                    bans = [c.args[0].id for c in self.guild.ban.await_args_list]
                    self.assertEqual(bans, {"ban_bot": [actor], "ban_pair": [actor, 44]}.get(action, []))
                    self.assertEqual(self.guild.kick.await_count, int(action == "kick_bot"))
                    self.assertEqual(self.cog.find_bot_inviter.await_count, int(action == "ban_pair"))
                    self.assertEqual(self.backups.restore.await_count, 2 if source == self.audit and action != "alert" else 0)
                    self.assertEqual(self.recovery.read(1, actor) is None, action == "alert")

    async def test_disabled_exempt_and_invalid_policy(self):
        for actor, changes in enumerate((dict(authorized=False), dict(whitelist_ids=[21]),
                                         dict(trusted_user_ids=[22]), dict(authorized_action="unknown")), 20):
            self.config["authorized"] = True
            self.config.update(changes)
            await self.audit(actor)
            await self.flood(actor)
            self.assertIsNone(self.recovery.read(1, actor))
        self.guild.ban.assert_not_awaited()
        self.guild.kick.assert_not_awaited()
        self.backups.restore.assert_not_awaited()

    async def test_inviter_owner_and_whitelist_exemptions(self):
        for actor, inviter in ((20, 10), (21, 44)):
            self.config["whitelist_ids"] = [44]
            self.cog.find_bot_inviter.return_value = inviter
            await self.audit(actor)
        self.assertEqual([c.args[0].id for c in self.guild.ban.await_args_list], [20, 21])

    async def test_failed_kick_never_escalates_or_claims_success(self):
        self.config["authorized_action"] = "kick_bot"
        self.guild.kick.side_effect = discord.Forbidden(NS(status=403, reason="Forbidden"), "Denied")
        with self.assertLogs("anti_raid.recovery", level="ERROR"):
            await self.audit()
        self.guild.kick.assert_awaited_once()
        self.guild.ban.assert_not_awaited()
        self.assertIn("處置失敗", str(self.cog.reporter.incidents[1]["actions"]))
        self.assertFalse(self.recovery.read(1, 20)["steps"]["source_restricted"])

    async def test_resume_respects_latest_policy(self):
        for actor, action in enumerate(("alert", "kick_bot"), 20):
            await self.recovery.add_evidence(self.guild, actor, True, "channel_create", 5, {})
            self.config["authorized_action"] = action
            await RecoveryCoordinator(self.root, self.backups, self.settings).respond(self.guild, actor, True)
        self.guild.ban.assert_not_awaited()
        self.guild.kick.assert_awaited_once()
        self.assertEqual(self.guild.kick.await_args.args[0].id, 21)
        self.backups.restore.assert_not_awaited()
        self.assertEqual(self.recovery.read(1, 21)["status"], "complete")

    async def test_owner_checks_and_permission_display(self):
        self.interaction.user.id = 42
        self.assertFalse(await PanelView(self.bot, 1).interaction_check(self.interaction))
        self.assertFalse(await OwnerConfirmation(1).interaction_check(self.interaction))
        self.guild.me.guild_permissions = discord.Permissions.none()
        self.assertIn("View Audit Log", str(panel_embed(self.bot, self.guild).to_dict()))

    async def test_failed_save_keeps_last_action(self):
        with patch.object(self.settings, "save", side_effect=OSError):
            await PanelView.authorized_action(PanelView(self.bot, 1), self.interaction, NS(values=["kick_bot"]))
        self.assertEqual(self.config["authorized_action"], "ban_pair")
        self.interaction.response.send_message.assert_awaited_once()
        self.interaction.response.edit_message.assert_not_awaited()

    async def test_alert_cooldown_does_not_suppress_changed_policy(self):
        self.config["authorized_action"] = "alert"
        await self.flood()
        self.config["authorized_action"] = "kick_bot"
        await self.flood()
        self.guild.kick.assert_awaited_once()
        self.guild.ban.assert_not_awaited()

    async def test_reconnect_processes_all_actors_under_current_settings(self):
        for actor in (20, 21):
            await self.recovery.add_evidence(self.guild, actor, True, "message_spam", 5, {})
        self.cog.inviter_cache_loaded.add(1)
        self.config.update(whitelist_ids=[20], authorized_action="kick_bot")
        with patch("cogs.bot_raid.send_alert", new_callable=AsyncMock) as alert:
            await self.cog.on_guild_available(self.guild)
            alert.assert_awaited_once()
        self.assertIsNone(self.recovery.read(1))
        self.guild.kick.assert_awaited_once()
        self.assertEqual(self.guild.kick.await_args.args[0].id, 21)
        self.guild.ban.assert_not_awaited()

    async def test_confirmation_cancel_and_confirm(self):
        for decision in (True, False):
            view = OwnerConfirmation(1)
            button = view.confirm if decision else view.cancel
            await button.callback(self.interaction)
            self.assertTrue(view.is_finished())
            self.assertEqual(view.confirmed, decision)
            self.assertFalse(await view.interaction_check(self.interaction))

    async def test_delivery_ignores_unconfigured_channel_with_same_name(self):
        from core.notifications import send_alert

        public = NS(name="logs", send=AsyncMock())
        self.guild.text_channels = [public]
        self.guild.get_channel.return_value = None
        self.guild.owner = NS(send=AsyncMock())
        await send_alert(self.bot, self.guild, "test")
        public.send.assert_not_awaited()
        self.guild.owner.send.assert_awaited_once()

    def test_invalid_settings_are_preserved(self):
        self.settings.path.write_text("{", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            GuildSettings(self.settings.path)
        self.assertEqual(self.settings.path.read_text(encoding="utf-8"), "{")
