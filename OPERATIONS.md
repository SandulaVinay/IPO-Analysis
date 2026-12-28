# Operations, Deployment & Runbook (`OPERATIONS.md`)

This runbook explains how to configure, run, operate, and monitor the Indian IPO Intelligence System.

---

## 1. Quick Start (Local Execution)

### Activate Virtual Environment
```powershell
.venv\Scripts\activate
```

### Run CLI Commands
```powershell
# 1. Run IPO Discovery
python -m src.cli.main discover

# 2. List all tracked IPOs
python -m src.cli.main list

# 3. Run Full Forensic Analysis
python -m src.cli.main analyze HEXAGON_TECH --format full

# 4. View WhatsApp Copy Mode
python -m src.cli.main analyze HEXAGON_TECH --format copy

# 5. Trigger T-2 Alert Dispatch
python -m src.cli.main notify HEXAGON_TECH

# 6. Check Subsystems Health
python -m src.cli.main health
```

### Start Web Dashboard Server
```powershell
python -m src.cli.main serve --port 8000
```
*Access interactive dark-mode dashboard at `http://localhost:8000`.*

---

## 2. GitHub Actions Scheduled Automation (Zero-Cost)

Create `.github/workflows/ipo_scheduler.yml`:
```yaml
name: IPO Discovery & Alert Dispatch

on:
  schedule:
    - cron: '17 2 * * *'  # 07:47 IST daily, before market pre-open
    - cron: '47 10 * * *' # 16:17 IST daily, after market close
  workflow_dispatch:

jobs:
  run-pipeline:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: '3.12'
      - name: Install dependencies
        run: |
          pip install -r requirements.txt
      - name: Run Discovery & Notifications
        run: |
          python -m src.cli.main discover
          python -m src.cli.main health
```

---

## Website and Watchlist

- **Page:** `index.html` and `site/`, served by GitHub Pages from `main`. It has no server and holds no token.
- **Data:** `python -m src.cli.website build` writes `state/site.json` and `state/symbols.json`. `website.yml` runs it every 2 hours from 08:53 to 20:53 IST, after each scheduler run, and on a watchlist request. It never sends Telegram, email or WhatsApp messages.
- **Watchlist edits:** "Save on GitHub" on the page opens an issue titled `watchlist: +INFY -TCS`. The workflow applies it only when the repository owner wrote it, then replies and closes it. You can also open such an issue by hand. Search covers NSE symbols. A company that trades on NSE but files only with BSE (MCX, for example) is matched by ISIN and watched on BSE. Companies not on NSE at all are added by editing `state/watchlist.json` on the `state` branch.
- **If a source fails:** the page keeps the last good copy for that company and lists what was not refreshed at the bottom.

## 3. How to Replace Notification Providers

All notification channels implement the `NotificationProvider` interface (`src/notifications/provider.py`).
To swap in a custom provider (e.g. Telegram or Discord):
1. Subclass `NotificationProvider` in `src/notifications/`.
2. Implement `send_notification(self, recipient, subject, content)`.
3. Add the provider instance to `NotificationOrchestrator.providers` list.
