# RestoSync RPA — System Architecture

> Deep-dive technical architecture for the **Hybrid Multi-Portal Menu & Out-of-Stock Sync RPA Orchestrator** (`RestoSync-RPA`). For quick-start setup, demo video, and key metrics, see [`README.md`](./README.md).

---

## 1. Design Goals

- **Zero-Cost Local Execution (`₹0`):** Defaults to `DRY_RUN=true` with a deterministic offline English/Hinglish regex parser and two self-contained local mock portals — zero paid API keys and zero third-party ToS risk.
- **Hybrid API + UI Automation:** Uses official middleware-style async `httpx` API adapters (`urbanpiper`, `petpooja`) where APIs exist, reserves Playwright browser RPA strictly for web-only portals (`aggregator_rpa`, `storefront_rpa`), and performs atomic local filesystem syncs for the Voice AI Knowledge Base (`voice_kb`).
- **Enterprise Resilience (REFramework Pattern):** Strictly separates non-retryable business data errors (`BusinessRuleException`, **0 retries**) from transient technical failures (`SystemException`, up to **3 retries** with `2s / 4s / 8s` exponential backoff + full-page PNG screenshot forensics).
- **Idempotent & Auditable:** Every per-target job carries a 5-minute bucketed SHA-256 `idempotency_key` in WAL-mode SQLite (`rpa_jobs`) and exports to timestamped CSV reports.

---

## 2. High-Level 5-Stage Architecture

```mermaid
flowchart TB
    subgraph S1["1. Ingress Channels"]
        UI["1-Click Control Room<br/>(server.py :8000)"]
        CLI["Rich CLI Runner<br/>(trigger_bot.py)"]
        BOT["Robot Framework<br/>(tasks.robot)"]
        WH["Telegram / WhatsApp<br/>Webhooks"]
    end

    subgraph S2["2. Cognitive NLP Parser & Guardrails (rpa_engine/parser.py)"]
        LLM["Optional Gemini / OpenRouter LLM<br/>(when API key configured)"]
        REG["Offline English + Hinglish Regex<br/>(Rs.0 default fallback)"]
        PYD["Pydantic v2 MenuTask Validation<br/>(0 &lt; price &lt;= 10,000)"]
    end

    subgraph S3["3. Durable Queue & Idempotency (rpa_engine/queue_manager.py)"]
        KEY["SHA-256 Idempotency Key<br/>(5-minute time bucket)"]
        DB[("SQLite rpa_jobs<br/>(WAL mode)")]
    end

    subgraph S4["4. Parallel Hybrid Execution (asyncio.gather)"]
        UP["UrbanPiper API Adapter<br/>(DRY_RUN=true / Live HTTP)"]
        PP["Petpooja API Adapter<br/>(DRY_RUN=true / Live HTTP)"]
        AG["Aggregator RPA Worker<br/>Playwright -> :8001<br/>(Chaos Self-Healing)"]
        SF["Storefront RPA Worker<br/>Playwright -> :8002<br/>(Tabbed HTML Table)"]
        VK["Voice AI KB Sync<br/>Atomic JSON + MD Write"]
    end

    subgraph S5["5. REFramework Exceptions & Audit Outputs"]
        BRE["BusinessRuleException<br/>(0 retries -> BUSINESS_ERROR)"]
        SYE["SystemException<br/>(3 retries: 2s / 4s / 8s)"]
        PNG["PNG Screenshots<br/>artifacts/screenshots/"]
        CSV["Timestamped Audit CSV<br/>artifacts/audit_logs/"]
        KB["Voice AI Menu Files<br/>voice_agent_menu.{json,md}"]
    end

    UI --> LLM
    CLI --> LLM
    BOT --> CLI
    WH --> LLM
    LLM --> REG
    REG --> PYD
    PYD --> KEY
    KEY --> DB
    DB --> UP & PP & AG & SF & VK
    UP & PP & AG & SF & VK --> BRE & SYE
    SYE --> PNG
    VK --> KB
    BRE & SYE --> DB
    DB --> CSV
```

---

## 3. Execution & Self-Healing Workflow

