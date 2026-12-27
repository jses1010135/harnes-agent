-- L4 schema (plan table D14). Timestamps are D2 strings; JSON is stored as TEXT.
CREATE TABLE schema_version(version INTEGER NOT NULL);

CREATE TABLE conversations(
    session_id TEXT PRIMARY KEY,
    title      TEXT,
    meta       TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE messages(
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id   TEXT,
    role         TEXT NOT NULL,
    content      TEXT NOT NULL,
    scope        TEXT NOT NULL,
    kind         TEXT NOT NULL DEFAULT 'message',
    consolidated INTEGER NOT NULL DEFAULT 0 CHECK (consolidated IN (0, 1)),
    metadata     TEXT NOT NULL DEFAULT '{}',
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX messages_scope ON messages(scope, id);
CREATE INDEX messages_consolidated ON messages(consolidated, session_id);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);

CREATE TABLE file_registry(
    file_id      TEXT PRIMARY KEY,
    category     TEXT NOT NULL,
    file_name    TEXT NOT NULL,
    file_path    TEXT NOT NULL,
    source_type  TEXT NOT NULL CHECK (source_type IN ('copied', 'external')),
    collection   TEXT,
    content_hash TEXT,
    size_bytes   INTEGER,
    mtime        REAL,
    index_status TEXT NOT NULL DEFAULT 'pending',
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (collection, file_path)
);

CREATE TABLE items(
    uri          TEXT PRIMARY KEY,
    module       TEXT NOT NULL,
    kind         TEXT NOT NULL,
    parent_uri   TEXT,
    title        TEXT,
    l0           TEXT,
    l1           TEXT,
    file_id      TEXT,
    span         TEXT,
    content_hash TEXT,
    metadata     TEXT NOT NULL DEFAULT '{}',
    updated_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX items_parent ON items(parent_uri);
CREATE INDEX items_module_kind ON items(module, kind);

CREATE TABLE contents(
    uri  TEXT PRIMARY KEY,
    body TEXT NOT NULL
);

CREATE TABLE chunks(
    id       INTEGER PRIMARY KEY,
    item_uri TEXT NOT NULL,
    module   TEXT NOT NULL,
    ord      INTEGER NOT NULL,
    text     TEXT NOT NULL,
    tokens   TEXT NOT NULL,
    span     TEXT
);
CREATE INDEX chunks_item ON chunks(item_uri);

-- External-content FTS index over chunks.tokens; rows are maintained by the writer code.
CREATE VIRTUAL TABLE chunks_fts USING fts5(
    tokens, content='chunks', content_rowid='id', tokenize='unicode61'
);

-- rowid = chunks.id
CREATE VIRTUAL TABLE chunks_vec USING vec0(embedding float[{embedding_dim}], module text);

CREATE TABLE edges(
    src_uri  TEXT NOT NULL,
    rel      TEXT NOT NULL,
    dst_uri  TEXT NOT NULL,
    metadata TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (src_uri, rel, dst_uri)
);
CREATE INDEX edges_dst ON edges(dst_uri, rel);

CREATE TABLE memory_facts(
    uri                TEXT PRIMARY KEY,
    scope              TEXT NOT NULL,
    statement          TEXT NOT NULL,
    entities           TEXT NOT NULL DEFAULT '[]',
    valid_from         TEXT NOT NULL,
    invalid_at         TEXT,
    source_message_ids TEXT NOT NULL DEFAULT '[]',
    confidence         REAL,
    created_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE jobs(
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    module     TEXT NOT NULL,
    kind       TEXT NOT NULL,
    payload    TEXT NOT NULL DEFAULT '{}',
    priority   INTEGER NOT NULL DEFAULT 100,
    status     TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'failed')),
    attempts   INTEGER NOT NULL DEFAULT 0,
    dedupe_key TEXT,
    claimed_by TEXT,
    run_after  TEXT,
    error      TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE UNIQUE INDEX jobs_dedupe ON jobs(dedupe_key) WHERE status IN ('queued', 'running');
CREATE INDEX IF NOT EXISTS idx_jobs_claim ON jobs(status, priority, id);

CREATE TABLE checkpoints(
    thread_id            TEXT NOT NULL,
    checkpoint_ns        TEXT NOT NULL DEFAULT '',
    checkpoint_id        TEXT NOT NULL,
    parent_checkpoint_id TEXT,
    type                 TEXT,
    checkpoint           BLOB NOT NULL,
    metadata             TEXT NOT NULL DEFAULT '{}',
    created_at           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
);

CREATE TABLE checkpoint_writes(
    thread_id     TEXT NOT NULL,
    checkpoint_ns TEXT NOT NULL DEFAULT '',
    checkpoint_id TEXT NOT NULL,
    task_id       TEXT NOT NULL,
    idx           INTEGER NOT NULL,
    task_path     TEXT NOT NULL DEFAULT '',
    channel       TEXT NOT NULL,
    type          TEXT,
    value         BLOB NOT NULL,
    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);

CREATE TABLE code_edits(
    edit_id        TEXT NOT NULL,
    path           TEXT NOT NULL,
    repo           TEXT NOT NULL,
    uri            TEXT,
    op             TEXT NOT NULL,
    before_hash    TEXT,
    after_hash     TEXT,
    before_content BLOB,
    diff           TEXT,
    status         TEXT NOT NULL DEFAULT 'applied' CHECK (status IN ('applied', 'undone')),
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    undone_at      TEXT,
    PRIMARY KEY (edit_id, path)
);

CREATE TABLE file_asts(
    file_id      TEXT PRIMARY KEY REFERENCES file_registry(file_id) ON DELETE CASCADE,
    language     TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    ast_format   TEXT NOT NULL,
    ast_blob     BLOB NOT NULL,
    has_errors   INTEGER NOT NULL DEFAULT 0,
    node_count   INTEGER,
    updated_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE runs(
    run_id            TEXT PRIMARY KEY,
    session_id        TEXT NOT NULL,
    parent_run_id     TEXT,
    status            TEXT NOT NULL,
    pause_reason      TEXT,
    loop              TEXT,
    pending_approvals INTEGER NOT NULL DEFAULT 0,
    data              TEXT NOT NULL DEFAULT '{}',
    created_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX runs_session ON runs(session_id);

CREATE TABLE run_events(
    run_id TEXT NOT NULL,
    seq    INTEGER NOT NULL,
    type   TEXT NOT NULL,
    ts     TEXT NOT NULL,
    data   TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (run_id, seq)
);

CREATE TABLE state_commits(
    commit_id  TEXT PRIMARY KEY,
    run_id     TEXT NOT NULL,
    seqs       TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
