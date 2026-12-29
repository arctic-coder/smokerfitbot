# AGENTS.md — SmokerFitBot

## Project overview

SmokerFitBot is a Telegram bot for personalized fitness coaching (Python 3.10, aiogram 3.15) with integrated recurring billing via Yookassa. Users fill a fitness profile (level, limitations, equipment, duration) and receive generated workouts. The bot runs on PostgreSQL (asyncpg), uses aiohttp for payment webhooks, and has a background autobiller for recurring charges.

## Tech stack

- **Language:** Python 3.10.13
- **Bot framework:** aiogram 3.15.0 (async Telegram Bot API; Routers + `F` filters, in-memory FSM storage)
- **Database:** PostgreSQL via asyncpg connection pool
- **Payments:** Yookassa SDK 3.3.0
- **HTTP server:** aiohttp (webhooks on port 8080)
- **Config:** python-dotenv, dataclass-based `Config`
- **Lint/format:** ruff (config in `pyproject.toml`)

## Architecture

```
main.py              — entry point: inits DB, bot, webhook server, autobiller
config.py            — Config dataclass from env vars
db.py                — all SQL queries, connection pool, transactions, schema init
states.py            — aiogram FSM states for conversation flow
keyboards.py         — Telegram reply and inline keyboard definitions
texts.py             — all user-facing strings (Russian)
utils.py             — workout generation and exercise filtering

handlers/            — Telegram message/callback handlers
  __init__.py        — get_main_router(): includes all routers
  common.py          — /start (incl. payment_success deep link), /help
  form.py            — profile form FSM, free workout, paywall
  subscription.py    — /subscribe, /status, /cancel, promo codes, payment callbacks, /admin_next_charge

billing/
  service.py         — subscription business logic (activate, charge, cancel)
  yookassa_client.py — Yookassa API wrapper (create payment, recurring charge)

jobs/
  autobiller.py      — background loop: precharge notify, auto-charge, retries

web/
  yk_handlers.py     — POST /yookassa/webhook handler

ops/backup_cron/     — pg_dump → S3/R2 backup image
scripts/             — one-off data migration (Excel → JSON → SQL)
data/                — exercises.json, exercises_sql.sql
tests/               — pytest async tests (billing, webhook, keyboards, workout generation)
```

## Database

PostgreSQL with 5 tables: `users`, `subscriptions`, `payments`, `exercises`, `promocodes`. Schema is created in `db.init_db()`. All queries are raw SQL in `db.py` — there is no ORM.

Key patterns:
- Upsert via `ON CONFLICT ... DO UPDATE`
- JSONB for exercise equipment alternatives (`equipment_dnf`)
- `TEXT[]` arrays with GIN indexes for exercise filtering
- Timestamps stored as naive UTC (`TIMESTAMP WITHOUT TIME ZONE`); `payments.applied_at` is `TIMESTAMPTZ`
- Multi-statement writes use `db.transaction()` and pass its `conn=` to db functions
- Payment application is idempotent via `payments.applied_at` (set once by `mark_payment_applied`)

## Running

```bash
pip install -r requirements.txt
# configure .env (see .env.example)
python main.py
```

The bot uses long-polling (not webhook) for Telegram. The aiohttp server on :8080 handles only Yookassa webhooks and `/healthz`.

## Testing

```bash
pip install -r requirements-dev.txt
pytest tests/ -v                                      # unit tests, no DB needed
docker-compose -f docker-compose.test.yml up -d db   # optional: PostgreSQL for integration tests
DATABASE_URL=postgresql://postgres:postgres@localhost:5432/smokerfit_test pytest tests/ -v
ruff check . && ruff format --check .
```

Tests are plain `async def` pytest functions (`asyncio_mode = "auto"`) using `unittest.mock`. Don't use `unittest.TestCase` + `asyncio.run()` or override the `event_loop` fixture: that broke test ordering before. Fixtures in `tests/conftest.py`:
- `db` — opt-in real PostgreSQL (inits pool, truncates tables); the test is skipped if the DB is unavailable
- `fake_tx` — replaces `billing.service.transaction` / `lock_user_billing` so billing logic can be tested without a DB

## Key conventions

- All user-facing text is in `texts.py` (Russian language)
- Prices are in kopeks (integer cents), set via `SUBSCRIPTION_PRICE_MONTH/YEAR` (35000 / 190000 in `.env.example`; code defaults in `billing/yookassa_client.py` differ)
- Logging via stdlib `logging`; setup in `logging_setup.py`
- ruff for lint/format (not run in CI); CI runs only Bandit (non-blocking, `exit_zero: true`). No type checker
- No ORM — all DB access is raw asyncpg queries in `db.py`
- Async everywhere — all handlers, DB calls, and billing logic are async/await

## Common tasks

- **Add a new handler:** create function in `handlers/`, register in `handlers/__init__.py`
- **Add a DB query:** add async function in `db.py` using `acquire_conn()` context manager
- **Change pricing/text:** edit `texts.py` for copy, env vars for prices
- **Add exercise data:** use `scripts/export_exercises_to_json.py` → `scripts/json_to_sql.py`
- **Test billing changes:** write async tests in `tests/`, mock the Yookassa client (`billing.service.get_payment`, `create_recurring_payment`) and use `fake_tx`

## Gotchas

- `db.py` uses a module-level global `pool`; without `init_db()`, `acquire_conn()` opens a one-off connection to `DATABASE_URL`
- aiogram v3 (not v2): handlers are registered on `Router`s with decorators (`@router.message(...)`, `@router.callback_query(F.data == ...)`), and new routers must be included in `handlers/__init__.py`
- Applying a succeeded payment must go through `billing.service._apply_succeeded_payment` (single transaction + per-user advisory lock); don't call `mark_payment_applied` and `upsert_subscription` separately
- The Yookassa webhook returns 500 on processing errors so Yookassa retries; it re-fetches the payment from the API rather than trusting the body
- FSM state is in memory (`MemoryStorage`), so in-progress forms are lost on restart
- `.env` is gitignored; `.env.example` has the template
- `data/` directory is gitignored — exercise data must be imported via scripts
- Yookassa webhooks expect raw JSON body; `client_max_size` is configurable
