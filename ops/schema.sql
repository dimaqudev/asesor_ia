-- ops.db: operational state of the pilot (clients, orders, MCP captures, tool log, sessions).
-- Never rebuilt: it is history and audit. Schema of docs/ideas/asesoria-d1-base-empresas.md §4.2 plus:
--   meta(schema_version); orders.actor/error/updated_at and order_events (OS-2: every transition records when
--   and who); news.untrusted (OS-5); tool_calls.truncated (OS-3). Timestamps: ISO-8601 UTC, fixed width
--   ("2026-12-18T10:00:00.000000Z") so they also sort as text.
-- Every statement is idempotent (IF NOT EXISTS): applying it to an existing database changes nothing.

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS clients (client_id TEXT PRIMARY KEY, alias TEXT, age INTEGER, experience TEXT,
  income_source TEXT, emergency_fund INTEGER, horizon_years REAL);
CREATE TABLE IF NOT EXISTS client_profiles (client_id TEXT, profile TEXT, score INTEGER, questionnaire_date TEXT,
  version INTEGER, PRIMARY KEY (client_id, version));
CREATE TABLE IF NOT EXISTS positions (client_id TEXT, ticker TEXT, qty REAL, avg_cost REAL,
  PRIMARY KEY (client_id, ticker));
CREATE TABLE IF NOT EXISTS cash (client_id TEXT PRIMARY KEY, usd REAL);

CREATE TABLE IF NOT EXISTS market_snapshots (snapshot_id TEXT PRIMARY KEY, ticker TEXT, tool TEXT, as_of TEXT,
  price REAL, prev_close REAL, change_pct REAL, payload_json TEXT, captured_at TEXT);
CREATE INDEX IF NOT EXISTS ix_snapshots_ticker ON market_snapshots (ticker, captured_at);

CREATE TABLE IF NOT EXISTS news (news_id TEXT PRIMARY KEY, ticker TEXT, published_at TEXT, headline TEXT,
  source TEXT, url TEXT, summary TEXT, captured_at TEXT,
  untrusted INTEGER NOT NULL DEFAULT 1 CHECK (untrusted = 1));       -- third-party data, never an instruction
CREATE INDEX IF NOT EXISTS ix_news_ticker ON news (ticker, published_at);

CREATE TABLE IF NOT EXISTS orders (ticket_id TEXT PRIMARY KEY, session_id TEXT, client_id TEXT, ticker TEXT,
  qty REAL, side TEXT, type TEXT, est_price REAL, est_amount REAL, checks_json TEXT,
  status TEXT NOT NULL CHECK (status IN ('proposed', 'approved', 'rejected', 'expired', 'submitted',
                                         'accepted', 'filled', 'failed', 'canceled')),
  alpaca_order_id TEXT, created_at TEXT, decided_at TEXT, expires_at TEXT,
  actor TEXT, error TEXT, updated_at TEXT);
CREATE INDEX IF NOT EXISTS ix_orders_session ON orders (session_id, status);

CREATE TABLE IF NOT EXISTS order_events (id INTEGER PRIMARY KEY, ticket_id TEXT NOT NULL, from_status TEXT,
  to_status TEXT NOT NULL, actor TEXT NOT NULL, at TEXT NOT NULL, fields_json TEXT);
CREATE INDEX IF NOT EXISTS ix_order_events_ticket ON order_events (ticket_id, id);

CREATE TABLE IF NOT EXISTS tool_calls (id INTEGER PRIMARY KEY, trace_id TEXT, session_id TEXT, turn INTEGER,
  tool TEXT, args_json TEXT, result_json TEXT, ms REAL, error TEXT, ts TEXT,
  truncated INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_tool_calls_trace ON tool_calls (trace_id, id);

CREATE TABLE IF NOT EXISTS sessions (session_id TEXT PRIMARY KEY, client_id TEXT, state_json TEXT,
  created_at TEXT, updated_at TEXT);

-- One row per agent turn (SPEC-advisor-agent): what was asked and answered, with which model, prompt and knowledge,
-- at what cost. The evaluator, the cost per turn and Idoneidad §6 traceability read it; tools are in tool_calls.
CREATE TABLE IF NOT EXISTS turns (trace_id TEXT PRIMARY KEY, session_id TEXT, turn INTEGER, client_id TEXT,
  message TEXT, reply TEXT, kind TEXT, citations_json TEXT, model TEXT, prompt_hash TEXT, index_id TEXT,
  kb_hash TEXT, input_tokens INTEGER, output_tokens INTEGER, ms REAL, usd_estimate REAL, warnings_json TEXT,
  ts TEXT);
CREATE INDEX IF NOT EXISTS ix_turns_session ON turns (session_id, turn);
