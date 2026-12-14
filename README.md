# bili-pet-whale

[![Tests & Offline QA](https://github.com/JosephCross167/bili-pet-whale/actions/workflows/test.yml/badge.svg)](https://github.com/JosephCross167/bili-pet-whale/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

English | [简体中文](README.zh-CN.md)

A stateful, daemonized Bilibili autonomous agent with deterministic safety guardrails, Playwright DOM automation, and lightweight long-term memory (Python + DeepSeek/OpenAI-compatible LLM).

Rather than acting as a bulk growth-hacking or auto-task script, `bili-pet-whale` runs as a persistent single-account agent that maintains its own state across restarts—mood, taste profiles, daily/hourly quotas, seen-video windows, and episodic diary logs. The bundled [`persona.md`](persona.md) is just an example persona card; character voice, preferences, and behavioral thresholds are fully configurable.

---

## Key Capabilities

- **Decoupled Cognition & Execution**: Separates platform protocol, rate limits, and hard guardrails (`bili/`) from LLM reasoning, scoring, and persona rendering (`brain/`). Every irreversible write passes allowlist, quota, and explicit `confirm=True` checks.
- **Hybrid HTTP + Playwright DOM Layer**: Uses lightweight HTTP requests with a custom WBI signer (`bili/wbi.py`) for read endpoints, while routing operations affected by API shadow-hiding or verification gates (top-level comments, real `@` mention nodes, coin gifting, comment deletion, optional image dynamics) through system Microsoft Edge via Playwright—with video playback downgraded to 360P to save bandwidth.
- **Independent Pacing, Personality & Long-Term Memory**: Decouples main recommendation cycles, commenting intervals, sub-reply polling, `@` notification handling, and feed seeding (`bili/seed.py`) with randomized jitter. Includes zero-dependency 2-gram memory recall (`bili/recall.py`), bounded non-instant reply pacing (`bili/quiet.py`), stateful personality cues (`bili/personality.py`: 48h episodic notes, circadian rhythm, short-term tag obsessions, share feedback loop, reunion reaction), and direction-rotated daily diary posts (`bili/diary.py`).
- **Self-Healing Daemon & Observability**: Includes a `faulthandler`-backed hang detector that dumps stack traces before exit, `watchdog.py` / `supervisor.py` auto-restart wrappers, noon/night email slot deduplication, offline/scenario QA harnesses, and a single-command diagnostic script (`scripts/selfcheck.py`).

---

## Architecture

```text
runner.py (Orchestrator / Daemon Loop / Hang Watchdog / Report & Mail Slots)
├── bili/                     # Platform I/O, guardrails, and persistent state
│   ├── client.py / wbi.py    # HTTP session, pacing, WBI signing, 412/-352/-799 detection
│   ├── guard.py / quota.py   # Two-tier budgets + hard limits, hourly caps, circuit breaker, pause
│   ├── actions.py            # Single write gateway (allowlist + CSRF + confirm=True)
│   ├── comment_dom.py / reply_dom.py / coin_dom.py / dyn_dom.py / watch_video.py
│   │                         # Edge Playwright DOM automation (comments, sub-replies, coins, 360P watch)
│   ├── dm.py / commands.py / mentions.py / at_mentions.py / replies.py
│   │                         # DM & @ command routing, 12h dedupe, batch @ confirmation drafts
│   ├── diary.py / recall.py / quiet.py / personality.py / mood.py / taste.py / seed.py
│   │                         # Diary logs, 2-gram recall, quiet outbox, personality state, mood decay, taste profiles
│   └── watchdog.py / supervisor.py
│                             # Task Scheduler watchdog & non-admin process supervisor
└── brain/                    # Stateless reasoning & text generation (no direct network I/O)
    ├── select.py / score.py / profile.py
    │                         # Rule coarse filter → LLM fine filter → 0-20 scoring → taste classification
    ├── intent.py / commands.py / attitude.py
    │                         # Intent parsing, command schema validation, mood-based accept/bargain/refuse
    └── comment.py / speak.py # Anti-template comment drafting & persona-driven responses
```

---

## Safety Boundaries (Code-Level Invariants)

These constraints are enforced in `bili/actions.py`, `bili/guard.py`, and `bili/commands.py` and cannot be bypassed via prompt edits:

1. **Single-Admin Control Plane**: DM handling, command execution, message relay, and scheduled reports are strictly scoped to `admin_uid`. Stranger `@` replies are capped by per-day/per-user limits and question-only filters.
2. **Two-Tier Quotas & Hourly Caps**: Autonomous actions draw from `[guard.daily_budget]`; admin-requested commands may bypass daily budgets but are always capped by `[guard.hard_limits]` and `[guard.hourly]`.
3. **Circuit Breaker & Pause Gate**: Any `HTTP 412` or `-352` risk-control response trips the breaker and halts all write operations for the day. Pausing immediately suspends proactive speech and stranger interactions.
4. **Injection & Anti-Spam Guards**: Message relays require verbatim presence in the source text or quotes and reject URLs. Batch `@` commands require explicit confirmation of a parsed preview draft, deduplicate `(bvid, uid)` pairs for 12 hours, and expire after 24 hours.
5. **Secret Isolation**: `secrets.toml` is loaded exclusively by `bili/config.py`, and `bili/logs.py` redacts cookies, tokens, and API keys from log streams.

---

## Quick Start

### Prerequisites
- Windows 10/11 (scheduled task and supervisor scripts target Windows)
- Python 3.11+ and Microsoft Edge
- Bilibili account cookies (via QR login) and a DeepSeek (or OpenAI-compatible) API key

### Setup

```powershell
# 1. Create a virtual environment and install dependencies (reuses system Edge)
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
.\.venv\Scripts\playwright.exe install msedge

# 2. Configure credentials (secrets.toml is gitignored)
copy secrets.example.toml secrets.toml
notepad secrets.toml

# 3. Authenticate via QR code and verify login state
.\.venv\Scripts\python.exe -m bili.auth login
.\.venv\Scripts\python.exe -m bili.auth check

# 4. Build your taste profile from Bilibili favorites (saved under state/)
.\.venv\Scripts\python.exe scripts\build_taste.py

# 5. Dry-run a full cycle (no DMs or comments sent; writes daily report)
.\.venv\Scripts\python.exe runner.py --force --no-say

# 6. Start the persistent daemon
.\.venv\Scripts\python.exe runner.py --daemon
```

### Customization

| Target | Purpose |
|---|---|
| [`persona.md`](persona.md) & [`scenarios.md`](scenarios.md) | System persona card and sample dialogue scenarios |
| [`config.toml`](config.toml) | Budgets, probabilities, intervals, and scoring thresholds |
| `state/self_taste.json` | Optional tag-weight map (`{"tokens": {"tag": weight}}`) for autonomous interests |

> Prefer AI-assisted setup? Copy the prompt in [`PROMPT.md`](PROMPT.md) (Chinese) to your coding agent. Day-to-day commands are documented in [`使用手册.md`](使用手册.md) (Chinese).

---

## Daemon & Operations

```powershell
# Option A (Admin): Register boot startup + 10-minute Watchdog scheduled tasks
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install-task.ps1

# Option B (Non-Admin): Create a shortcut (.lnk) to scripts\start-supervisor.vbs in shell:startup
# (Do not copy the .vbs file itself, as it resolves the project root relative to its own path.)
# Gracefully stop the running daemon:
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\stop-daemon.ps1

# Tail UTF-8 logs / run full read-only diagnostics:
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\tail-log.ps1
.\.venv\Scripts\python.exe scripts\selfcheck.py
```

---

## Testing & QA

The core unit tests and offline QA harnesses run in isolated temporary directories without requiring `secrets.toml` or network access, and are verified on both Ubuntu and Windows via GitHub Actions:

```powershell
# Unit tests (46 cases)
.\.venv\Scripts\python.exe -m unittest discover -s tests -v

# Offline boundary QA (33 checks) and compound guardrail/scenario QA (12 checks)
.\.venv\Scripts\python.exe scripts\qa_offline.py
.\.venv\Scripts\python.exe scripts\qa_scenarios.py

# (Optional) Live read-only API probe ([BVID] optional) & end-to-end write QA (requires target BVID)
.\.venv\Scripts\python.exe scripts\qa_online.py [BVID]
.\.venv\Scripts\python.exe scripts\qa_write.py <BVID>
```

---

## Known Platform Limitations

- **Shadow-Hidden Comments**: Bilibili frequently shadow-hides initial top-level comments on newer accounts despite returning `code: 0`; `bili/watch.py` re-checks visibility and flags hidden entries in the daily report.
- **Indexing Delay & DOM Deletion**: Freshly posted comments take minutes to index; sub-replies try the API first and fall back to DOM without spawning top-level spam, while top-level deletion runs through the browser DOM.
- **Coin Verification Gates**: Direct API coin requests commonly return `-401` captcha challenges (`ga_data`), so coin gifting defaults to browser automation (`bili/coin_dom.py`).

## License

[MIT](LICENSE)
