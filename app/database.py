from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from .bld_sort import compare_bld_no
from .migrations import run_migrations


_INIT_LOCK = threading.Lock()
_INITIALIZED_DB_PATHS: set[Path] = set()


class _ClosingConnection(sqlite3.Connection):
    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  bld_no TEXT NOT NULL UNIQUE,
  series TEXT DEFAULT '',
  item TEXT DEFAULT '',
  oe_no_1 TEXT DEFAULT '',
  oe_no_2 TEXT DEFAULT '',
  models TEXT DEFAULT '',
  item_zh TEXT NOT NULL DEFAULT '',
  models_zh TEXT NOT NULL DEFAULT '',
  catalog_visible_en INTEGER NOT NULL DEFAULT 1 CHECK(catalog_visible_en IN (0, 1)),
  catalog_visible_zh INTEGER NOT NULL DEFAULT 1 CHECK(catalog_visible_zh IN (0, 1)),
  product_net_weight TEXT NOT NULL DEFAULT '',
  carton_gross_weight TEXT NOT NULL DEFAULT '',
  carton_quantity TEXT NOT NULL DEFAULT '',
  carton_dimensions TEXT NOT NULL DEFAULT '',
  inner_bag_dimensions TEXT NOT NULL DEFAULT '',
  piece_volume TEXT NOT NULL DEFAULT '',
  price_cny REAL,
  product_status TEXT DEFAULT '',
  image_path TEXT DEFAULT '',
  image_path_2 TEXT DEFAULT '',
  image_path_3 TEXT DEFAULT '',
  image_path_4 TEXT DEFAULT '',
  image_path_5 TEXT DEFAULT '',
  drawing_path TEXT DEFAULT '',
  drawing_original_name TEXT DEFAULT '',
  drawing_updated_at TEXT DEFAULT '',
  active INTEGER NOT NULL DEFAULT 1,
  source TEXT DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- Retired inquiry mappings; retained only for compatibility with existing DBs and old binaries.
