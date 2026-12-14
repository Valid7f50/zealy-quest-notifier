import asyncio
import base64
import html
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import requests
from playwright.async_api import async_playwright

DATA_REPO = "Valid7f50/zealy-notifier-data"
CAMPAIGNS_PATH = "campaigns.json"
STATE_PATH = "state.json"
GITHUB_API = "https://api.github.com"
TELEGRAM_API = "https://api.telegram.org"
REMINDER_MINUTES = 11
SCAN_INTERVAL_SECONDS = 10
SCAN_SESSION_SECONDS = 225
QUESTBOARD_FILTERS = "filters=locked&filters=available&filters=inCooldown&filters=inReview"


def github_headers(token):
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def read_private_file(token, path):
    response = requests.get(
        f"{GITHUB_API}/repos/{DATA_REPO}/contents/{path}",
        headers=github_headers(token),
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json()
    raw = base64.b64decode(payload["content"]).decode("utf-8")
    return json.loads(raw), payload["sha"]


def write_private_file(token, path, value, sha):
    content = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
    response = requests.put(
        f"{GITHUB_API}/repos/{DATA_REPO}/contents/{path}",
        headers=github_headers(token),
        json={
            "message": "Update Zealy quest notification state",
            "content": encoded,
            "sha": sha,
        },
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json()
    return payload["content"]["sha"]


async def fetch_questboard(browser, campaign, semaphore):
    """Fetch one complete questboard using a shared browser and bounded concurrency."""
    slug = campaign["id"]
    expected = f"/communities/{slug}/questboard/v2"

    def is_questboard_response(response):
        return (
            expected in response.url
            and "api-v1.zealy.io" in response.url
            and response.status == 200
        )

    async with semaphore:
        page = await browser.new_page()
        try:
            # Wait for the actual Zealy API response rather than sleeping for a
            # fixed five seconds after every page navigation.
            async with page.expect_response(is_questboard_response, timeout=30000) as response_info:
                response = await page.goto(
                    campaign["url"],
                    wait_until="domcontentloaded",
                    timeout=60000,
                )
                if response is None or response.status >= 400:
                    raise RuntimeError(
                        f"Questboard page returned HTTP {response.status if response else 'no response'}"
                    )

            api_response = await response_info.value
            categories = await api_response.json()
            if not isinstance(categories, list):
                raise RuntimeError(f"Questboard response for {slug} was not a category list")

            actual_count = sum(len(category.get("quests", [])) for category in categories)
            expected_count = sum(
                int(category.get("totalQuestCount", len(category.get("quests", []))))
                for category in categories
            )
            if actual_count != expected_count:
                raise RuntimeError(
                    f"Incomplete questboard for {slug}: received {actual_count} of {expected_count} quests"
                )
            return categories
        finally:
            await page.close()


async def fetch_all_questboards(browser, campaigns, semaphore):
    """Fetch every project concurrently using the session's shared browser."""
    return await asyncio.gather(
        *(fetch_questboard(browser, campaign, semaphore) for campaign in campaigns),
        return_exceptions=True,
    )


def flatten_quests(categories):
    quests = {}
    for category in categories:
        category_id = category.get("id")
        category_title = category.get("title", "Uncategorized")
        for quest in category.get("quests", []):
            quest_id = quest.get("id")
            if not quest_id or not category_id:
                continue
            quests[quest_id] = {
                "id": quest_id,
                "name": quest.get("name", "Untitled quest"),
                "description": quest.get("description") or "",
                "category_id": category_id,
                "category_title": category_title,
                "locked": bool(quest.get("locked", False)),
                "opened": bool(quest.get("opened", True)),
                "conditions": quest.get("conditions") or [],
                "condition_operator": str(quest.get("conditionOperator", "AND")).upper(),
                "rewards": quest.get("rewards") or [],
                "recurrence": quest.get("recurrence") or {},
                "tasks": quest.get("tasks") or [],
            }
    return quests


def parse_datetime(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return None


def timer_unlock_at(quest, now):
    """Return the relevant future date condition only when it can unlock the quest."""
    conditions = quest["conditions"]
    date_conditions = [
        condition for condition in conditions
        if condition.get("type") == "date" and not condition.get("fulfilled", False)
    ]
    if not date_conditions:
        return None

    future_dates = []
    for condition in date_conditions:
        unlock_at = parse_datetime(condition.get("value"))
        if unlock_at and unlock_at > now:
            future_dates.append(unlock_at)
    if not future_dates:
        return None

    non_date = [condition for condition in conditions if condition.get("type") != "date"]
    operator = quest["condition_operator"]

    if operator == "AND":
        if any(not condition.get("fulfilled", False) for condition in non_date):
            return None
        return max(future_dates)

    # With OR, a future date condition is itself a valid route to unlocking.
    if operator == "OR":
        return min(future_dates)

    return None


def reward_label(quest):
    values = []
    for reward in quest.get("rewards", []):
        if reward.get("type") == "xp":
            values.append(f'{reward.get("value", 0)} XP')
    return ", ".join(values)


def quest_link(slug, quest):
    return (
        f"https://zealy.io/cw/{slug}/questboard/"
        f"{quest['category_id']}/{quest['id']}"
    )


def telegram_send(token, chat_id, text):
    response = requests.post(
        f"{TELEGRAM_API}/bot{token}/sendMessage",
        json={
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json()
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram rejected a message: {payload.get('description', 'unknown error')}")
    return True


def try_send(token, chat_id, message, errors, context):
    try:
        telegram_send(token, chat_id, message)
        return True
    except Exception as exc:
        errors.append(f"{context}: {exc}")
        print(f"ERROR sending Telegram notification ({context}): {exc}")
        return False


def build_message(kind, campaign, quest, unlock_at=None):
    name = html.escape(quest["name"])
    community = html.escape(campaign["name"])
    category = html.escape(quest["category_title"])
    link = html.escape(quest_link(campaign["id"], quest), quote=True)
    reward = reward_label(quest)
    reward_line = f"\n<b>Reward:</b> {html.escape(reward)}" if reward else ""

    if kind == "new":
        # Put the project first so it remains visible in compact Telegram previews.
        heading = f"🆕 <b>{community} | New quest</b>"
        community_line = ""
    elif kind == "reminder":
        # Keep the existing 11-minute detection window, but avoid presenting
        # Zealy's estimated unlock timestamp as an exact countdown.
        heading = f"⏳ <b>{community} | Task unlocking soon</b>"
        community_line = ""
        reward_line += "\n<b>Expected:</b> Unlocking soon"
    else:
        heading = "🔓 <b>Quest is now available</b>"
        community_line = f"\n<b>Community:</b> {community}"

    return (
        f"{heading}{community_line}\n"
        f"<b>Quest:</b> {name}\n"
        f"<b>Category:</b> {category}"
        f"{reward_line}\n"
        f'<a href="{link}">Open exact quest</a>'
    )


def build_project_added_message(campaign):
    name = html.escape(campaign["name"])
    link = html.escape(campaign["url"], quote=True)
    return (
        "🆕 <b>New project added to monitoring</b>\n"
        f"<b>Project:</b> {name}\n"
        f'<a href="{link}">Open questboard</a>'
    )


def process_campaign(campaign, current_quests, campaign_state, token, chat_id, now, notification_errors):
    was_initialized = campaign_state.get("initialized", False)
    old_quests = campaign_state.get("quests", {})
    next_quests = {}
    sent_count = 0

    for quest_id, quest in current_quests.items():
        previous = old_quests.get(quest_id)
        record = dict(previous or {})
        was_locked = previous.get("locked", quest["locked"]) if previous else quest["locked"]
        record.update({
            "name": quest["name"],
            "category_id": quest["category_id"],
            "locked": quest["locked"],
            "opened": quest["opened"],
        })

        # The first successful scan is a quiet baseline, not a mass announcement.
        if previous is None:
            record.setdefault("new_notified", False)
            record.setdefault("timer_reminded", False)
            record.setdefault("unlock_notified", False)
            if was_initialized:
                if try_send(
                    token, chat_id, build_message("new", campaign, quest),
                    notification_errors, f"{campaign['name']} / {quest['name']} (new)",
                ):
                    record["new_notified"] = True
                    sent_count += 1
            else:
                # First scan quietly establishes the baseline.
                record["new_notified"] = True
        elif not record.get("new_notified", False):
            if try_send(
                token, chat_id, build_message("new", campaign, quest),
                notification_errors, f"{campaign['name']} / {quest['name']} (new)",
            ):
                record["new_notified"] = True
                sent_count += 1

        # Timed locks get one warning during the 11-minute window.
        unlock_at = timer_unlock_at(quest, now) if quest["locked"] else None
        if (
            unlock_at
            and not record.get("timer_reminded", False)
            and now >= unlock_at - timedelta(minutes=REMINDER_MINUTES)
            and now < unlock_at
        ):
            if try_send(
                token, chat_id, build_message("reminder", campaign, quest, unlock_at),
                notification_errors, f"{campaign['name']} / {quest['name']} (timer reminder)",
            ):
                record["timer_reminded"] = True
                sent_count += 1

        # A timed quest already reminded must not send a second alert on opening.
        if previous and was_locked and not quest["locked"] and not record.get("unlock_notified", False):
            if record.get("timer_reminded", False):
                record["unlock_notified"] = True
            else:
                if try_send(
                    token, chat_id, build_message("unlocked", campaign, quest),
                    notification_errors, f"{campaign['name']} / {quest['name']} (unlocked)",
                ):
                    record["unlock_notified"] = True
                    sent_count += 1

        next_quests[quest_id] = record

    campaign_state["initialized"] = True
    campaign_state["quests"] = next_quests
    campaign_state["last_successful_scan"] = now.isoformat()
    return sent_count


def state_signature(state):
    """Compare meaningful state changes without treating scan timestamps as changes."""
    snapshot = json.loads(json.dumps(state))
    for campaign_state in snapshot.get("campaigns", {}).values():
        campaign_state.pop("last_successful_scan", None)
    return json.dumps(snapshot, sort_keys=True)


async def run_monitor_session(campaigns, state, state_sha, github_token, telegram_token, chat_id):
    """Keep one browser open and repeat full scans during this workflow session."""
    session_errors = []
    notification_errors_seen = []
    total_sent = 0
    cycle = 0

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        semaphore = asyncio.Semaphore(4)
        session_deadline = time.monotonic() + SCAN_SESSION_SECONDS

        try:
            while True:
                cycle_started = time.monotonic()
                state_before_scan = state_signature(state)
                now = datetime.now(timezone.utc)
                cycle_errors = []
                notification_errors = []

                fetch_results = await fetch_all_questboards(browser, campaigns, semaphore)

                # Process projects in config order to keep notifications deterministic.
                for campaign, fetch_result in zip(campaigns, fetch_results):
                    slug = campaign["id"]
                    try:
                        if isinstance(fetch_result, Exception):
                            raise fetch_result
                        current_quests = flatten_quests(fetch_result)
                        campaign_state = state["campaigns"].setdefault(slug, {})
                        sent = process_campaign(
                            campaign, current_quests, campaign_state,
                            telegram_token, chat_id, now, notification_errors,
                        )
                        total_sent += sent

                        tracked_projects = set(state.get("monitored_projects", []))
                        if slug not in tracked_projects:
                            if try_send(
                                telegram_token, chat_id, build_project_added_message(campaign),
                                notification_errors, f"{campaign['name']} (project added)",
                            ):
                                tracked_projects.add(slug)
                                state["monitored_projects"] = sorted(tracked_projects)
                                total_sent += 1

                        print(
                            f"Scan {cycle + 1}: monitored {campaign['name']}: "
                            f"{len(current_quests)} quests, {sent} notifications sent"
                        )
                    except Exception as exc:
                        cycle_errors.append(f"{campaign.get('name', slug)}: {exc}")
                        print(f"ERROR monitoring {slug}: {exc}")

                # Save immediately when quest or notification state changes.
                # This avoids creating a data-repo commit for every unchanged scan.
                if state_signature(state) != state_before_scan:
                    state_sha = write_private_file(github_token, STATE_PATH, state, state_sha)
                cycle += 1
                session_errors.extend(cycle_errors)
                notification_errors_seen.extend(notification_errors)

                print(
                    f"Scan {cycle} complete. Notifications sent this session: {total_sent}. "
                    f"Next scan target: {SCAN_INTERVAL_SECONDS}s."
                )

                remaining = session_deadline - time.monotonic()
                if remaining <= 0:
                    break

                # Target 10 seconds between scan starts, not 10 seconds after
                # the previous scan finishes. If a scan takes longer, continue
                # immediately rather than adding another delay.
                elapsed = time.monotonic() - cycle_started
                sleep_for = max(0, SCAN_INTERVAL_SECONDS - elapsed)
                if sleep_for > 0:
                    await asyncio.sleep(min(sleep_for, remaining))
        finally:
            await browser.close()

    # Persist the latest successful-scan timestamps once before exiting.
    state_sha = write_private_file(github_token, STATE_PATH, state, state_sha)

    print(
        f"Monitoring session complete. Scans: {cycle}. "
        f"Notifications sent: {total_sent}."
    )

    if session_errors or notification_errors_seen:
        if session_errors:
            print("Some campaign scans failed during this session:")
            for error in session_errors:
                print(f"- {error}")
        if notification_errors_seen:
            print("Some notifications failed and may be retried:")
            for error in notification_errors_seen:
                print(f"- {error}")
        sys.exit(1)


def main():
    github_token = os.environ["DATA_REPO_TOKEN"]
    telegram_token = os.environ["BOT_TOKEN"]
    chat_id = os.environ["CHAT_ID"]

    config, _ = read_private_file(github_token, CAMPAIGNS_PATH)
    state, state_sha = read_private_file(github_token, STATE_PATH)
    state.setdefault("schema_version", 2)
    state.setdefault("campaigns", {})

    campaigns = [item for item in config.get("campaigns", []) if item.get("enabled", True)]
    # Migrate existing monitored projects quietly. Only projects added after this
    # baseline receive a project-added announcement.
    if "monitored_projects" not in state:
        state["monitored_projects"] = list(state["campaigns"].keys())

    asyncio.run(
        run_monitor_session(
            campaigns, state, state_sha, github_token, telegram_token, chat_id
        )
    )


if __name__ == "__main__":
    main()
