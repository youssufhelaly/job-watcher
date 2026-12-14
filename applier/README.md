# Local Bot (`applier/`)

Tesla's Akamai bot protection blocks GitHub Actions' datacenter IPs, so this small bot runs on your Mac and polls Tesla's careers API from your home network instead. New Tesla internships are posted to the same Discord channel as `check_jobs.py`, in the same card format (footer: **Direct ATS · Tesla (Mac)**).

- It checks `state/notified.json` and the channel's recent messages before posting, and GitHub Actions checks the channel too, so a job is posted once no matter which side finds it first.
- After a failed poll (e.g. HTTP 429 from Tesla) it waits twice as long before trying again, up to 120 minutes, and returns to the normal interval after the next success.
- Only one copy can run at a time: a second `bot` exits immediately with the PID of the one already running.

## Quick Start

### 1. Create the virtual environment (once)
```bash
cd /path/to/job-watcher
uv venv --python 3.13 applier/.venv
uv pip install --python applier/.venv/bin/python -r applier/requirements.txt
```

### 2. Configure `.env` (gitignored)
Copy `applier/.env.example` → `applier/.env` and paste the same `DISCORD_BOT_TOKEN` used in GitHub Actions.

> **Security note:** `job-watcher` is a public GitHub repo. `applier/.env` and `applier/state/` are `.gitignore`d. Never `git add -f` them.

### 3. Verify readiness
```bash
applier/.venv/bin/python -m applier check
```

### 4. Run the bot
```bash
applier/.venv/bin/python -m applier bot
```

Or in the background, logging to `applier/state/bot.log`:
```bash
nohup applier/.venv/bin/python -u -m applier bot > applier/state/bot.log 2>&1 &
```

To restart it, stop the running copy first (`kill "$(cat applier/state/bot.pid)"`); otherwise the new one exits because the old one still holds the lock.

`python -m applier tesla [--dry-run | --seed-only]` runs a single poll without starting the bot.
