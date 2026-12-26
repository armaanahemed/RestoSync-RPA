# RestoSync RPA

**Hybrid Multi-Portal Menu & Out-of-Stock Sync RPA Orchestrator**

> **Demo Video:** Watch the captioned 55-second "Dinner Rush Torture Test" in [`demo.mp4`](./demo.mp4) (multi-intent Hinglish sync, 5-min idempotency block, Pydantic v2 invalid-price guardrail, Chaos Mode self-healing, live SQLite audit monitor, and CSV export).
>
> **Architecture Deep-Dive:** See [`architecture.md`](./architecture.md) for the full 5-stage system design, SQLite schema, idempotency formula, exception matrix, and repository layout.

A **₹0 local-execution** (`DRY_RUN=true`) hybrid automation system that propagates restaurant menu availability and price updates from a single English/Hinglish manager command across **5 synchronized targets**:

1. **UrbanPiper API** (`urbanpiper` - simulated Zomato/Swiggy Atlas API in dry-run)
2. **Petpooja API** (`petpooja` - simulated POS stock/price API in dry-run)
3. **Mock Aggregator Portal** (`aggregator_rpa` - Playwright RPA on port `8001` with login gate, confirm modal, and Chaos Mode)
4. **Legacy Storefront Admin** (`storefront_rpa` - Playwright RPA on port `8002` with tabbed HTML table and bulk Save)
5. **Voice AI Knowledge Base** (`voice_kb` - atomic overwrite of `artifacts/voice_agent_menu.json` and `.md`)

Inspired by UiPath REFramework enterprise patterns, the orchestrator enforces strict separation between **BusinessRuleException (0 retries)** and **SystemException (up to 3 retries with 2s/4s/8s exponential backoff)**, **5-minute SHA-256 idempotency deduplication**, **screenshot evidence capture**, and **CSV audit log exports**.

---

## Important Numbers

Real, measured benchmarks from the local SQLite audit database (`115` executed jobs across `23` five-target runs, including Chaos Mode fault injection and deliberate guardrail tests):

### Speed & Latency

| Operation / Mode | Runs (`n`) | Average Time | Min | Max |
|---|---:|---:|---:|---:|
| **Headless 5-Target Sync** (APIs + Playwright + Voice KB) | 19 | **`8.9 s`** | `4.0 s` | `20.0 s` |
| **Headed Browser 5-Target Sync** (visible Chromium windows) | 3 | **`42.3 s`** | `32.0 s` | `52.0 s` |
| **Combined All Valid 5-Target Runs** | 22 | **`13.5 s`** | `4.0 s` | `52.0 s` |
| **Duplicate Command Block** (5-min SHA-256 idempotency) | 3 | **`79.7 ms`** | `63 ms` | `95 ms` |
| **Invalid-Price Guardrail** (Pydantic v2 rejection) | 2 | **`41 ms`** *(headless)* | `3 ms` | `79 ms` |
| **Missing-SKU Fast-Fail** (`BUSINESS_ERROR`, 0 retries) | 1 (5 targets) | **`< 1.0 s`** | `0.0 s` span | `0.0 s` span |

> Compared to the blueprint's ~15-minute manual multi-dashboard update baseline, the **8.9 s** average headless sync is **~100× faster**.

### Accuracy, Reliability & Error Rates

| Metric | Measured Result | Details |
|---|---|---|
| **Valid-SKU Success Rate** | **`100.0%`** (`110 / 110`) | All valid jobs succeeded across all 5 targets |
| **Unexpected System Errors** | **`0`** (`0.0%`) | `0` unhandled `SYSTEM_ERROR` failures across all `115` jobs |
| **Average Attempts / Job** | **`1.00`** | Zero retry churn on normal & auto-recovered Chaos runs |
| **External Ack ID Coverage** | **`100.0%`** (`110 / 110`) | Every succeeded job recorded a verified `external_ack_id` |
| **Business Rule Accuracy** | **`100.0%`** (`5 / 5`) | `Sushi Platter` flagged `BUSINESS_ERROR` immediately with **`0` retries** |
| **Duplicate Prevention Rate** | **`100.0%`** (`0` duplicates) | `115 / 115` unique `idempotency_key` rows in SQLite |
| **Chaos Mode Recovery** | **PASS** | Auto-dismissed promo popups & re-logged in with PNG proof saved |
| **QA & Regression Suites** | **`7 / 7`** scenarios · **`2 / 2`** Robot | `0` console errors · `0` HTTP `4xx`/`5xx` errors on all 3 portals |

