-- knowledge.db: structured map per ticker, rebuilt from public sources by knowledge/build.py (never edited by hand).
-- Schema of docs/ideas/asesoria-d1-base-empresas.md §4.1 with the changes of SPEC-company-db:
--   companies.currency (+ listing_currency, asset_class, exchange, xbrl_taxonomy); financial_facts.currency,
--   derived, derived_from, estimated, basis_shares, source; risk_factors.status also 'n/a'; meta(build_hash, built_at, sources_json).
-- Applied to an EMPTY file only (the build writes a temporary database and renames it), so no IF NOT EXISTS.

CREATE TABLE meta (
  build_hash TEXT NOT NULL,          -- hash of every input (parsed corpus, XBRL JSON, curated YAMLs, build code)
  built_at TEXT NOT NULL,            -- ISO-8601 UTC
  schema_version TEXT NOT NULL,
  sources_json TEXT NOT NULL         -- per input: path and sha256
);

CREATE TABLE companies (
  ticker TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  asset_type TEXT NOT NULL CHECK (asset_type IN ('stock', 'etf')),
  asset_class TEXT NOT NULL CHECK (asset_class IN ('renta_variable', 'renta_fija')),
  cik TEXT,                          -- stocks only
  exchange TEXT,
  sector TEXT, industry TEXT,
  currency TEXT NOT NULL,            -- currency of the fundamentals (BAP: PEN)
  listing_currency TEXT NOT NULL,    -- currency of the quote (BAP: USD on NYSE)
  fiscal_year_end TEXT,              -- nominal 'MM-DD': '09-26' AAPL, '06-30' MSFT, '01-25' NVDA, '12-31' BAP
  fiscal_year_end_rule TEXT,
  xbrl_taxonomy TEXT,                -- us-gaap | ifrs-full
  risk_level INTEGER NOT NULL CHECK (risk_level BETWEEN 1 AND 5),
  risk_basis TEXT NOT NULL,
  treasury_etf INTEGER NOT NULL DEFAULT 0 CHECK (treasury_etf IN (0, 1)),
  broad_market INTEGER NOT NULL DEFAULT 0 CHECK (broad_market IN (0, 1))
);

CREATE TABLE documents (
  doc_id TEXT PRIMARY KEY,
  ticker TEXT REFERENCES companies (ticker),          -- NULL for guides and internal policies
  doc_type TEXT NOT NULL,                             -- 10-K | 10-Q | 20-F | etf_factsheet | investor_education | ...
  title TEXT, fiscal_year INTEGER, fiscal_period TEXT, period_end TEXT, filing_date TEXT,
  accession TEXT, url TEXT, sha256 TEXT NOT NULL, language TEXT, source TEXT,
  is_latest INTEGER NOT NULL CHECK (is_latest IN (0, 1))   -- latest of its (ticker, doc_type)
);
CREATE INDEX ix_documents_ticker ON documents (ticker, doc_type, period_end);

CREATE TABLE sections (
  section_id TEXT PRIMARY KEY,                        -- f"{doc_id}#s{n:04d}" (ingestion.sections.classify)
  doc_id TEXT NOT NULL REFERENCES documents (doc_id),
  ord INTEGER NOT NULL,
  level INTEGER NOT NULL,
  kind TEXT NOT NULL,                                 -- ingestion.sections.SECTION_KINDS
  title TEXT NOT NULL, path TEXT NOT NULL,            -- path: titles joined with ' > '
  start INTEGER NOT NULL, "end" INTEGER NOT NULL,     -- offsets into the parsed text (chunks / golden coordinates)
  page INTEGER                                        -- PDFs only, 1-based
);
CREATE INDEX ix_sections_doc ON sections (doc_id, kind);

