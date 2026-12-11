"""SQLite async database connection and schema initialization using aiosqlite."""

from contextlib import asynccontextmanager
from pathlib import Path
import aiosqlite
import logging
from app.core.config import settings

logger = logging.getLogger("voice_agent.database")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS turns (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    transcript TEXT NOT NULL,
    response_text TEXT NOT NULL,
    stt_ms INTEGER,
    llm_ms INTEGER,
    tts_ms INTEGER,
    total_ms INTEGER,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, created_at);
CREATE INDEX IF NOT EXISTS idx_turns_session ON turns(session_id, created_at);

CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT,
    system_prompt TEXT NOT NULL,
    llm_json TEXT NOT NULL,
    stt_json TEXT NOT NULL,
    tts_json TEXT NOT NULL,
    vad_json TEXT NOT NULL,
    audio_json TEXT NOT NULL,
    is_active INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_used_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS installed_models (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    provider TEXT NOT NULL,
    size_mb INTEGER DEFAULT 0,
    installed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    hash TEXT NOT NULL UNIQUE,
    role TEXT NOT NULL,
    scopes TEXT NOT NULL,
    rate_limit INTEGER DEFAULT 60,
    max_concurrent INTEGER DEFAULT 5,
    max_daily_tokens INTEGER DEFAULT NULL,
    max_daily_audio_seconds REAL DEFAULT NULL,
    expires_at REAL,
    revoked_at REAL,
    created_at REAL NOT NULL,
    profile_id TEXT,
    prefix TEXT,
    status TEXT DEFAULT 'active',
    model_allowlist TEXT,
    ip_allowlist TEXT,
    rotated_from TEXT,
    rotation_expires_at REAL,
    last_used_at REAL
);

CREATE TABLE IF NOT EXISTS profiles (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT,
    contact TEXT,
    notes TEXT,
    disabled_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS dashboard_settings (
    id TEXT PRIMARY KEY,
    base_url TEXT DEFAULT 'http://127.0.0.1:8000',
    default_rate_limit INTEGER DEFAULT 60,
    default_max_concurrent INTEGER DEFAULT 5,
    usage_retention_days INTEGER DEFAULT 30,
    kill_switches_json TEXT DEFAULT '{}',
    cors_origins_json TEXT DEFAULT '["*"]',
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS admin_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp REAL NOT NULL,
    admin_id TEXT NOT NULL,
    action TEXT NOT NULL,
    target_type TEXT,
    target_id TEXT,
    details TEXT
);

CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key_id TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    timestamp REAL NOT NULL,
    duration_ms REAL NOT NULL,
    tokens_or_seconds REAL NOT NULL,
    status INTEGER NOT NULL,
    FOREIGN KEY(key_id) REFERENCES api_keys(id)
);

CREATE INDEX IF NOT EXISTS idx_usage_key ON usage(key_id, timestamp);

CREATE TABLE IF NOT EXISTS usage_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    key_id TEXT,
    profile_id TEXT,
    endpoint TEXT NOT NULL,
    model TEXT,
    status INTEGER NOT NULL,
    latency_ms REAL NOT NULL,
    ttfb_ms REAL,
    input_units REAL DEFAULT 0.0,
    output_units REAL DEFAULT 0.0,
    bytes_in INTEGER DEFAULT 0,
    bytes_out INTEGER DEFAULT 0,
    error_code TEXT
);

