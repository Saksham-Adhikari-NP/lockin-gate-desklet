# LOCK IN — GATE CS 2028 Desklet + Rival Tracker

A lightweight, distraction-free desktop widget (**desklet**) + floating always-on-top **Heads-Up Timer (HUD)** for GATE CS 2028 preparation, built to track **hours studied** and **syllabus coverage** head-to-head with a friend (while doing PYQs on [gatetech.in](https://www.gatetech.in/gate/pyq)).

## Rules Baked In
- **Daily target:** `3 hours` (`180 min`)
- **Daily hard cap:** `4 hours` (`240 min`) — keeps the competition honest and anti-burnout
- **Earned green day:** `1 full hour` (`60 min`) minimum
- **Daily ritual:** `Open gatetech.in PYQs` *(tracked on GateTech, 0 min logged here)* → `15 min Recall` → `5 min Break` *(live amber HUD countdown, never counted as study time)* → `Lectures`
- **Privacy-first Rival Sync:** Shares only your display name, live studying status, today/weekly hours, 14-day green days, and syllabus coverage (`✓` / `★` verified). Your private recall/obstacle ratings stay 100% local in SQLite.

---

## Quick Start (Zero Effort)

Download this repo (**Code → Download ZIP**, then unzip) or `git clone`:

### Windows 10 / 11
1. Double-click **`START-WINDOWS.bat`** *(auto-installs Python via `winget` if missing, zero `pip` packages needed)*.
2. Enter **your Name** and your friend's **Room Code** (or click **New** to generate one and send it to your friend).
3. *(Optional)* Double-click **`ADD-TO-WINDOWS-STARTUP.bat`** so the desklet starts automatically on boot.

### Linux (Mint Cinnamon / Ubuntu / GNOME / KDE / Arch / Fedora)
```bash
chmod +x install.sh && ./install.sh
```
- On **Linux Mint Cinnamon**, this automatically installs the **native transparent wallpaper desklet** + Cairo floating HUD + autostart.
- On other Linux desktops, it installs the native desktop widget + floating HUD + autostart.

### macOS
1. Double-click **`START-MAC.command`** *(or run `python3 lockin_desktop.py` in Terminal)*.
2. Enter **your Name** and the shared **Room Code**.

---

## Controls at a Glance
- **Rival Card (always visible on the desklet)** — Shows live studying status, You vs Friend today/weekly race bars, syllabus covered count, 14-day green days, and which specific topics your friend is ahead on at first glance. Click anywhere on it (or **`VS`**) for the full Scoreboard & Syllabus Diff.
- **`HUD`** (top bar) — Pin/hide the compact always-on-top floating timer pill (auto-shows whenever a study session or 5-min break is running, with your active **subtopic right alongside the timer**).
- **`RATE`** — Requires **Questions Attempted** & **Correct Unaided** alongside recall/solving ratings (enter `0 / 0` only for pure lectures with no questions).
- **`PYQ ↗`** — Opens `gatetech.in/gate/pyq` directly without starting a widget timer.
- **`PLAN`** — Adjust today's time budget (`30m` / `60m` / `3h Normal` / `4h Max` / `Off`), view overdue reviews, or skip a topic for today.
- **`□ Done` / Syllabus** — Tick covered syllabus topics (synced automatically to your friend's Rival Card & Syllabus Diff!).

## Updating Later (keeps your study history)
- **Git clone:** Run **`UPDATE-WINDOWS.bat`** (Windows) or **`./update.sh`** (Linux) — your local `data/` folder is gitignored and untouched.
- **ZIP download:** Download the latest ZIP and replace the `.py` / `.js` files while keeping your existing **`data/`** folder.
