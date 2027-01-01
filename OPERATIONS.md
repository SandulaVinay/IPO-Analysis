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
- **Data:** `python -m src.cli.website build` writes `state/site.json` and `state/symbols.json`. `website.yml` runs about every 30 minutes from 08:00 to 23:00 IST, after each scheduler run, and on a watchlist request. The time under the headline on the page is the real one. Each refresh reads open IPOs, bids, closing prices and filings from NSE and BSE. Grey-market prices still come from the scheduler, twice a day. To refresh now, run "Website data and watchlist" from the Actions tab. It never sends Telegram, email or WhatsApp messages.
- **IPO ratings:** `src/website/ipo_facts.py` takes the prospectus link from NSE or BSE, reads the PDF in memory (`prospectus.py`), and keeps the facts in `state/ipo_facts.json`. `rating.py` then gives seven scores out of 10 (finance, price, issue size and use of money, sector, demand, risks, listing day) and one suggestion. Each prospectus is read once. A build starts no new one after 4 minutes, and the next build goes on from there, so after a change of reader the page is complete after two or three refreshes. A prospectus that fails is tried again the next day. Raise `PARSER_VERSION` after changing what is read, so that every prospectus is read again. A rating needs the company's finances: when its figures do not agree with each other they are refused and the page says "No rating". Nobody has checked the figures, so every rating is indicative.
- **Two rules:** the website's suggestion uses the rating together with the grey market and the bids. The Telegram digest still uses only the grey market and the bids (`src/analysis/ipo_status.py`), so the two can differ.
- **Timer:** `refresh_timer.yml` is the clock, because GitHub starts its own schedules hours late here. Each run waits 29 minutes in the `refresh-timer` environment (Settings, Environments), starts a refresh, and starts the next wait. The wait uses no runner. Overnight it keeps ticking without refreshing. If it stops, the next website run starts it again. To stop it for good, disable "Website refresh timer" in the Actions tab. Do not delete the environment or its wait timer: the workflow then stops with an error.
- **Briefs:** `src/website/briefs.py` reads each important filing's PDF in memory and writes what happened, from whom, the value, and good, bad, neutral or unclear, with the reason. It uses fixed rules, no AI. Every brief is indicative. A filing is read once and its brief is kept in `state/site.json`. Raise `RULES_VERSION` after changing the rules, so that old briefs are written again.
- **News:** at most 3 press headlines per company. Share-price talk, stock tips, lists, repeats and stories the company already filed are left out.
- **Watchlist edits:** "Save on GitHub" on the page opens an issue titled `watchlist: +INFY -TCS`. The workflow applies it only when the repository owner wrote it, then replies and closes it. You can also open such an issue by hand. Search covers every active NSE and BSE company. A company only on BSE is requested by its six-digit code (`watchlist: +517286`), because some BSE symbols belong to another company on NSE. A company that trades on NSE but files only with BSE (MCX, for example) is matched by ISIN and watched on BSE.
- **BSE IPOs:** `src/ingestion/bse_ipos.py` reads the JSON feeds behind BSE's own public-issue pages. An issue on both exchanges is one record under NSE's symbol. An issue only on BSE's SME platform gets the symbol suffix `.BSE`. If the exchanges disagree on dates or price, the IPO shows WAIT.
- **Bids:** calls use the NSE figure, or the BSE figure for issues only on BSE. The page also shows BSE's total of both exchanges for main-board issues. The total does not feed the call.
- **If a source fails:** the page keeps the last good copy for that company and lists what was not refreshed at the bottom.

## 3. How to Replace Notification Providers

All notification channels implement the `NotificationProvider` interface (`src/notifications/provider.py`).
To swap in a custom provider (e.g. Telegram or Discord):
1. Subclass `NotificationProvider` in `src/notifications/`.
2. Implement `send_notification(self, recipient, subject, content)`.
3. Add the provider instance to `NotificationOrchestrator.providers` list.