### Per-Target Accuracy Breakdown

| Target | Mode | Valid Jobs | Succeeded | `BUSINESS_ERROR` (expected) | `SYSTEM_ERROR` | Accuracy |
|---|---|---:|---:|---:|---:|---:|
| `urbanpiper` | API (`DRY_RUN=true`) | 22 | 22 | 1 | 0 | **`100.0%`** |
| `petpooja` | API (`DRY_RUN=true`) | 22 | 22 | 1 | 0 | **`100.0%`** |
| `aggregator_rpa` | Playwright (`:8001`) | 22 | 22 | 1 | 0 | **`100.0%`** |
| `storefront_rpa` | Playwright (`:8002`) | 22 | 22 | 1 | 0 | **`100.0%`** |
| `voice_kb` | Atomic JSON + MD | 22 | 22 | 1 | 0 | **`100.0%`** |

*(Note: `urbanpiper` and `petpooja` timings reflect local `DRY_RUN=true` payload validation + ack simulation; live network API latency will vary by provider. `avg` invalid-price latency excludes one cold headed-browser test at `611 ms`.)*

---

## Architecture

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

## Execution & Self-Healing Workflow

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

### Workflow Summary

| Stage | Module | What Happens |
|---|---|---|
| **1. Trigger** | `server.py` / `trigger_bot.py` / webhooks | Accepts 1-click toggles, inline price edits, CLI runs, or English/Hinglish text commands. Control Room immediately clears any prior banner on edit and displays a live `RUNNING` indicator on submit. |
| **2. Parse & Guard** | `rpa_engine/parser.py` | Splits multi-intent commands (e.g., `"Paneer Tikka 340 kar do aur Dal Makhani band karo"`) and validates strictly with Pydantic v2 (`0 < price <= 10,000`). Invalid input fails before touching SQLite, APIs, or browsers. |
| **3. Deduplicate** | `rpa_engine/queue_manager.py` | Computes a 5-minute bucketed SHA-256 `idempotency_key` (`platform + item + action + price + bucket`). Identical clicks/messages inside 5 minutes return `DUPLICATE` with zero extra work. |
| **4. Execute in Parallel** | `rpa_engine/orchestrator.py` | Fans out each task across enabled targets simultaneously via `asyncio.gather`: middleware APIs (`httpx`), modern SPA & legacy table UIs (Playwright), and atomic local Voice AI KB files. |
| **5. Recover & Audit** | `rpa_engine/exceptions.py` | Separates `BusinessRuleException` (0 retries) from `SystemException` (auto-popup dismissal, session re-login, screenshot forensics, 3 retries with `2s/4s/8s` backoff), persists every state transition in SQLite, and exports a timestamped CSV audit report. |

---

## Step-by-Step Setup

1. **Install Python dependencies:**
   ```powershell
   pip install -r requirements.txt
   ```

2. **Install Playwright Chromium binary:**
   ```powershell
   playwright install chromium
   ```

3. **Create local environment config (₹0 dry-run enabled by default):**
   ```powershell
   copy .env.example .env
   ```

4. **Launch all 3 local services together:**
   ```powershell
   python start_demo.py
   ```
   This starts:
   - **Control Room UI & API:** `http://127.0.0.1:8000`
   - **Mock Aggregator Portal (Portal A):** `http://127.0.0.1:8001` (`admin` / `admin123`)
   - **Legacy Storefront Admin (Portal B):** `http://127.0.0.1:8002`

Press `Ctrl+C` in the launcher terminal to cleanly stop all 3 child processes.

---

## Usage Examples

### 1. 1-Click RPA Control Room UI
Open `http://127.0.0.1:8000` in your browser:
- Use the **English/Hinglish Command Bar** or quick-fill chips.
- Toggle **Chaos Mode (`?chaos=true`)** or **Headed Browser** right from the top bar.
- Click **Mark OOS / Restore** or edit a price inline in the **15-dish Menu Matrix**.
- Inspect live SQLite job rows, clickable failure/recovery screenshot thumbnails, click **Retry Failed**, and **Download Audit CSV**.