CREATE TABLE financial_facts (
  ticker TEXT NOT NULL REFERENCES companies (ticker),
  metric TEXT NOT NULL,              -- config/xbrl_metrics.yaml
  concept TEXT NOT NULL,             -- taxonomy:Concept actually used (varies by company and year)
  value REAL NOT NULL,
  unit TEXT NOT NULL,                -- USD | USD/shares | PEN | PEN/shares | shares
  currency TEXT,                     -- USD | PEN; NULL for share counts
  period_start TEXT, period_end TEXT NOT NULL,
  duration TEXT NOT NULL CHECK (duration IN ('Q', 'FY', 'YTD', 'instant')),
  fiscal_year INTEGER NOT NULL,
  fiscal_period TEXT NOT NULL,       -- FY | Q1..Q4 | YTD6 | YTD9 ; instants: Q1..Q4 (Q4 = fiscal year end)
  form TEXT NOT NULL, accession TEXT NOT NULL, filed TEXT NOT NULL,
  derived INTEGER NOT NULL DEFAULT 0 CHECK (derived IN (0, 1)),   -- 1: discrete quarter = YTD difference
  derived_from TEXT,                 -- e.g. "FY 0000320193-26-000026 - 9M 0000320193-26-000020"
  estimated INTEGER NOT NULL DEFAULT 0 CHECK (estimated IN (0, 1)),   -- 1: approximation (derived quarterly EPS)
  basis_shares REAL,                 -- per-share metrics: weighted shares behind the value; shows stock splits
  source TEXT NOT NULL DEFAULT 'xbrl',
  PRIMARY KEY (ticker, metric, period_end, duration, fiscal_period),
  CHECK (accession <> '')            -- CD-2
);
CREATE INDEX ix_facts_lookup ON financial_facts (ticker, metric, duration, fiscal_year, fiscal_period);
CREATE INDEX ix_facts_newest ON financial_facts (ticker, period_end);

CREATE TABLE risk_factors (
  risk_id TEXT PRIMARY KEY,          -- = section_id (one risk factor per section)
  ticker TEXT NOT NULL REFERENCES companies (ticker),
  doc_id TEXT NOT NULL REFERENCES documents (doc_id),
  section_id TEXT NOT NULL REFERENCES sections (section_id),
  doc_type TEXT NOT NULL, fiscal_year INTEGER, period_end TEXT,
  ord INTEGER NOT NULL,              -- order inside the filing (1-based)
  title TEXT NOT NULL, title_norm TEXT NOT NULL, chars INTEGER NOT NULL,
  -- vs. the previous 10-K in the corpus: new | kept ; the oldest 10-K: removed (dropped by the next 10-K) | n/a ;
  -- 10-Q and 20-F: n/a (no diff)
  status TEXT NOT NULL CHECK (status IN ('new', 'kept', 'removed', 'n/a')),
  matched_risk_id TEXT REFERENCES risk_factors (risk_id)    -- kept: the matching risk of the previous 10-K
    DEFERRABLE INITIALLY DEFERRED,                          -- (which may be inserted later in the same build)
  -- closest risk title of the 10-K compared against: `new` with a high similarity is usually a reworded risk
  closest_title TEXT, similarity REAL
);
CREATE INDEX ix_risks_ticker ON risk_factors (ticker, doc_id, ord);

CREATE TABLE etf_facts (
  ticker TEXT NOT NULL REFERENCES companies (ticker),
  field TEXT NOT NULL,               -- expense_ratio, effective_duration, sec_yield_30d, net_assets, holdings, ...
  value_num REAL, value_text TEXT, unit TEXT,
  as_of TEXT,
  doc_id TEXT NOT NULL REFERENCES documents (doc_id),
  quote TEXT NOT NULL,               -- literal text of the fact sheet (verified at build time)
  PRIMARY KEY (ticker, field)
);