CREATE TABLE IF NOT EXISTS model_overrides (
    model_id TEXT PRIMARY KEY,
    task TEXT NOT NULL,
    kind TEXT,
    display_name TEXT,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS residency_settings (
    id TEXT PRIMARY KEY,
    idle_timeout_seconds INTEGER DEFAULT 300,
    stale_timeout_seconds INTEGER DEFAULT 420,
    auto_flush_seconds INTEGER DEFAULT 600,
    auto_flush_enabled INTEGER DEFAULT 0,
    protected_models_json TEXT DEFAULT '[]',
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_usage_events_ts ON usage_events(ts);
CREATE INDEX IF NOT EXISTS idx_usage_events_key ON usage_events(key_id, ts);
CREATE INDEX IF NOT EXISTS idx_usage_events_profile ON usage_events(profile_id, ts);
CREATE INDEX IF NOT EXISTS idx_usage_events_model ON usage_events(model, ts);

CREATE TABLE IF NOT EXISTS admin_user (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  email TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL,
  must_change_password INTEGER NOT NULL DEFAULT 0,
  failed_attempts INTEGER NOT NULL DEFAULT 0,
  locked_until TEXT,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS admin_session (
  id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  user_agent TEXT
);



"""


DEFAULT_INSTALLED_MODELS = [
    ("kokoro", "Kokoro", "tts", "local-tts", 350),
    (
        "sherpa-onnx-streaming-zipformer-en-20M",
        "Sherpa ONNX Zipformer 20M (Streaming)",
        "stt",
        "stream-stt",
        42,
    ),
]


@asynccontextmanager
async def get_db():
    async with aiosqlite.connect(settings.APP_DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA journal_mode = WAL;")
        await db.execute("PRAGMA busy_timeout = 5000;")
        await db.execute("PRAGMA foreign_keys = ON;")
        yield db


async def init_db():
    db_path = Path(settings.APP_DATABASE_PATH)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    async with get_db() as db:
        await db.execute("PRAGMA journal_mode = WAL;")
        await db.execute("PRAGMA busy_timeout = 5000;")
        await db.execute("PRAGMA foreign_keys = ON;")
        await db.executescript(SCHEMA_SQL)

        # Safe column migration on sessions
        try:
            await db.execute(
                "ALTER TABLE sessions ADD COLUMN is_ephemeral INTEGER DEFAULT 0"
            )
        except Exception:
            pass

        # Safe column migrations on api_keys
        extra_columns = [
            "max_daily_tokens INTEGER DEFAULT NULL",
            "max_daily_audio_seconds REAL DEFAULT NULL",
            "profile_id TEXT DEFAULT NULL",
            "prefix TEXT DEFAULT NULL",
            "status TEXT DEFAULT 'active'",
            "model_allowlist TEXT DEFAULT NULL",
            "ip_allowlist TEXT DEFAULT NULL",
            "rotated_from TEXT DEFAULT NULL",
            "rotation_expires_at REAL DEFAULT NULL",
            "last_used_at REAL DEFAULT NULL",
        ]
        for col_def in extra_columns:
            try:
                await db.execute(f"ALTER TABLE api_keys ADD COLUMN {col_def}")
            except Exception:
                pass

        usage_extra_columns = [
            "actor_type TEXT DEFAULT 'key'",
            "key_name TEXT DEFAULT NULL",
            "profile_name TEXT DEFAULT NULL",
            "request_id TEXT DEFAULT NULL",
            "session_id TEXT DEFAULT NULL",
            "turn_id TEXT DEFAULT NULL",
            "turn_number INTEGER DEFAULT NULL",
            "turn_phase TEXT DEFAULT NULL",
            "total_turns INTEGER DEFAULT NULL",
            "end_reason TEXT DEFAULT NULL",
            "stage TEXT DEFAULT NULL",
            "engine TEXT DEFAULT NULL",
            "quantization TEXT DEFAULT NULL",
            "device TEXT DEFAULT NULL",
            "streaming INTEGER DEFAULT NULL",
            "finish_reason TEXT DEFAULT NULL",
            "queue_wait_ms REAL DEFAULT NULL",
            "model_load_ms REAL DEFAULT NULL",
            "rtf REAL DEFAULT NULL",
            "audio_input_ms REAL DEFAULT NULL",
            "audio_output_ms REAL DEFAULT NULL",
            "sample_rate_hz INTEGER DEFAULT NULL",
            "prompt_tokens INTEGER DEFAULT NULL",
            "cached_tokens INTEGER DEFAULT NULL",
            "completion_tokens INTEGER DEFAULT NULL",
            "tokens_per_sec REAL DEFAULT NULL",
            "prompt_eval_ms REAL DEFAULT NULL",
            "generation_ms REAL DEFAULT NULL",
            "input_characters INTEGER DEFAULT NULL",
            "output_characters INTEGER DEFAULT NULL",
            "voice TEXT DEFAULT NULL",
            "audio_format TEXT DEFAULT NULL",
            "active_concurrency INTEGER DEFAULT NULL",
            "gpu_memory_used_mb REAL DEFAULT NULL",
            "gpu_memory_free_mb REAL DEFAULT NULL",
            "gpu_utilization_pct REAL DEFAULT NULL",
            "error_message TEXT DEFAULT NULL",
        ]
        for col_def in usage_extra_columns:
            try:
                await db.execute(f"ALTER TABLE usage_events ADD COLUMN {col_def}")
            except Exception:
                pass

        # Ensure default dashboard settings exist
        await db.execute(
            """
            INSERT OR IGNORE INTO dashboard_settings (id, base_url, default_rate_limit, default_max_concurrent, usage_retention_days, updated_at)
            VALUES ('default', 'http://127.0.0.1:8000', 60, 5, 30, ?)
            """,
            (1700000000.0,),
        )

        # Ensure default residency settings exist
        await db.execute(
            """
            INSERT OR IGNORE INTO residency_settings (id, idle_timeout_seconds, stale_timeout_seconds, auto_flush_seconds, auto_flush_enabled, protected_models_json, updated_at)
            VALUES ('default', 300, 420, 600, 0, '[]', ?)
            """,
            (1700000000.0,),
        )

        for mid, name, cat, prov, sz in DEFAULT_INSTALLED_MODELS:
            await db.execute(
                "INSERT OR IGNORE INTO installed_models (id, name, category, provider, size_mb) VALUES (?, ?, ?, ?, ?)",
                (mid, name, cat, prov, sz),
            )

        # Reconcile uninstalled legacy test seed models that don't exist on disk
        models_dir = Path("models")
        for legacy_id in (
            "llama-3.2-1b-instruct",
            "whisper-base",
            "whisper-tiny",
            "probe-model",
            "test-model",
            "talk-model",
            "kitten",
            "kitten-tts-micro",
            "vits-piper-en_GB-alan-medium-sherpa",
            "qwen3.5-0.8b-artemis-q4",
        ):
            has_file = (
                (models_dir / f"{legacy_id}.gguf").is_file()
                or (models_dir / f"{legacy_id}.bin").is_file()
                or (models_dir / f"{legacy_id}.safetensors").is_file()
                or (models_dir / f"{legacy_id}.yaml").is_file()
                or (models_dir / "configs" / f"{legacy_id}.yaml").is_file()
                or (models_dir / "weights" / "llm" / f"{legacy_id}.gguf").is_file()
                or (models_dir / "weights" / "stt" / "whisper" / f"{legacy_id}.bin").is_file()
                or (models_dir / "llm" / f"{legacy_id}.gguf").is_file()
                or (models_dir / "whisper" / f"{legacy_id}.bin").is_file()
                or (models_dir / f"{legacy_id}").is_dir()
                or any(models_dir.glob(f"**/*{legacy_id}*"))
            )
            if not has_file:
                await db.execute(
                    "DELETE FROM installed_models WHERE id = ?", (legacy_id,)
                )
        await db.commit()

    # Seed initial super-admin account if admin_user is empty
    try:
        from app.services.admin_auth import AdminAuthService

        await AdminAuthService.seed_admin_user()
    except Exception as e:
        logger.debug("Admin seed in init_db: %s", e)
    logger.info("SQLite database initialized in WAL mode at: %s", db_path.resolve())