```mermaid
flowchart TD
    A(["Manager Command<br/>(English or Hinglish)"]) --> B["Parse & Split Multi-Intent<br/>('aur', 'and', ',', ';', '&')"]
    B --> C{"Pydantic v2<br/>Valid?"}
    C -- "No (price <= 0)" --> V["Return VALIDATION_ERROR<br/>0 DB rows · 0 API/Browser calls"]
    C -- "Yes" --> D["Compute 5-min SHA-256<br/>Idempotency Key per Target"]
    D --> E{"Already in<br/>rpa_jobs?"}
    E -- "Yes (all targets)" --> DUP["Return DUPLICATE<br/>Skip redundant execution"]
    E -- "No (new jobs)" --> F["Enqueue PENDING Jobs<br/>Fan out via asyncio.gather"]

    F --> G{"Worker Outcome"}
    G -- "Verified OK" --> S["Mark SUCCESS<br/>Save external_ack_id"]
    G -- "BusinessRuleException<br/>(Missing SKU / HTTP 400)" --> BE["Mark BUSINESS_ERROR<br/>0 retries · Flag manager"]
    G -- "SystemException<br/>(Popup / Session / Timeout / 5xx)" --> H["Capture PNG Screenshot<br/>Auto-dismiss / Auto-relogin"]
    H --> I{"Attempts < 3?"}
    I -- "Yes" --> R["Set RETRYING<br/>Backoff: 2s -> 4s -> 8s"] --> G
    I -- "No" --> SE["Mark SYSTEM_ERROR<br/>Eligible for 1-Click Retry"]

    S & BE & SE --> J["Export Timestamped CSV Audit Log<br/>& Refresh Control Room Monitor"]
```

---

## 4. Component & Port Topology

| Component | File | Port / Mode | Responsibilities |
|---|---|---|---|
| **Control Room & API** | `server.py` | `:8000` (FastAPI) | Dark-mode dashboard, 15-dish matrix, inline price editor, 1-click OOS/Restore, live SQLite job monitor, screenshot lightbox, `Retry Failed`, CSV download, Telegram & WhatsApp webhooks |
| **Mock Aggregator SPA** | `mock_portals/aggregator_portal.py` | `:8001` (FastAPI) | Modern SPA merchant panel, HMAC cookie login (`admin`/`admin123`), search, OOS switches, confirm modal, `?chaos=true` injector (3s lag, promo popup, session expiry) |
| **Legacy Storefront Admin** | `mock_portals/storefront_admin.py` | `:8002` (FastAPI) | Retro HTML table admin with `Starters`/`Mains`/`Breads` tabs, checkboxes, price inputs, and single-submit `Save Changes` form |
| **Demo Launcher** | `start_demo.py` | Orchestrator | Boots ports `8000`, `8001`, and `8002` as subprocesses, polls `/health`, prints URLs, and shuts down cleanly on Ctrl+C |
| **NLP Parser** | `rpa_engine/parser.py` | Library | Optional Gemini/OpenRouter LLM parser via `httpx`, offline English/Hinglish regex fallback, Pydantic v2 `MenuTask` validation |
| **Queue Manager** | `rpa_engine/queue_manager.py` | SQLite (WAL) | Manages `rpa_jobs`, 5-minute SHA-256 idempotency deduplication, latest per-platform status lookups, and CSV exports |
| **Orchestrator** | `rpa_engine/orchestrator.py` | Async engine | Exports `process_manager_command(command_text, headed=False, chaos=False)` and `retry_failed_jobs(...)`, executes concurrently via `asyncio.gather` |
| **API Adapters** | `rpa_engine/workers/api_adapters.py` | Async `httpx` | UrbanPiper (Zomato/Swiggy) and Petpooja POS clients with `DRY_RUN=true` payload validation & simulated ack IDs |
| **Portal A Worker** | `rpa_engine/workers/aggregator_bot.py` | Playwright | Login, search filter, promo popup auto-dismiss, auto-relogin on session expiry, confirm modal, DOM verification, PNG screenshots |
| **Portal B Worker** | `rpa_engine/workers/storefront_bot.py` | Playwright | Category tab switching, checkbox/price edits, `Save Changes` submit, banner + reload verification, PNG screenshots |
| **Voice AI KB Sync** | `rpa_engine/workers/voice_kb_sync.py` | Atomic local I/O | Writes temp files and atomically replaces `artifacts/voice_agent_menu.json` and `.md` with UTC timestamps |
| **CLI & QA Runner** | `trigger_bot.py`, `tasks.robot` | CLI / Robot | Rich terminal output, `--headed`/`--chaos`/`--export-csv` flags, and Robot Framework regression suite |

---

## 5. Durable Queue Schema & Idempotency

