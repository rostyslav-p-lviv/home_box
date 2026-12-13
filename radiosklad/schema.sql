PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS containers (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    location    TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    photo       TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS parts (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    model       TEXT NOT NULL DEFAULT '',
    category    TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    photo       TEXT,
    min_qty     INTEGER NOT NULL DEFAULT 0 CHECK (min_qty >= 0),
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_parts_category ON parts(category);

CREATE TABLE IF NOT EXISTS part_files (
    id         INTEGER PRIMARY KEY,
    part_id    INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
    title      TEXT NOT NULL,
    stored     TEXT NOT NULL,
    size       INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_part_files_part ON part_files(part_id);

CREATE TABLE IF NOT EXISTS part_links (
    id      INTEGER PRIMARY KEY,
    part_id INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
    title   TEXT NOT NULL DEFAULT '',
    url     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_part_links_part ON part_links(part_id);

CREATE TABLE IF NOT EXISTS stock (
    part_id      INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
    container_id INTEGER NOT NULL REFERENCES containers(id) ON DELETE RESTRICT,
    qty          INTEGER NOT NULL CHECK (qty >= 0),
    PRIMARY KEY (part_id, container_id)
);
CREATE INDEX IF NOT EXISTS idx_stock_container ON stock(container_id);

CREATE TABLE IF NOT EXISTS invoices (
    id                   INTEGER PRIMARY KEY,
    number               TEXT NOT NULL DEFAULT '',
    date                 TEXT NOT NULL,
    supplier             TEXT NOT NULL DEFAULT '',
    note                 TEXT NOT NULL DEFAULT '',
    default_container_id INTEGER REFERENCES containers(id) ON DELETE SET NULL,
    status               TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'posted')),
    posted_at            TEXT,
    created_at           TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS invoice_items (
    id           INTEGER PRIMARY KEY,
    invoice_id   INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    part_id      INTEGER NOT NULL REFERENCES parts(id) ON DELETE RESTRICT,
    container_id INTEGER NOT NULL REFERENCES containers(id) ON DELETE RESTRICT,
    qty          INTEGER NOT NULL CHECK (qty > 0),
    price        REAL NOT NULL DEFAULT 0 CHECK (price >= 0)
);
CREATE INDEX IF NOT EXISTS idx_invoice_items_invoice ON invoice_items(invoice_id);
CREATE INDEX IF NOT EXISTS idx_invoice_items_part ON invoice_items(part_id);

-- Журнал усіх рухів: прихід, переміщення, списання.
CREATE TABLE IF NOT EXISTS movements (
    id                INTEGER PRIMARY KEY,
    part_id           INTEGER NOT NULL REFERENCES parts(id) ON DELETE CASCADE,
    from_container_id INTEGER REFERENCES containers(id) ON DELETE SET NULL,
    to_container_id   INTEGER REFERENCES containers(id) ON DELETE SET NULL,
    qty               INTEGER NOT NULL CHECK (qty > 0),
    kind              TEXT NOT NULL CHECK (kind IN ('in', 'move', 'out', 'unpost')),
    invoice_id        INTEGER REFERENCES invoices(id) ON DELETE SET NULL,
    note              TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_movements_part ON movements(part_id);
