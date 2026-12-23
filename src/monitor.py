import asyncio
import base64
import html
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from urllib.parse import urlparse

import requests
from playwright.async_api import async_playwright

DATA_REPO = "Valid7f50/zealy-notifier-data"
CAMPAIGNS_PATH = "campaigns.json"
STATE_PATH = "state.json"
GITHUB_API = "https://api.github.com"
TELEGRAM_API = "https://api.telegram.org"
REMINDER_MINUTES = 11
LAGOS = ZoneInfo("Africa/Lagos")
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


async def fetch_questboard(browser, campaign, semaphore):
    """Fetch one questboard and retain useful browser/network diagnostics on failure."""
    slug = campaign["id"]
    expected = f"/communities/{slug}/questboard/v2"

    def is_questboard_response(response):
        return expected in response.url and "api-v1.zealy.io" in response.url

    def safe_url(value):
        parsed = urlparse(value)
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

    async with semaphore:
        page = await browser.new_page()
        diagnostics = {
            "api_requests": [],
            "api_responses": [],
            "api_failures": [],
            "page_errors": [],
            "navigation": None,
        }

        def on_request(request):
            if expected in request.url and "api-v1.zealy.io" in request.url:
                diagnostics["api_requests"].append(
                    f"{request.method} {safe_url(request.url)}"
                )

        def on_response(response):
            if expected in response.url and "api-v1.zealy.io" in response.url:
                diagnostics["api_responses"].append(
                    f"HTTP {response.status} {response.status_text} {safe_url(response.url)}"
                )

        def on_request_failed(request):
            if expected in request.url and "api-v1.zealy.io" in request.url:
                diagnostics["api_failures"].append(
                    f"{request.method} {safe_url(request.url)}: "
                    f"{request.failure or 'request failed'}"
                )

        def on_page_error(error):
            diagnostics["page_errors"].append(str(error))

        page.on("request", on_request)
        page.on("response", on_response)
        page.on("requestfailed", on_request_failed)
        page.on("pageerror", on_page_error)

        def diagnostic_summary():
            navigation = diagnostics["navigation"] or "not completed"
            requests = diagnostics["api_requests"][-5:] or ["none observed"]
            responses = diagnostics["api_responses"][-5:] or ["none observed"]
            failures = diagnostics["api_failures"][-3:] or ["none"]
            page_errors = diagnostics["page_errors"][-3:] or ["none"]
            return (
                f"Diagnostics for {slug}: navigation={navigation}; "
                f"questboard API requests={requests}; "
                f"questboard API responses={responses}; "
                f"request failures={failures}; page errors={page_errors}; "
                f"final page URL={safe_url(page.url) if page.url else 'blank'}"
            )

        try:
            try:
                async with page.expect_response(is_questboard_response, timeout=60000) as response_info:
                    response = await page.goto(
                        campaign["url"],
                        wait_until="domcontentloaded",
                        timeout=60000,
                    )
                    if response is None:
                        diagnostics["navigation"] = "no main-document response"
                        raise RuntimeError("Questboard page navigation returned no response")
                    diagnostics["navigation"] = (
                        f"HTTP {response.status} {response.status_text} "
                        f"{safe_url(response.url)}"
                    )
                    if response.status >= 400:
                        raise RuntimeError(
                            f"Questboard page returned HTTP {response.status}"
                        )

                api_response = await response_info.value
                if api_response.status >= 400:
                    raise RuntimeError(
                        f"Zealy questboard API returned HTTP {api_response.status} "
                        f"{api_response.status_text} for {slug}"
                    )
                categories = await api_response.json()
            except Exception as exc:
                raise RuntimeError(f"{exc}. {diagnostic_summary()}") from exc

            if not isinstance(categories, list):
                raise RuntimeError(
                    f"Questboard response for {slug} was not a category list. "
                    f"{diagnostic_summary()}"
                )

            actual_count = sum(len(category.get("quests", [])) for category in categories)
            expected_count = sum(
                int(category.get("totalQuestCount", len(category.get("quests", []))))
                for category in categories
            )
            if actual_count != expected_count:
                raise RuntimeError(
                    f"Incomplete questboard for {slug}: received {actual_count} "
                    f"of {expected_count} quests. {diagnostic_summary()}"
                )
            return categories
        finally:
            await page.close()


async def fetch_all_questboards(campaigns):
    """Fetch projects concurrently while sharing one Chromium browser."""
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        semaphore = asyncio.Semaphore(4)
        try:
            results = await asyncio.gather(
                *(fetch_questboard(browser, campaign, semaphore) for campaign in campaigns),
                return_exceptions=True,
            )
        finally:
            await browser.close()
    return results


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


def detected_at_label(now):
    """Format the detection timestamp in Nigeria time (WAT), including seconds."""
    return now.astimezone(LAGOS).strftime("%d %b %Y, %I:%M:%S %p WAT")


