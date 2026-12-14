import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from src.monitor import (
    SCAN_INTERVAL_SECONDS,
    SCAN_SESSION_SECONDS,
    build_message,
    build_project_added_message,
    flatten_quests,
    process_campaign,
    quest_link,
    state_signature,
    write_private_file,
)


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

    def test_repeated_scan_session_settings(self):
        self.assertEqual(SCAN_INTERVAL_SECONDS, 10)
        self.assertEqual(SCAN_SESSION_SECONDS, 225)

    def test_state_signature_ignores_scan_timestamps_but_detects_quest_changes(self):
        state = {
            "campaigns": {
                "example": {
                    "last_successful_scan": "2026-12-14T10:00:00+00:00",
                    "quests": {"quest-1": {"locked": True}},
                }
            }
        }
        original = state_signature(state)
        state["campaigns"]["example"]["last_successful_scan"] = "2026-12-14T10:00:10+00:00"
        self.assertEqual(original, state_signature(state))

        state["campaigns"]["example"]["quests"]["quest-1"]["locked"] = False
        self.assertNotEqual(original, state_signature(state))

    def test_state_write_returns_new_file_sha(self):
        response = unittest.mock.Mock()
        response.json.return_value = {"content": {"sha": "updated-blob-sha"}}
        with patch("src.monitor.requests.put", return_value=response) as put:
            result = write_private_file(
                "token-not-used", "state.json", {"campaigns": {}}, "old-blob-sha"
            )
        self.assertEqual(result, "updated-blob-sha")
        put.assert_called_once()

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
        self.assertIn("Agent7 | New quest", sent[0][0])
        self.assertIn("Example quest", sent[0][0])

    def test_new_quest_sends_one_notification(self):
        state = {"initialized": True, "quests": {}}
        sent = self.run_scan(self.quest, state)
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0][0].startswith("🆕 <b>Agent7 | New quest</b>"))
        self.assertIn("<b>Quest:</b> Example quest", sent[0][0])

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
        self.assertIn("Agent7 | Task unlocking soon", sent[0][0])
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
        self.assertIn("Quest is now available", sent[0][0])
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
        self.assertIn("New project added to monitoring", message)
        self.assertIn("NewProject", message)
        self.assertIn("https://zealy.io/cw/newproject/questboard", message)

if __name__ == "__main__":
    unittest.main()
