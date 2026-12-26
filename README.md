# Hybrid Multi-Portal Menu & Out-of-Stock Sync RPA Orchestrator

> **Demo Video:** Watch the captioned 55-second "Dinner Rush Torture Test" in [`demo.mp4`](./demo.mp4) (multi-intent Hinglish sync, 5-min idempotency block, Pydantic v2 invalid-price guardrail, Chaos Mode self-healing, live SQLite audit monitor, and CSV export).

A **₹0 local-execution** (`DRY_RUN=true`) hybrid automation system that propagates restaurant menu availability and price updates from a single English/Hinglish manager command across **5 synchronized targets**:

1. **UrbanPiper API** (`urbanpiper` - simulated Zomato/Swiggy Atlas API in dry-run)
2. **Petpooja API** (`petpooja` - simulated POS stock/price API in dry-run)
3. **Mock Aggregator Portal** (`aggregator_rpa` - Playwright RPA on port `8001` with login gate, confirm modal, and Chaos Mode)
4. **Legacy Storefront Admin** (`storefront_rpa` - Playwright RPA on port `8002` with tabbed HTML table and bulk Save)
5. **Voice AI Knowledge Base** (`voice_kb` - atomic overwrite of `artifacts/voice_agent_menu.json` and `.md`)

Inspired by UiPath REFramework enterprise patterns, the orchestrator enforces strict separation between **BusinessRuleException (0 retries)** and **SystemException (up to 3 retries with 2s/4s/8s exponential backoff)**, **5-minute SHA-256 idempotency deduplication**, **screenshot evidence capture**, and **CSV audit log exports**.

---

## Architecture (5 Stages)

```text
+------------------------------------------------------------------------------+
| Stage 1: Ingress Channels                                                    |
|   [1-Click Control Room :8000]  [CLI trigger_bot.py]  [Telegram/WhatsApp]    |
+--------------------------------------+---------------------------------------+
                                       |
                                       v
+------------------------------------------------------------------------------+
| Stage 2: NLP Intent Parser (rpa_engine/parser.py)                            |
|   Optional Gemini / OpenRouter LLM  -->  Offline English + Hinglish Regex    |
|   Splits multi-intent commands ("aur", "and", ",", ";", "&")                 |
|   Pydantic v2 MenuTask validation (rejects price <= 0 or > 10000)            |
+--------------------------------------+---------------------------------------+
                                       |
                                       v
+------------------------------------------------------------------------------+
| Stage 3: Durable SQLite Queue & Idempotency (rpa_engine/queue_manager.py)    |
|   Table: rpa_jobs (WAL mode, busy_timeout=10s)                               |
|   SHA-256 idempotency key bucketed into 5-minute windows                     |
+--------------------------------------+---------------------------------------+
                                       |
                                       v
+------------------------------------------------------------------------------+
| Stage 4: Parallel Hybrid Workers (asyncio.gather)                            |
|   +-----------------+  +-----------------+  +-----------------------------+  |
|   | urbanpiper API  |  | petpooja API    |  | aggregator_rpa (:8001)      |  |
|   | (DRY_RUN=true)  |  | (DRY_RUN=true)  |  | Playwright + Chaos Recovery |  |
|   +-----------------+  +-----------------+  +-----------------------------+  |
|   +-----------------------------+  +--------------------------------------+  |
|   | storefront_rpa (:8002)      |  | voice_kb (Atomic JSON + MD sync)     |  |
|   | Playwright Tabbed Table     |  | artifacts/voice_agent_menu.{json,md} |  |
|   +-----------------------------+  +--------------------------------------+  |
+--------------------------------------+---------------------------------------+
                                       |
                                       v
+------------------------------------------------------------------------------+
| Stage 5: REFramework Exception Handling & Audit Trail                        |
|   BusinessRuleException -> 0 retries -> status=BUSINESS_ERROR                |
|   SystemException       -> 3 retries (2s, 4s, 8s) + PNG screenshot capture   |
|   Timestamped CSV export -> artifacts/audit_logs/rpa_audit_*.csv             |
+------------------------------------------------------------------------------+
```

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