-- Fundamentals pivoted per fiscal year: flows from FY facts, balances at the fiscal year end (instant Q4).
CREATE VIEW v_fundamentals_fy AS
WITH p AS (
  SELECT ticker, fiscal_year, MAX(currency) AS currency,
    MAX(CASE WHEN metric = 'revenue' THEN value END) AS revenue,
    MAX(CASE WHEN metric = 'gross_profit' THEN value END) AS gross_profit,
    MAX(CASE WHEN metric = 'operating_income' THEN value END) AS operating_income,
    MAX(CASE WHEN metric = 'net_income' THEN value END) AS net_income,
    MAX(CASE WHEN metric = 'eps_diluted' THEN value END) AS eps_diluted,
    MAX(CASE WHEN metric = 'eps_diluted' THEN basis_shares END) AS eps_shares,
    MAX(CASE WHEN metric = 'operating_cash_flow' THEN value END) AS operating_cash_flow,
    MAX(CASE WHEN metric = 'total_assets' THEN value END) AS total_assets,
    MAX(CASE WHEN metric = 'total_equity' THEN value END) AS total_equity,
    MAX(CASE WHEN metric = 'cash' THEN value END) AS cash
  FROM financial_facts
  WHERE duration = 'FY' OR (duration = 'instant' AND fiscal_period = 'Q4')
  GROUP BY ticker, fiscal_year
)
SELECT p.*,
  p.gross_profit / NULLIF(p.revenue, 0) AS gross_margin,
  p.operating_income / NULLIF(p.revenue, 0) AS operating_margin,
  p.net_income / NULLIF(p.revenue, 0) AS net_margin,
  p.revenue / NULLIF(prev.revenue, 0) - 1 AS revenue_yoy,
  p.net_income / NULLIF(prev.net_income, 0) - 1 AS net_income_yoy,
  CASE WHEN MAX(p.eps_shares, prev.eps_shares) <= 1.3 * MIN(p.eps_shares, prev.eps_shares)   -- NULL across a split
    THEN p.eps_diluted / NULLIF(prev.eps_diluted, 0) - 1 END AS eps_diluted_yoy
FROM p LEFT JOIN p AS prev ON prev.ticker = p.ticker AND prev.fiscal_year = p.fiscal_year - 1;

-- Same per fiscal quarter: discrete quarters (reported or derived) and balances at the quarter end.
CREATE VIEW v_fundamentals_q AS
WITH p AS (
  SELECT ticker, fiscal_year, fiscal_period, MAX(period_end) AS period_end, MAX(currency) AS currency,
    MAX(derived) AS any_derived,
    MAX(CASE WHEN metric = 'revenue' THEN value END) AS revenue,
    MAX(CASE WHEN metric = 'gross_profit' THEN value END) AS gross_profit,
    MAX(CASE WHEN metric = 'operating_income' THEN value END) AS operating_income,
    MAX(CASE WHEN metric = 'net_income' THEN value END) AS net_income,
    MAX(CASE WHEN metric = 'eps_diluted' THEN value END) AS eps_diluted,
    MAX(CASE WHEN metric = 'total_assets' THEN value END) AS total_assets,
    MAX(CASE WHEN metric = 'total_equity' THEN value END) AS total_equity,
    MAX(CASE WHEN metric = 'cash' THEN value END) AS cash
  FROM financial_facts
  WHERE duration IN ('Q', 'instant') AND fiscal_period IN ('Q1', 'Q2', 'Q3', 'Q4')
  GROUP BY ticker, fiscal_year, fiscal_period
)
SELECT p.*,
  p.gross_profit / NULLIF(p.revenue, 0) AS gross_margin,
  p.operating_income / NULLIF(p.revenue, 0) AS operating_margin,
  p.net_income / NULLIF(p.revenue, 0) AS net_margin,
  p.revenue / NULLIF(prev.revenue, 0) - 1 AS revenue_yoy,
  p.net_income / NULLIF(prev.net_income, 0) - 1 AS net_income_yoy
FROM p LEFT JOIN p AS prev
  ON prev.ticker = p.ticker AND prev.fiscal_year = p.fiscal_year - 1 AND prev.fiscal_period = p.fiscal_period;

-- Latest SEC filing of each form per ticker ("el último 10-K / 10-Q / 20-F").
CREATE VIEW v_company_latest_docs AS
SELECT ticker, doc_type, doc_id, title, fiscal_year, fiscal_period, period_end, filing_date, accession, url
FROM documents
WHERE is_latest = 1 AND doc_type IN ('10-K', '10-Q', '20-F');