### 2. CLI Trigger (`trigger_bot.py`)
```powershell
python trigger_bot.py "Paneer Tikka 340 kar do aur Dal Makhani band karo" --headed --chaos --export-csv
```

### 3. Robot Framework Verification Suite (`tasks.robot`)
With `start_demo.py` running in another terminal:
```powershell
robot tasks.robot
```

### 4. Webhook Endpoints
- **Telegram:** `POST http://127.0.0.1:8000/webhooks/telegram` with JSON `{"message": {"chat": {"id": 123}, "text": "Mark Mutton Biryani out of stock"}}` (auto-replies only if `TELEGRAM_BOT_TOKEN` is set).
- **WhatsApp Cloud API:**
  - Verify: `GET http://127.0.0.1:8000/webhooks/whatsapp?hub.mode=subscribe&hub.verify_token=rpa-verify-token&hub.challenge=12345`
  - Receive: `POST http://127.0.0.1:8000/webhooks/whatsapp`

---

## Verification Test Cases (7 Scenarios)

| # | Scenario | Sample Command / Action | Expected Outcome |
|---|---|---|---|
| 1 | Multi-intent Hinglish Parsing | `"Paneer Tikka 340 kar do aur Dal Makhani band karo"` | Splits into 2 tasks (`UPDATE_PRICE Paneer Tikka 340.0`, `MARK_OOS Dal Makhani`) and succeeds across all 5 targets (10 jobs). |
| 2 | Single-Dish Out-of-Stock Sync | `"Mark Mutton Biryani out of stock"` | All 5 targets (`urbanpiper`, `petpooja`, `aggregator_rpa`, `storefront_rpa`, `voice_kb`) show `SUCCESS`; Voice AI KB files updated atomically. |
| 3 | Restore Availability | `"Restore Mutton Biryani"` | Re-enables Mutton Biryani across all 5 targets; status badges revert to `IN STOCK`. |
| 4 | 5-Minute Idempotency Deduplication | Repeat `"Mark Mutton Biryani out of stock"` within 5 min | Returns `status="DUPLICATE"` with `deduplicated_jobs` populated; no duplicate jobs executed. |
| 5 | Business Rule Exception (Unknown SKU) | `"Mark Sushi Platter out of stock"` | Fails fast with **0 retries**, `status="BUSINESS_ERROR"`, `error_type="BUSINESS_ERROR"`. |
| 6 | Input Validation Guard (Invalid Price) | `"Change Butter Naan price to 0"` | Returns `status="VALIDATION_ERROR"` immediately with **0 browser or API calls**. |
| 7 | Chaos Mode Self-Healing & Screenshot Capture | Run command with `--chaos` (or toggle Chaos Mode in UI) | Dismisses promo popup modal / re-authenticates expired session / handles latency, recovers cleanly, and attaches PNG screenshot thumbnail under `/screenshots/...`. |

---

## CV Highlights Summary

- **Hybrid RPA + API Orchestrator:** Designed a multi-channel Python (`FastAPI`, `Playwright`, `httpx`, `Pydantic v2`) automation platform syncing menu price and stock changes across 2 middleware APIs, 2 legacy/modern web portals, and a Voice AI knowledge base concurrently via `asyncio.gather`.
- **Enterprise Resilience (REFramework Pattern):** Built a WAL-mode SQLite job queue with SHA-256 5-minute idempotency keys, separating `BusinessRuleException` (0 retries) from `SystemException` (3 retries with 2s/4s/8s exponential backoff), full-page screenshot forensics, and timestamped CSV audit exports.
- **Zero-Cost Multilingual NLP & Chaos Engineering:** Implemented offline English/Hinglish intent splitting with optional Gemini/OpenRouter LLM upgrade, plus a built-in Chaos Mode injector (latency, blocking modals, forced session expiry) validating autonomous UI recovery.
- **Operations Control Room & QA Automation:** Delivered a self-contained dark-mode monitoring dashboard, Telegram/WhatsApp webhook adapters, single-command multi-service launcher, and Robot Framework regression suite.