CREATE TABLE IF NOT EXISTS aliases (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_code TEXT NOT NULL UNIQUE,
  bld_no TEXT NOT NULL,
  note TEXT DEFAULT '',
  active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  action TEXT NOT NULL,
  target_type TEXT NOT NULL,
  target_key TEXT NOT NULL,
  actor TEXT DEFAULT '',
  detail TEXT DEFAULT '',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT NOT NULL UNIQUE,
  display_name TEXT DEFAULT '',
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'viewer',
  default_page TEXT NOT NULL DEFAULT '',
  default_mobile_page TEXT NOT NULL DEFAULT '',
  session_version INTEGER NOT NULL DEFAULT 0,
  active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS roles (
  role_key TEXT PRIMARY KEY,
  name TEXT NOT NULL COLLATE NOCASE UNIQUE,
  description TEXT NOT NULL DEFAULT '',
  is_system INTEGER NOT NULL DEFAULT 0 CHECK (is_system IN (0, 1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS role_permissions (
  role_key TEXT NOT NULL,
  permission TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (role_key, permission),
  FOREIGN KEY (role_key) REFERENCES roles(role_key) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS user_permission_overrides (
  user_id INTEGER NOT NULL,
  permission TEXT NOT NULL,
  effect TEXT NOT NULL CHECK (effect IN ('allow', 'deny')),
  updated_at TEXT NOT NULL,
  PRIMARY KEY (user_id, permission),
  FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_users_role ON users(role);

CREATE TABLE IF NOT EXISTS material_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  model TEXT NOT NULL,
  code TEXT DEFAULT '',
  category TEXT DEFAULT '',
  car TEXT DEFAULT '',
  part TEXT DEFAULT '',
  spec_text TEXT DEFAULT '',
  pieces REAL NOT NULL,
  thickness REAL NOT NULL,
  width REAL NOT NULL,
  length REAL NOT NULL,
  active INTEGER NOT NULL DEFAULT 1,
  source TEXT DEFAULT '',
  source_row INTEGER DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  sync_id TEXT DEFAULT '',
  net_weight TEXT
);

CREATE TABLE IF NOT EXISTS tube_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  code TEXT NOT NULL UNIQUE,
  tube_type TEXT NOT NULL DEFAULT '普通管',
  spec_text TEXT NOT NULL DEFAULT '',
  weight_kg REAL,
  weight_mode TEXT NOT NULL DEFAULT 'manual',
  weight_length_mm REAL,
  tolerance_mm REAL,
  consumption_mm REAL,
  outer_diameter_mm REAL,
  inner_diameter_mm REAL,
  blank_length_text TEXT DEFAULT '',
  inner_diameter_tolerance TEXT DEFAULT '',
  purchase_base INTEGER NOT NULL DEFAULT 1,
  borrowed_from TEXT DEFAULT '',
  note TEXT DEFAULT '',
  source_sheet TEXT DEFAULT '',
  source_row INTEGER,
  active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tube_items_type_active ON tube_items(tube_type, active);
CREATE INDEX IF NOT EXISTS idx_tube_items_borrowed_from ON tube_items(borrowed_from);

CREATE TABLE IF NOT EXISTS customer_price_records (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  record_type TEXT NOT NULL DEFAULT 'quote',
  customer_name TEXT NOT NULL,
  record_date TEXT NOT NULL,
  document_no TEXT DEFAULT '',
  source_name TEXT DEFAULT '',
  source_code TEXT DEFAULT '',
  oe_no TEXT DEFAULT '',
  bld_no TEXT DEFAULT '',
  item TEXT DEFAULT '',
  models TEXT DEFAULT '',
  price_cny REAL,
  price_usd REAL,
  currency TEXT DEFAULT 'CNY',
  exchange_rate REAL,
  tax_included INTEGER NOT NULL DEFAULT 1,
  note TEXT DEFAULT '',
  source_file TEXT DEFAULT '',
  created_by TEXT DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_customer_price_records_customer ON customer_price_records(customer_name);
CREATE INDEX IF NOT EXISTS idx_customer_price_records_date ON customer_price_records(record_date);

CREATE TABLE IF NOT EXISTS customers (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  code TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active',
  owner_username TEXT NOT NULL DEFAULT '',
  sync_id TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_customers_name ON customers(name COLLATE NOCASE);
CREATE UNIQUE INDEX IF NOT EXISTS idx_customers_sync_id ON customers(sync_id);

CREATE TABLE IF NOT EXISTS quote_records (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  customer_id INTEGER REFERENCES customers(id),
  customer_name TEXT NOT NULL,
  bld_no TEXT DEFAULT '',
  customer_product_code TEXT DEFAULT '',
  product_model TEXT NOT NULL,
  tax_price REAL,
  net_price REAL,
  currency TEXT NOT NULL,
  moq INTEGER,
  quote_date TEXT NOT NULL,
  quoted_by TEXT DEFAULT '',
  source_type TEXT NOT NULL DEFAULT 'manual',
  source_text TEXT DEFAULT '',
  attachment_path TEXT DEFAULT '',
  remark TEXT DEFAULT '',
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_quote_records_customer_model ON quote_records(customer_name, product_model);
CREATE INDEX IF NOT EXISTS idx_quote_records_date ON quote_records(quote_date);
CREATE INDEX IF NOT EXISTS idx_quote_records_currency ON quote_records(currency);
CREATE INDEX IF NOT EXISTS idx_quote_records_quoted_by ON quote_records(quoted_by);

CREATE TABLE IF NOT EXISTS quote_record_revisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  quote_id INTEGER NOT NULL,
  changed_by TEXT DEFAULT '',
  before_json TEXT NOT NULL,
  after_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  FOREIGN KEY (quote_id) REFERENCES quote_records(id)
);

CREATE INDEX IF NOT EXISTS idx_quote_record_revisions_quote ON quote_record_revisions(quote_id);

CREATE TABLE IF NOT EXISTS customer_contacts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  customer_id INTEGER NOT NULL REFERENCES customers(id),
  name TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  role TEXT NOT NULL DEFAULT '',
  phone TEXT NOT NULL DEFAULT '',
  email TEXT NOT NULL DEFAULT '',
  wechat TEXT NOT NULL DEFAULT '',
  is_primary INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE INDEX IF NOT EXISTS idx_customer_contacts_customer ON customer_contacts(customer_id, is_primary DESC, id);

CREATE TABLE IF NOT EXISTS customer_document_groups (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  customer_id INTEGER NOT NULL REFERENCES customers(id),
  sync_id TEXT NOT NULL UNIQUE,
  category TEXT NOT NULL,
  title TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  language TEXT NOT NULL DEFAULT 'zh-CN',
  current_version INTEGER NOT NULL DEFAULT 0,
  archived INTEGER NOT NULL DEFAULT 0,
  created_by TEXT NOT NULL DEFAULT '',
  updated_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_customer_document_groups_customer ON customer_document_groups(customer_id, archived, updated_at);

CREATE TABLE IF NOT EXISTS customer_document_files (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  group_id INTEGER NOT NULL REFERENCES customer_document_groups(id),
  sync_id TEXT NOT NULL UNIQUE,
  version_no INTEGER NOT NULL,
  original_name TEXT NOT NULL,
  storage_path TEXT NOT NULL UNIQUE,
  content_type TEXT NOT NULL,
  size_bytes INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  created_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_customer_document_files_version ON customer_document_files(group_id, version_no, id);

CREATE TABLE IF NOT EXISTS customer_products (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  customer_id INTEGER NOT NULL REFERENCES customers(id),
  sync_id TEXT NOT NULL UNIQUE,
  bld_no TEXT NOT NULL,
  customer_product_code TEXT NOT NULL DEFAULT '',
  customer_product_name TEXT NOT NULL DEFAULT '',
  created_by TEXT NOT NULL DEFAULT '',
  updated_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_customer_products_customer_bld ON customer_products(customer_id, bld_no COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS customer_drawing_groups (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  customer_product_id INTEGER NOT NULL REFERENCES customer_products(id),
  customer_id INTEGER NOT NULL REFERENCES customers(id),
  sync_id TEXT NOT NULL UNIQUE,
  kind TEXT NOT NULL CHECK(kind IN ('bld','customer')),
  current_version INTEGER NOT NULL DEFAULT 0,
  created_by TEXT NOT NULL DEFAULT '',
  updated_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS customer_drawing_files (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  group_id INTEGER NOT NULL REFERENCES customer_drawing_groups(id),
  sync_id TEXT NOT NULL UNIQUE,
  version_no INTEGER NOT NULL,
  revision_label TEXT NOT NULL DEFAULT '',
  original_name TEXT NOT NULL,
  storage_path TEXT NOT NULL UNIQUE,
  content_type TEXT NOT NULL,
  size_bytes INTEGER NOT NULL DEFAULT 0,
  sha256 TEXT NOT NULL DEFAULT '',
  uploaded_by TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  UNIQUE(group_id, version_no)
);

CREATE INDEX IF NOT EXISTS idx_customer_drawing_files_group ON customer_drawing_files(group_id, version_no);

CREATE TABLE IF NOT EXISTS quote_record_drawings (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  quote_record_id INTEGER NOT NULL REFERENCES quote_records(id),
  drawing_file_id INTEGER NOT NULL REFERENCES customer_drawing_files(id),
  created_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  UNIQUE(quote_record_id, drawing_file_id)
);

CREATE INDEX IF NOT EXISTS idx_quote_record_drawings_quote ON quote_record_drawings(quote_record_id);
CREATE INDEX IF NOT EXISTS idx_quote_record_drawings_file ON quote_record_drawings(drawing_file_id);

CREATE TABLE IF NOT EXISTS contract_documents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  contract_type TEXT NOT NULL DEFAULT 'sales',
  contract_no TEXT NOT NULL,
  customer_id INTEGER REFERENCES customers(id),
  customer_name TEXT NOT NULL,
  source_quote_no TEXT NOT NULL DEFAULT '',
  language TEXT NOT NULL DEFAULT 'zh-CN',
  currency TEXT NOT NULL DEFAULT 'CNY',
  source_snapshot_json TEXT NOT NULL DEFAULT '',
  source_snapshot_sha256 TEXT NOT NULL DEFAULT '',
  file_path TEXT NOT NULL UNIQUE,
  created_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_contract_documents_customer ON contract_documents(customer_id, created_at);
CREATE INDEX IF NOT EXISTS idx_contract_documents_quote_no ON contract_documents(source_quote_no, created_at);

CREATE TABLE IF NOT EXISTS internal_api_keys (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL DEFAULT 'OpenClaw',
  token_hash TEXT NOT NULL UNIQUE,
  token_prefix TEXT DEFAULT '',
  token_suffix TEXT DEFAULT '',
  active INTEGER NOT NULL DEFAULT 1,
  scopes TEXT NOT NULL DEFAULT '[]',
  expires_at TEXT DEFAULT '',
  created_by TEXT DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  last_used_at TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_internal_api_keys_active ON internal_api_keys(active);

CREATE TABLE IF NOT EXISTS api_idempotency_keys (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  principal_id TEXT NOT NULL,
  method TEXT NOT NULL,
  endpoint TEXT NOT NULL,
  idempotency_key TEXT NOT NULL,
  request_hash TEXT NOT NULL,
  state TEXT NOT NULL,
  response_status INTEGER,
  response_body TEXT DEFAULT '',
  response_content_type TEXT DEFAULT 'application/json',
  response_headers TEXT DEFAULT '{}',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  UNIQUE(principal_id, method, endpoint, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_api_idempotency_expires ON api_idempotency_keys(expires_at);

CREATE TABLE IF NOT EXISTS api_artifacts (
  id TEXT PRIMARY KEY,
  owner_id TEXT NOT NULL,
  filename TEXT NOT NULL,
  storage_path TEXT NOT NULL,
  content_type TEXT NOT NULL,
  size_bytes INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  last_downloaded_at TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_api_artifacts_owner ON api_artifacts(owner_id, created_at);
CREATE INDEX IF NOT EXISTS idx_api_artifacts_expires ON api_artifacts(expires_at);

CREATE TABLE IF NOT EXISTS product_option_values (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  value TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  UNIQUE(kind, value)
);
"""


def connect(database_path: Path) -> sqlite3.Connection:
    database_path.parent.mkdir(parents=True, exist_ok=True)
    needs_init = not database_path.exists()
    connection = sqlite3.connect(database_path, timeout=5.0, factory=_ClosingConnection)
    connection.row_factory = sqlite3.Row
    connection.create_collation("BLD_NATURAL", compare_bld_no)
    try:
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA busy_timeout=5000")
    except sqlite3.DatabaseError:
        pass
    resolved = database_path.resolve()
    if needs_init or resolved not in _INITIALIZED_DB_PATHS:
        with _INIT_LOCK:
            if needs_init or resolved not in _INITIALIZED_DB_PATHS:
                try:
                    connection.execute("PRAGMA journal_mode=WAL")
                except sqlite3.DatabaseError:
                    pass
                connection.executescript(SCHEMA)
                run_migrations(connection)
                _INITIALIZED_DB_PATHS.add(resolved)
    return connection