```sql
CREATE TABLE IF NOT EXISTS rpa_jobs (
    job_id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE NOT NULL,
    platform_name TEXT NOT NULL,     -- 'urbanpiper' | 'petpooja' | 'aggregator_rpa' | 'storefront_rpa' | 'voice_kb'
    execution_mode TEXT NOT NULL,    -- 'API' | 'RPA' | 'LOCAL_SYNC'
    item_name TEXT NOT NULL,
    action TEXT NOT NULL,            -- 'MARK_OOS' | 'RESTORE' | 'UPDATE_PRICE'
    new_price REAL,
    status TEXT NOT NULL,            -- 'PENDING' | 'RETRYING' | 'SUCCESS' | 'BUSINESS_ERROR' | 'SYSTEM_ERROR'
    attempts INTEGER DEFAULT 0,
    error_type TEXT,
    error_message TEXT,
    external_ack_id TEXT,
    screenshot_path TEXT,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
```

### Idempotency Key Calculation
```text
bucket = floor(unix_timestamp / 300)   # 5-minute window
raw    = "{platform_name}|{normalized_item}|{ACTION}|{price_2dp}|{bucket}"
key    = SHA256(raw)
```
Enforced at the database layer via `UNIQUE NOT NULL` on `idempotency_key`. Duplicate commands inside the same 5-minute bucket resolve to `DUPLICATE` with zero worker invocations.

---

## 6. Exception Classification Matrix

| Class | `error_type` | Trigger Examples | Recovery Action | Retries |
|---|---|---|---|---|
| `BusinessRuleException` | `BUSINESS_ERROR` | Unknown dish SKU (e.g., `Sushi Platter`), ambiguous dish, HTTP `400`/`422` | Log exact reason to SQLite & CSV, flag immediately in Control Room | **0** |
| `SystemException` | `SYSTEM_ERROR` | Promo popup blocking clicks, session expiry redirect, DOM timeout, HTTP `429`/`5xx` | Auto-dismiss modal / re-authenticate, capture full-page PNG screenshot to `artifacts/screenshots/` | **3** (`2s`, `4s`, `8s`) |
| Pydantic `ValidationError` | `VALIDATION_ERROR` | `price <= 0`, `price > 10000`, missing price on `UPDATE_PRICE` | Reject in parser before enqueueing any DB row, API call, or browser | **0** |

---

## 7. Control Room UX Safeguards

- **Auto-clearing status banner:** Editing `#command-input` or clicking any quick-fill chip immediately hides the previous command's banner so a prior `VALIDATION_ERROR` or `DUPLICATE` never appears under a newly typed command.
- **Live `RUNNING` indicator:** Submitting any command immediately displays a blue `RUNNING` banner (with `Chaos Mode` / `Headed Browser` pills when active) until the orchestrator returns.
- **Single-source catalog:** All 3 services and all 5 workers load dish names, categories (`Starters`, `Mains`, `Breads`), default prices, `urbanpiper_ref_id`, and `petpooja_item_id` from `menu_catalog.json`.

---

## 8. Repository Layout

```text
RestoSync-RPA/
├── .env.example                 # DRY_RUN=true default & optional API/webhook keys
├── .gitignore                   # Excludes .env, SQLite DB, screenshots, CSVs, reports
├── menu_catalog.json            # 15 canonical Indian dishes + UrbanPiper/Petpooja SKUs
├── server.py                    # Port 8000: 1-Click Control Room & webhooks
├── start_demo.py                # Unified launcher for ports 8000, 8001, 8002
├── trigger_bot.py               # Rich CLI runner (--headed, --chaos, --export-csv)
├── tasks.robot                  # Robot Framework verification suite
├── architecture.md              # This technical architecture guide
├── demo.mp4                     # Captioned 55-second Dinner Rush Torture Test video
├── README.md                    # Overview, Important Numbers, setup & 7 test cases
├── requirements.txt             # Python dependencies (zero extra build tools)
├── mock_portals/
│   ├── aggregator_portal.py     # Port 8001: Modern SPA + Chaos Mode
│   └── storefront_admin.py      # Port 8002: Legacy tabbed HTML table admin
└── rpa_engine/
    ├── __init__.py              # Frozen constants, ports, env helpers
    ├── exceptions.py            # BusinessRuleException vs SystemException
    ├── queue_manager.py         # SQLite WAL queue, idempotency, CSV audit export
    ├── parser.py                # LLM + offline Hinglish regex + Pydantic v2
    ├── orchestrator.py          # Parallel asyncio.gather runner & retry engine
    └── workers/
        ├── api_adapters.py      # UrbanPiper & Petpooja async httpx adapters
        ├── aggregator_bot.py    # Playwright worker for Portal A (:8001)
        ├── storefront_bot.py    # Playwright worker for Portal B (:8002)
        └── voice_kb_sync.py     # Atomic JSON & Markdown Voice AI KB writer
```