def build_message(kind, campaign, quest, unlock_at=None, detected_at=None):
    name = html.escape(quest["name"])
    community = html.escape(campaign["name"])
    category = html.escape(quest["category_title"])
    link = html.escape(quest_link(campaign["id"], quest), quote=True)
    reward = reward_label(quest)
    reward_line = f"\n<b>Reward:</b> {html.escape(reward)}" if reward else ""
    detected_at = detected_at or datetime.now(timezone.utc)
    detected_line = f"\n<b>Detected:</b> {html.escape(detected_at_label(detected_at))}"

    if kind == "new":
        heading = f"<b>{community} | V2 | 🆕 New quest</b>"
    elif kind == "reminder":
        heading = f"<b>{community} | V2 | ⏳ Task unlocking soon</b>"
        reward_line += "\n<b>Expected:</b> Unlocking soon"
    else:
        heading = f"<b>{community} | V2 | 🔓 Quest is now available</b>"

    return (
        f"{heading}\n"
        f"<b>Quest:</b> {name}\n"
        f"<b>Category:</b> {category}"
        f"{reward_line}"
        f"{detected_line}\n"
        f'<a href="{link}">Open exact quest</a>'
    )


def build_project_added_message(campaign):
    name = html.escape(campaign["name"])
    link = html.escape(campaign["url"], quote=True)
    return (
        f"🆕 <b>{name} | V2 | Project added to monitoring</b>\n"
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
                    token, chat_id, build_message("new", campaign, quest, detected_at=now),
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
                token, chat_id, build_message("reminder", campaign, quest, unlock_at, detected_at=now),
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
                    token, chat_id, build_message("unlocked", campaign, quest, detected_at=now),
                    notification_errors, f"{campaign['name']} / {quest['name']} (unlocked)",
                ):
                    record["unlock_notified"] = True
                    sent_count += 1

        next_quests[quest_id] = record

    campaign_state["initialized"] = True
    campaign_state["quests"] = next_quests
    campaign_state["last_successful_scan"] = now.isoformat()
    return sent_count


def reconcile_monitored_projects(state, campaigns):
    """Forget removed projects while preserving tracking for still-enabled projects."""
    if "monitored_projects" not in state:
        # Existing installations migrate quietly: previously known campaigns
        # are treated as already announced.
        state["monitored_projects"] = list(state.get("campaigns", {}).keys())

    configured_projects = {campaign["id"] for campaign in campaigns}
    tracked_projects = set(state["monitored_projects"]) & configured_projects
    state["monitored_projects"] = sorted(tracked_projects)
    return tracked_projects


def main():
    github_token = os.environ["DATA_REPO_TOKEN"]
    telegram_token = os.environ["BOT_TOKEN"]
    chat_id = os.environ["CHAT_ID"]

    config, _ = read_private_file(github_token, CAMPAIGNS_PATH)
    state, state_sha = read_private_file(github_token, STATE_PATH)
    state.setdefault("schema_version", 2)
    state.setdefault("campaigns", {})

    campaigns = [item for item in config.get("campaigns", []) if item.get("enabled", True)]
    # Reconcile tracking against the enabled config. Projects removed from
    # campaigns.json are forgotten here, so adding them again triggers an alert.
    tracked_projects = reconcile_monitored_projects(state, campaigns)
    now = datetime.now(timezone.utc)
    errors = []
    notification_errors = []
    total_sent = 0

    # Announce newly configured projects immediately. Their first scan may
    # fail independently, but that must not suppress the project-added alert.
    for campaign in campaigns:
        slug = campaign["id"]
        if slug not in tracked_projects:
            if try_send(
                telegram_token, chat_id, build_project_added_message(campaign),
                notification_errors, f"{campaign['name']} (project added)",
            ):
                tracked_projects.add(slug)
                state["monitored_projects"] = sorted(tracked_projects)
                total_sent += 1

    # Fetch all questboards concurrently, then process their results in config
    # order so state updates and Telegram notifications remain deterministic.
    fetch_results = asyncio.run(fetch_all_questboards(campaigns))
    for campaign, fetch_result in zip(campaigns, fetch_results):
        slug = campaign["id"]
        try:
            if isinstance(fetch_result, Exception):
                raise fetch_result
            categories = fetch_result
            current_quests = flatten_quests(categories)
            campaign_state = state["campaigns"].setdefault(slug, {})
            sent = process_campaign(
                campaign, current_quests, campaign_state,
                telegram_token, chat_id, now, notification_errors,
            )
            total_sent += sent

            print(
                f"Monitored {campaign['name']}: {len(current_quests)} quests, "
                f"{sent} notifications sent"
            )
        except Exception as exc:
            errors.append(f"{campaign.get('name', slug)}: {exc}")
            print(f"ERROR monitoring {slug}: {exc}")

    # Save successful campaign progress even if another campaign failed.
    write_private_file(github_token, STATE_PATH, state, state_sha)
    print(f"Monitoring complete. Notifications sent: {total_sent}")

    if errors or notification_errors:
        if errors:
            print("Some campaigns failed:")
            for error in errors:
                print(f"- {error}")
        if notification_errors:
            print("Some notifications failed and will be retried:")
            for error in notification_errors:
                print(f"- {error}")
        sys.exit(1)


if __name__ == "__main__":
    main()
