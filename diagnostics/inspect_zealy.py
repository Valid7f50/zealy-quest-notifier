import base64
import json
import os
import re
from datetime import datetime, timezone

import requests
from playwright.sync_api import sync_playwright

DATA_REPO = "Valid7f50/zealy-notifier-data"
CAMPAIGNS_PATH = "campaigns.json"


def load_campaigns():
    token = os.environ["DATA_REPO_TOKEN"]
    response = requests.get(
        f"https://api.github.com/repos/{DATA_REPO}/contents/{CAMPAIGNS_PATH}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json()
    raw = base64.b64decode(payload["content"]).decode("utf-8")
    return json.loads(raw)["campaigns"]


def walk_for_quest_candidates(value, found):
    if isinstance(value, dict):
        keys = {str(k).lower() for k in value}
        has_id = any(k in keys for k in ("id", "_id", "questid", "quest_id"))
        has_title = any(k in keys for k in ("title", "name"))
        if has_id and has_title:
            found.append({
                "keys": sorted(str(k) for k in value.keys())[:80],
                "id": value.get("id") or value.get("_id") or value.get("questId") or value.get("quest_id"),
                "title": value.get("title") or value.get("name"),
                "relevant_fields": {
                    str(k): v for k, v in value.items()
                    if re.search(
                        r"date|time|lock|condition|url|slug|status|availability|schedule|unlock|require|prereq",
                        str(k),
                        re.IGNORECASE,
                    )
                },
            })
        for child in value.values():
            walk_for_quest_candidates(child, found)
    elif isinstance(value, list):
        for child in value:
            walk_for_quest_candidates(child, found)


def main():
    campaigns = [c for c in load_campaigns() if c.get("enabled", True)]
    report = {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "campaigns": [],
    }

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        for campaign in campaigns:
            entry = {
                "id": campaign["id"],
                "name": campaign["name"],
                "url": campaign["url"],
                "page_title": None,
                "final_url": None,
                "http_status": None,
                "quest_like_links": [],
                "json_responses": [],
                "errors": [],
            }
            page = browser.new_page()
            page.on("requestfailed", lambda request, e=entry: e["errors"].append(
                {"url": request.url[:300], "failure": request.failure}
            ))

            def inspect_response(response, e=entry):
                content_type = response.headers.get("content-type", "")
                if "json" not in content_type.lower():
                    return
                item = {"url": response.url[:500], "status": response.status, "content_type": content_type}
                try:
                    data = response.json()
                    candidates = []
                    walk_for_quest_candidates(data, candidates)
                    item["top_level_keys"] = list(data.keys())[:30] if isinstance(data, dict) else []
                    item["quest_candidates"] = candidates[:30]
                    item["candidate_count_sampled"] = len(candidates)
                    # Preserve full questboard payloads for building reliable ID-based detection.
                    if re.search(r"/questboard/v2|/quests(?:/|\?)", response.url, re.IGNORECASE):
                        item["response_data"] = data
                except Exception as exc:
                    item["parse_error"] = str(exc)[:160]
                e["json_responses"].append(item)

            page.on("response", inspect_response)
            try:
                response = page.goto(campaign["url"], wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(7000)
                entry["http_status"] = response.status if response else None
                entry["page_title"] = page.title()
                entry["final_url"] = page.url
                entry["quest_like_links"] = page.locator("a[href]").evaluate_all(
                    """els => els.map(a => ({text: (a.innerText || '').trim().slice(0, 120), href: a.href}))
                    .filter(x => /quest/i.test(x.href + ' ' + x.text)).slice(0, 50)"""
                )
            except Exception as exc:
                entry["errors"].append({"navigation_error": str(exc)[:500]})
            finally:
                page.close()
            report["campaigns"].append(entry)
            print(f"Inspected {campaign['name']}: HTTP {entry['http_status']}, "
                  f"{len(entry['json_responses'])} JSON responses")

        browser.close()

    os.makedirs("artifacts", exist_ok=True)
    with open("artifacts/zealy-diagnostic.json", "w", encoding="utf-8") as file:
        json.dump(report, file, indent=2, ensure_ascii=False)
    print("Diagnostic report saved to artifacts/zealy-diagnostic.json")


if __name__ == "__main__":
    main()
