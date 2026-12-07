# Local Auto-Fill Assistant (`applier/`)

Adds a green **⚡ Auto-Fill** button next to **Apply** on every supported Discord job card (**Greenhouse**, **Ashby**, and **Lever**).

When you click **⚡ Auto-Fill** in Discord:
1. Your local listener receives the click directly over the Discord Gateway (no server to host, no public endpoint, no privileged intents).
2. Chrome opens on your Mac to the application form, uploads your `Resume.pdf`, fills all standard + dropdown + education + EEO + work-authorization fields, and highlights anything needing your attention (essays, CAPTCHAs, ambiguous questions) with a floating **Review & Submit** HUD.
3. **Auto-Fill NEVER clicks Submit** — you review and click Submit yourself. Once the confirmation page loads, it logs the application to `applier/state/applied.jsonl` and automatically reacts ✅ on the Discord card.
4. For older cards posted before the button existed: **right-click any card in Discord → Apps → `⚡ Auto-Fill Job`**.

## Quick Start

### 1. Create the virtual environment (once)
```bash
cd /path/to/job-watcher
uv venv --python 3.13 applier/.venv
uv pip install --python applier/.venv/bin/python -r applier/requirements.txt
```

### 2. Configure your local profile & `.env` (both gitignored)
- Edit `applier/profile.yaml` (copy from `applier/profile.example.yaml`) — set your `phone` and `work_authorization` (`canada` & `usa`).
- Copy `applier/.env.example` → `applier/.env` and paste the same `DISCORD_BOT_TOKEN` used in GitHub Actions (plus optionally `ALLOWED_DISCORD_USER_IDS`).

> **Security note:** `job-watcher` is a public GitHub repo. `applier/.env`, `applier/profile.yaml`, `applier/*.pdf`, `applier/state/`, `applier/browser_profile/`, and `applier/.venv/` are all strictly `.gitignore`d. Never `git add -f` them.

### 3. Verify readiness
```bash
applier/.venv/bin/python -m applier check
```

### 4. Test on a single URL (no Discord needed)
```bash
applier/.venv/bin/python -m applier fill "https://jobs.ashbyhq.com/..." --company "Company" --location "San Francisco, CA"
```

### 5. Run the Discord button listener
```bash
applier/.venv/bin/python -m applier bot
```

Leave it running while reviewing `#jobs` or `#shortlist` — or optionally run it automatically at macOS login using a LaunchAgent (`~/Library/LaunchAgents/com.jobwatcher.applier.plist`).
