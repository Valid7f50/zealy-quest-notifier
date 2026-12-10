# Zealy Quest Notifier

A Python-based Zealy campaign monitor that runs on GitHub Actions and sends Telegram notifications when new quests are detected.

## Architecture

This project uses two repositories:

- **Public application repository:** source code and GitHub Actions workflow.
- **Private data repository:** campaign configuration and quest-tracking state.

The workflow will access the private data repository using a narrowly scoped GitHub token stored as a secret in the public repository.

## Planned features

- Monitor multiple Zealy campaign questboards.
- Detect newly published quests.
- Prefer stable quest identifiers for duplicate prevention.
- Send notifications to Telegram.
- Persist tracking state between workflow runs.
- Support scheduled and manual runs.

## Required Actions secrets

Configure these under **Settings → Secrets and variables → Actions** in the public application repository:

| Secret | Purpose |
|---|---|
| `BOT_TOKEN` | Telegram bot token |
| `CHAT_ID` | Telegram destination chat ID |
| `DATA_REPO_TOKEN` | Fine-grained GitHub token with access only to the private data repository, including Contents read/write |

Never commit these values or print them in workflow logs.

## Cost and scheduling

The project is designed for standard GitHub-hosted Ubuntu runners and free Telegram bot messaging. No paid hosting or larger runners are required. Scheduled GitHub Actions runs can be delayed during platform load, so the schedule is not a real-time guarantee.

## Security notes

- Keep campaign configuration and tracking history in the private data repository.
- Keep credentials in GitHub Actions Secrets.
- Grant the workflow only the permissions it needs.
- Do not add pull-request workflows that expose secrets to untrusted contributions.
