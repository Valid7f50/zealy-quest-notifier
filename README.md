# Zealy Quest Notifier V2

A Python-based Zealy campaign monitor that runs on GitHub Actions and sends Telegram notifications for new quests, unlocks, and timed openings.

## Repositories

- **Public application repository:** source code and GitHub Actions workflows.
- **Private data repository:** campaign configuration and notification state.

The application reads the private repository using a fine-grained GitHub token stored in Actions Secrets.

## Notification rules

- A newly created quest gets one notification with its direct quest link.
- A quest locked by a date condition gets one reminder 11 minutes before its scheduled opening.
- A quest locked by a prerequisite, level, or role gets a notification when it becomes available.
- If a timed quest has already received its 11-minute reminder, its later unlock does not generate a second notification.
- The first successful scan establishes a quiet baseline so existing quests do not flood the Telegram group.

## Monitoring

The monitor checks enabled campaigns every five minutes using the public Zealy questboard response. It uses stable quest IDs to track changes and prevent duplicate notifications.

GitHub scheduled workflows can be delayed by platform load. The 11-minute reminder window is designed to give the five-minute polling schedule more than one opportunity to detect an upcoming opening, but delivery cannot be guaranteed to the exact minute.

## Required Actions secrets

Configure these under **Settings → Secrets and variables → Actions** in this public repository:

| Secret | Purpose |
|---|---|
| `BOT_TOKEN` | Telegram bot token |
| `CHAT_ID` | Telegram destination chat ID |
| `DATA_REPO_TOKEN` | Fine-grained GitHub token with Contents read/write access only to the private data repository |

Never commit these values or print them in workflow logs.

## Workflows

- **Zealy Diagnostics:** manually inspects the public questboard responses.
- **Zealy Quest Monitor:** runs every five minutes and can also be started manually.

Both workflows use Ubuntu 24.04 GitHub-hosted runners.

## Security

- Campaign configuration and notification history stay in the private data repository.
- Credentials stay in GitHub Actions Secrets.
- The workflow requests only read access to its own public repository.
- The private data token is scoped to the private data repository.
