import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from src.monitor import build_message, build_project_added_message, flatten_quests, process_campaign, quest_link, reconcile_monitored_projects


class ProjectTrackingTests(unittest.TestCase):
    def test_removed_project_is_pruned_from_tracking(self):
        state = {
            "campaigns": {"old-project": {"initialized": True}},
            "monitored_projects": ["old-project", "still-enabled"],
        }
        campaigns = [{"id": "still-enabled"}]

        tracked = reconcile_monitored_projects(state, campaigns)

        self.assertEqual(tracked, {"still-enabled"})
        self.assertEqual(state["monitored_projects"], ["still-enabled"])
        # Pruning tracking must not delete saved quest history.
        self.assertIn("old-project", state["campaigns"])

    def test_readded_project_is_untracked_and_can_trigger_added_alert(self):
        state = {"monitored_projects": ["still-enabled"]}
        campaigns = [{"id": "still-enabled"}, {"id": "readded-project"}]

        tracked = reconcile_monitored_projects(state, campaigns)

        self.assertNotIn("readded-project", tracked)
        self.assertEqual(state["monitored_projects"], ["still-enabled"])

    def test_first_run_migration_remains_quiet_for_existing_campaigns(self):
        state = {"campaigns": {"existing-project": {"initialized": True}}}
        campaigns = [{"id": "existing-project"}, {"id": "new-project"}]

        tracked = reconcile_monitored_projects(state, campaigns)

        self.assertEqual(tracked, {"existing-project"})
        self.assertEqual(state["monitored_projects"], ["existing-project"])


class MonitorRuleTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        self.campaign = {"id": "agent7", "name": "Agent7"}
        self.quest = {
            "id": "quest-123",
            "name": "Example quest",
            "description": "",
            "category_id": "category-456",
            "category_title": "General",
            "locked": False,
            "opened": True,
            "conditions": [],
            "condition_operator": "AND",
            "rewards": [],
            "recurrence": {},
            "tasks": [],
        }

    def run_scan(self, quest, state):
        sent = []

        def fake_send(token, chat_id, message, errors, context):
            sent.append((message, context))
            return True

        with patch("src.monitor.try_send", side_effect=fake_send):
            process_campaign(
                self.campaign, {"quest-123": quest}, state,
                "token-not-used", "chat-not-used", self.now, [],
            )
        return sent

    def test_first_scan_is_quiet_baseline(self):
        state = {}
        sent = self.run_scan(self.quest, state)
        self.assertEqual(sent, [])
        self.assertTrue(state["initialized"])
        self.assertTrue(state["quests"]["quest-123"]["new_notified"])


    def test_empty_questboard_establishes_baseline_and_first_later_quest_alerts(self):
        state = {}
        empty_quests = flatten_quests([])
        self.assertEqual(empty_quests, {})
        sent = []

        def fake_send(token, chat_id, message, errors, context):
            sent.append((message, context))
            return True

        with patch("src.monitor.try_send", side_effect=fake_send):
            process_campaign(
                self.campaign, empty_quests, state,
                "token-not-used", "chat-not-used", self.now, [],
            )

        self.assertTrue(state["initialized"])
        self.assertEqual(state["quests"], {})
        self.assertEqual(sent, [])

        with patch("src.monitor.try_send", side_effect=fake_send):
            process_campaign(
                self.campaign, {"quest-123": self.quest}, state,
                "token-not-used", "chat-not-used", self.now, [],
            )

        self.assertEqual(len(sent), 1)
        self.assertIn("Agent7 | V2 | 🆕 New quest", sent[0][0])
        self.assertIn("Example quest", sent[0][0])

    def test_new_quest_sends_one_notification(self):
        state = {"initialized": True, "quests": {}}
        sent = self.run_scan(self.quest, state)
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0][0].startswith("<b>Agent7 | V2 | 🆕 New quest</b>"))
        self.assertIn("<b>Quest:</b> Example quest", sent[0][0])
        self.assertIn("<b>Category:</b> General", sent[0][0])
        self.assertIn("<b>Detected:</b> 10 Dec 2026, 01:00:00 PM WAT", sent[0][0])
        self.assertIn("Open exact quest", sent[0][0])
        self.assertEqual(len(sent[0][0].splitlines()), 5)
        self.assertNotIn("\\n", sent[0][0])

    def test_timer_lock_sends_one_reminder_in_eleven_minute_window(self):
        quest = dict(self.quest)
        quest.update({
            "locked": True,
            "conditions": [{
                "type": "date",
                "value": (self.now + timedelta(minutes=8)).isoformat(),
                "fulfilled": False,
            }],
        })
        state = {"initialized": True, "quests": {"quest-123": {
            "locked": True, "new_notified": True,
            "timer_reminded": False, "unlock_notified": False,
        }}}
        sent = self.run_scan(quest, state)
        self.assertEqual(len(sent), 1)
        self.assertIn("Agent7 | V2 | ⏳ Task unlocking soon", sent[0][0])
        self.assertIn("<b>Detected:</b> 10 Dec 2026, 01:00:00 PM WAT", sent[0][0])
        self.assertIn("Unlocking soon", sent[0][0])
        self.assertNotIn("<b>Unlocks:</b>", sent[0][0])
        self.assertNotIn("11 minutes before opening", sent[0][0])
        self.assertTrue(state["quests"]["quest-123"]["timer_reminded"])

        sent_again = self.run_scan(quest, state)
        self.assertEqual(sent_again, [])

    def test_prerequisite_unlock_sends_one_available_notification(self):
        locked = dict(self.quest)
        locked.update({
            "locked": True,
            "conditions": [{
                "type": "quest",
                "value": "prerequisite-id",
                "fulfilled": False,
            }],
        })
        state = {"initialized": True, "quests": {"quest-123": {
            "locked": True, "new_notified": True,
            "timer_reminded": False, "unlock_notified": False,
        }}}
        available = dict(self.quest)
        sent = self.run_scan(available, state)
        self.assertEqual(len(sent), 1)
        self.assertIn("Agent7 | V2 | 🔓 Quest is now available", sent[0][0])
        self.assertIn("<b>Detected:</b> 10 Dec 2026, 01:00:00 PM WAT", sent[0][0])
        self.assertTrue(state["quests"]["quest-123"]["unlock_notified"])

    def test_timed_quest_does_not_send_second_alert_when_opened(self):
        state = {"initialized": True, "quests": {"quest-123": {
            "locked": True, "new_notified": True,
            "timer_reminded": True, "unlock_notified": False,
        }}}
        sent = self.run_scan(self.quest, state)
        self.assertEqual(sent, [])
        self.assertTrue(state["quests"]["quest-123"]["unlock_notified"])

    def test_exact_quest_link_contains_category_and_quest_ids(self):
        self.assertEqual(
            quest_link("agent7", self.quest),
            "https://zealy.io/cw/agent7/questboard/category-456/quest-123",
        )


    def test_project_added_message_includes_project_and_questboard_link(self):
        message = build_project_added_message({
            "name": "NewProject",
            "url": "https://zealy.io/cw/newproject/questboard",
        })
        self.assertIn("NewProject | V2 | Project added to monitoring", message)
        self.assertIn("NewProject", message)
        self.assertIn("https://zealy.io/cw/newproject/questboard", message)

if __name__ == "__main__":
    unittest.main()
