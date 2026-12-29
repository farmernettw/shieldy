import unittest
import tempfile
from pathlib import Path

from core.recovery import RecoveryCoordinator

from core.risk import ThreatAssessor
from core.risk import RiskAssessment
from core.incidents import IncidentReporter


class ThreatAssessorTests(unittest.TestCase):
    def test_three_bot_channels_in_two_seconds_is_critical(self):
        assessor = ThreatAssessor()
        first = assessor.observe(1, 20, "channel_create", actor_is_bot=True, now=0.0)
        second = assessor.observe(1, 20, "channel_create", actor_is_bot=True, now=0.4)
        self.assertFalse(first.should_defend)
        self.assertFalse(second.should_defend)
        third = assessor.observe(1, 20, "channel_create", actor_is_bot=True, now=1.8)
        self.assertTrue(third.should_defend)
        self.assertEqual(third.level, "critical")
        self.assertGreaterEqual(third.confidence, 0.9)

    def test_normal_human_channel_setup_does_not_trigger(self):
        assessor = ThreatAssessor()
        for index in range(2):
            result = assessor.observe(1, 30, "channel_create", actor_is_bot=False, now=index * 0.2)
        self.assertFalse(result.should_defend)

    def test_cross_type_burst_by_unknown_bot_triggers(self):
        assessor = ThreatAssessor()
        assessor.observe(1, 40, "channel_delete", actor_is_bot=True, now=0.0)
        result = assessor.observe(1, 40, "role_delete", actor_is_bot=True, now=0.4)
        self.assertTrue(result.should_defend)
        self.assertGreaterEqual(result.confidence, 0.8)

    def test_owner_bulk_management_is_not_auto_defended(self):
        assessor = ThreatAssessor()
        for index, event in enumerate([
            "channel_delete", "channel_create", "role_delete", "role_create",
            "webhook_create", "guild_update", "channel_delete",
        ]):
            result = assessor.observe(1, 10, event, actor_is_bot=False, is_owner=True, now=index * 0.1)
        self.assertFalse(result.should_defend)


class RecoveryJournalTests(unittest.IsolatedAsyncioTestCase):
    async def test_evidence_is_persisted_for_restart_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            coordinator = RecoveryCoordinator(Path(directory), backups=object(), settings=object())

            class Guild:
                id = 123

            await coordinator.add_evidence(
                Guild(), 456, True, "channel_create", 789,
                {"level": "critical", "score": 8, "confidence": 0.9},
            )
            journal = coordinator.read(123)
            self.assertEqual(journal["status"], "detected")
            self.assertEqual(journal["actor_id"], 456)
            self.assertEqual(journal["evidence"]["channel_create"], [789])

    async def test_attack_containment_and_cleanup_precede_snapshot_restore(self):
        with tempfile.TemporaryDirectory() as directory:
            order = []

            class Settings:
                def __init__(self):
                    self.config = {"enabled": True, "log_channel_id": 9}

                def get(self, _guild_id):
                    return self.config

                def save(self):
                    pass

            class Channel:
                id = 9

            class Guild:
                id = 124

                async def ban(self, *_args, **_kwargs):
                    order.append("ban")

                def get_channel(self, _channel_id):
                    return Channel()

            class Backups:
                async def restore(self, _guild, _config, *, log_channel_only=False):
                    order.append("log_restore" if log_channel_only else "snapshot_restore")
                    return {"status": "ok", "created": 0, "updated": 0, "failed": 0}

            coordinator = RecoveryCoordinator(Path(directory), Backups(), Settings())

            async def clean_resources(_guild, _journal):
                order.append("clean")

            async def clean_messages(_guild, _actor_id, _journal):
                order.append("messages")

            coordinator._clean_evidence = clean_resources
            coordinator._clean_messages = clean_messages
            guild = Guild()
            await coordinator.add_evidence(
                guild, 456, True, "channel_delete", 789, {"level": "critical"}
            )
            await coordinator.respond(guild, 456, True)
            self.assertEqual(order, ["ban", "clean", "log_restore", "snapshot_restore", "messages"])

    def test_incident_summary_aggregates_resources_into_one_embed(self):
        reporter = IncidentReporter(None)
        assessment = RiskAssessment("critical", 10, 0.9, ("channel_delete×2",), True)

        class Guild:
            id = 321

        reporter.track(Guild(), 111, True, "channel_delete", 222, assessment)
        reporter.track(Guild(), 111, True, "role_delete", 333, assessment)
        embed = reporter.make_embed(reporter.incidents[321])
        self.assertEqual(embed.title, "防禦事件處理總表")
        self.assertEqual(len(embed.fields), 5)
        self.assertIn("222", embed.fields[2].value)
        self.assertIn("333", embed.fields[2].value)

if __name__ == "__main__":
    unittest.main()
