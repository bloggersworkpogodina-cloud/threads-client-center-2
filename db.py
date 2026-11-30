from __future__ import annotations
from analytics_options import tracks_telegram

import json
import secrets
from datetime import datetime
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiosqlite


def _encode_file_ids(value) -> str:
    if isinstance(value, list):
        return json.dumps([x for x in value if x], ensure_ascii=False)
    if value:
        return str(value)
    return ""


def _decode_file_ids(value) -> list[str]:
    if not value:
        return []
    text = str(value)
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            return [str(x) for x in parsed if x]
    except Exception:
        pass
    return [text]


class Database:
    def __init__(self, path: str, migrations_dir: str | None = None):
        self.path = path
        self.migrations_dir = migrations_dir or str(Path(__file__).parent)

    @asynccontextmanager
    async def connect(self):
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self.path)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
        finally:
            await conn.close()

    async def migrate(self) -> None:
        """Create the full schema before Telegram polling starts.

        The schema is embedded intentionally so Railway does not depend on an
        external SQL file being present in the deploy root.
        """
        schema = r"""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version TEXT PRIMARY KEY,
            applied_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS clients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            telegram_id INTEGER,
            invite_code TEXT NOT NULL UNIQUE,
            threads_username_normalized TEXT NOT NULL,
            telegram_username TEXT,
            topic_id INTEGER,
            sheet_url TEXT,
            content_plan_url TEXT,
            contract_file_id TEXT,
            policy_file_id TEXT,
            services TEXT,
            service_price INTEGER,
            billing_start TEXT,
            legal_name TEXT,
            signer_name TEXT,
            customer_type TEXT,
            customer_inn TEXT,
            customer_tax_status TEXT,
            customer_ogrn TEXT,
            customer_kpp TEXT,
            customer_address TEXT,
            customer_email TEXT,
            customer_phone TEXT,
            signer_authority TEXT,
            contract_version TEXT,
            policy_version TEXT,
            publish_mode TEXT NOT NULL DEFAULT 'client',
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS ux_clients_active_threads
            ON clients(threads_username_normalized) WHERE is_active = 1;
        CREATE UNIQUE INDEX IF NOT EXISTS ux_clients_telegram_id
            ON clients(telegram_id) WHERE telegram_id IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS ux_clients_topic_id
            ON clients(topic_id) WHERE topic_id IS NOT NULL;

        CREATE TABLE IF NOT EXISTS daily_posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_id INTEGER NOT NULL REFERENCES clients(id),
            post_date TEXT NOT NULL,
            slot TEXT,
            body TEXT NOT NULL,
            image_url TEXT,
            source_row INTEGER,
            sent_at TEXT NOT NULL,
            UNIQUE(client_id, post_date, source_row)
        );

        CREATE TABLE IF NOT EXISTS publication_confirmations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_id INTEGER NOT NULL REFERENCES clients(id),
            confirmation_date TEXT NOT NULL,
            total_posts INTEGER NOT NULL,
            published_posts INTEGER NOT NULL,
            status TEXT NOT NULL,
            comment TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(client_id, confirmation_date)
        );

        CREATE TABLE IF NOT EXISTS client_results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_id INTEGER NOT NULL REFERENCES clients(id),
            period_start TEXT NOT NULL,
            period_end TEXT NOT NULL,
            responses_count INTEGER NOT NULL,
            leads_count INTEGER NOT NULL,
            comment TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS weekly_stats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_id INTEGER NOT NULL REFERENCES clients(id),
            week_start TEXT NOT NULL,
            week_end TEXT NOT NULL,
            total_views INTEGER NOT NULL DEFAULT 0,
            views INTEGER NOT NULL DEFAULT 0,
            likes INTEGER NOT NULL DEFAULT 0,
            replies INTEGER NOT NULL DEFAULT 0,
            reposts INTEGER NOT NULL DEFAULT 0,
            quotes INTEGER NOT NULL DEFAULT 0,
            new_followers INTEGER NOT NULL DEFAULT 0,
            telegram_clicks INTEGER NOT NULL DEFAULT 0,
            best_post TEXT,
            manager_comment TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(client_id, week_start)
        );

        CREATE TABLE IF NOT EXISTS client_baseline (
            client_id INTEGER PRIMARY KEY REFERENCES clients(id),
            total_views INTEGER NOT NULL DEFAULT 0,
            threads_followers INTEGER NOT NULL DEFAULT 0,
            telegram_followers INTEGER NOT NULL DEFAULT 0,
            weekly_leads INTEGER NOT NULL DEFAULT 0,
            overview_file_id TEXT NOT NULL,
            content_file_id TEXT NOT NULL,
            telegram_file_id TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS service_acts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_id INTEGER NOT NULL REFERENCES clients(id),
            period_start TEXT NOT NULL,
            period_end TEXT NOT NULL,
            act_number TEXT NOT NULL,
            services_text TEXT NOT NULL,
            amount INTEGER NOT NULL DEFAULT 0,
            results_json TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'draft',
            draft_file_id TEXT,
            signed_file_id TEXT,
            sent_at TEXT,
            signed_at TEXT,
            signer_name TEXT,
            signer_telegram_id INTEGER,
            signer_telegram_username TEXT,
            remarks TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(client_id, period_start, period_end)
        );

        CREATE TABLE IF NOT EXISTS client_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_id INTEGER NOT NULL REFERENCES clients(id),
            event_type TEXT NOT NULL,
            payload_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS client_consents (
            client_id INTEGER PRIMARY KEY REFERENCES clients(id),
            signer_name TEXT NOT NULL,
            telegram_id INTEGER NOT NULL,
            telegram_username TEXT,
            contract_file_id TEXT NOT NULL,
            policy_file_id TEXT NOT NULL,
            accepted_at TEXT NOT NULL,
            contract_accepted_at TEXT,
            pd_consent_at TEXT
        );

        CREATE TABLE IF NOT EXISTS weekly_content_status (
            client_id INTEGER NOT NULL REFERENCES clients(id),
            week_start TEXT NOT NULL,
            content_done_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(client_id, week_start)
        );
        """
        async with self.connect() as conn:
            await conn.executescript(schema)
            client_columns = {row[1] for row in await (await conn.execute("PRAGMA table_info(clients)")).fetchall()}
            if "publish_mode" not in client_columns:
                await conn.execute("ALTER TABLE clients ADD COLUMN publish_mode TEXT NOT NULL DEFAULT 'client'")
            if "track_telegram" not in client_columns:
                await conn.execute("ALTER TABLE clients ADD COLUMN track_telegram INTEGER NOT NULL DEFAULT 0")

            if "contract_file_id" not in client_columns:
                await conn.execute("ALTER TABLE clients ADD COLUMN contract_file_id TEXT")
            if "policy_file_id" not in client_columns:
                await conn.execute("ALTER TABLE clients ADD COLUMN policy_file_id TEXT")
            if "services" not in client_columns:
                await conn.execute("ALTER TABLE clients ADD COLUMN services TEXT")
            if "service_price" not in client_columns:
                await conn.execute("ALTER TABLE clients ADD COLUMN service_price INTEGER")
            if "billing_start" not in client_columns:
                await conn.execute("ALTER TABLE clients ADD COLUMN billing_start TEXT")
            if "legal_name" not in client_columns:
                await conn.execute("ALTER TABLE clients ADD COLUMN legal_name TEXT")
            for column, definition in {
                "signer_name": "TEXT",
                "customer_type": "TEXT",
                "customer_inn": "TEXT",
                "customer_tax_status": "TEXT",
                "customer_ogrn": "TEXT",
                "customer_kpp": "TEXT",
                "customer_address": "TEXT",
                "customer_email": "TEXT",
                "customer_phone": "TEXT",
                "signer_authority": "TEXT",
            }.items():
                if column not in client_columns:
                    await conn.execute(f"ALTER TABLE clients ADD COLUMN {column} {definition}")
            if "contract_version" not in client_columns:
                await conn.execute("ALTER TABLE clients ADD COLUMN contract_version TEXT")
            if "policy_version" not in client_columns:
                await conn.execute("ALTER TABLE clients ADD COLUMN policy_version TEXT")

            consent_columns = {row[1] for row in await (await conn.execute("PRAGMA table_info(client_consents)")).fetchall()}
            if "contract_accepted_at" not in consent_columns:
                await conn.execute("ALTER TABLE client_consents ADD COLUMN contract_accepted_at TEXT")
            if "pd_consent_at" not in consent_columns:
                await conn.execute("ALTER TABLE client_consents ADD COLUMN pd_consent_at TEXT")

            baseline_columns = {row[1] for row in await (await conn.execute("PRAGMA table_info(client_baseline)")).fetchall()}
            if "total_views" not in baseline_columns:
                await conn.execute("ALTER TABLE client_baseline ADD COLUMN total_views INTEGER NOT NULL DEFAULT 0")

            daily_post_columns = {row[1] for row in await (await conn.execute("PRAGMA table_info(daily_posts)")).fetchall()}
            if "image_url" not in daily_post_columns:
                await conn.execute("ALTER TABLE daily_posts ADD COLUMN image_url TEXT")

            weekly_columns = {row[1] for row in await (await conn.execute("PRAGMA table_info(weekly_stats)")).fetchall()}
            for column, definition in {
                "total_views": "INTEGER NOT NULL DEFAULT 0",
                "threads_followers": "INTEGER NOT NULL DEFAULT 0",
                "telegram_followers": "INTEGER NOT NULL DEFAULT 0",
                "applications": "INTEGER NOT NULL DEFAULT 0",
                "overview_file_id": "TEXT",
                "content_file_id": "TEXT",
                "telegram_file_id": "TEXT",
            }.items():
                if column not in weekly_columns:
                    await conn.execute(f"ALTER TABLE weekly_stats ADD COLUMN {column} {definition}")
            await conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                ("embedded_schema_v1", datetime.utcnow().isoformat()),
            )
            await conn.commit()
            # Idempotent migration: the original account remains the document owner.
            columns = {r[1] for r in await (await conn.execute("PRAGMA table_info(clients)")).fetchall()}
            if "posts_audience" not in columns:
                await conn.execute("ALTER TABLE clients ADD COLUMN posts_audience TEXT NOT NULL DEFAULT 'responsible'")
            if "responsible_id" not in columns:
                await conn.execute("ALTER TABLE clients ADD COLUMN responsible_id INTEGER")
            await conn.executescript("""
                CREATE TABLE IF NOT EXISTS client_members (
                    client_id INTEGER NOT NULL REFERENCES clients(id),
                    telegram_id INTEGER NOT NULL,
                    display_name TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(client_id, telegram_id)
                );
                CREATE TABLE IF NOT EXISTS post_deliveries (
                    client_id INTEGER NOT NULL, day TEXT NOT NULL,
                    telegram_id INTEGER NOT NULL, source_row INTEGER NOT NULL,
                    PRIMARY KEY(client_id, day, telegram_id, source_row)
                );
            """)
            await conn.execute("INSERT OR IGNORE INTO client_members(client_id,telegram_id) SELECT id,telegram_id FROM clients WHERE telegram_id IS NOT NULL")
            await conn.execute("UPDATE clients SET responsible_id=telegram_id WHERE responsible_id IS NULL AND telegram_id IS NOT NULL")
            await conn.commit()
            required = {
                "clients", "daily_posts", "publication_confirmations",
                "client_results", "weekly_stats", "client_baseline", "service_acts", "client_events", "client_consents",
                "weekly_content_status",
            }
            rows = await (await conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )).fetchall()
            present = {row[0] for row in rows}
            missing = required - present
            if missing:
                raise RuntimeError(f"Database schema initialization failed: {sorted(missing)}")

    @staticmethod
    def normalize_threads(value: str) -> str:
        return value.strip().lstrip("@").lower()

    @staticmethod
    def normalize_telegram(value: str | None) -> str | None:
        if not value:
            return None
        value = value.strip()
        if value == "-":
            return None
        for prefix in ("https://t.me/", "http://t.me/", "t.me/"):
            if value.lower().startswith(prefix):
                value = value[len(prefix):]
                break
        value = value.strip().lstrip("@").split("?")[0].strip("/")
        return value or None

    async def create_client(self, name: str, threads_username: str, telegram_username: str | None, publish_mode: str = "client", services: str | None = None, service_price: int | None = None, billing_start: str | None = None, track_telegram: bool = False) -> aiosqlite.Row:
        threads = self.normalize_threads(threads_username)
        telegram = self.normalize_telegram(telegram_username)
        invite_code = secrets.token_urlsafe(10)
        publish_mode = publish_mode if publish_mode in {"client", "team"} else "client"
        now = datetime.utcnow().isoformat()
        async with self.connect() as conn:
            try:
                cur = await conn.execute(
                    """
                    INSERT INTO clients(name, threads_username_normalized, telegram_username, invite_code, publish_mode, services, service_price, billing_start, track_telegram, is_active, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (name.strip(), threads, telegram, invite_code, publish_mode, (services or "").strip() or None, service_price, billing_start, int(track_telegram), now, now),
                )
                await conn.commit()
            except aiosqlite.IntegrityError as exc:
                raise ValueError("Активный клиент с таким Threads username уже существует") from exc
            row = await (await conn.execute("SELECT * FROM clients WHERE id = ?", (cur.lastrowid,))).fetchone()
            return row


    async def update_client_terms(self, client_id: int, services: str, service_price: int, billing_start: str) -> None:
        now = datetime.utcnow().isoformat()
        async with self.connect() as conn:
            await conn.execute(
                """UPDATE clients
                   SET services = ?, service_price = ?, billing_start = ?,
                       contract_file_id = NULL, policy_file_id = NULL,
                       contract_version = NULL, policy_version = NULL,
                       updated_at = ?
                   WHERE id = ?""",
                ((services or "").strip() or None, int(service_price), billing_start, now, client_id),
            )
            await conn.execute("DELETE FROM client_consents WHERE client_id = ?", (client_id,))
            await conn.commit()

    async def list_clients(self, active_only: bool = True):
        q = "SELECT * FROM clients"
        params: tuple[Any, ...] = ()
        if active_only:
            q += " WHERE is_active = 1"
        q += " ORDER BY name COLLATE NOCASE"
        async with self.connect() as conn:
            return await (await conn.execute(q, params)).fetchall()

    async def get_client(self, client_id: int):
        async with self.connect() as conn:
            return await (await conn.execute("SELECT * FROM clients WHERE id = ?", (client_id,))).fetchone()

    async def set_track_telegram(self, client_id: int, enabled: bool):
        async with self.connect() as conn:
            await conn.execute("UPDATE clients SET track_telegram=? WHERE id=?", (int(enabled), client_id))
            await conn.commit()

    async def get_client_by_tg(self, telegram_id: int):
        async with self.connect() as conn:
            return await (await conn.execute("SELECT c.* FROM clients c JOIN client_members m ON m.client_id=c.id WHERE m.telegram_id = ? AND c.is_active = 1", (telegram_id,))).fetchone()

    async def get_client_by_topic(self, topic_id: int):
        async with self.connect() as conn:
            return await (await conn.execute("SELECT * FROM clients WHERE topic_id = ? AND is_active = 1", (topic_id,))).fetchone()

    async def bind_client(self, invite_code: str, telegram_id: int, display_name: str = ""):
        async with self.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            row = await (await conn.execute("SELECT * FROM clients WHERE invite_code=? AND is_active=1", (invite_code,))).fetchone()
            if not row:
                return None
            other = await (await conn.execute("SELECT c.id FROM client_members m JOIN clients c ON c.id=m.client_id WHERE m.telegram_id=? AND c.is_active=1 AND c.id<>?", (telegram_id,row['id']))).fetchone()
            if other:
                raise ValueError("Этот Telegram уже подключён к другому активному клиенту. Обратитесь к менеджеру; существующее подключение сохранено.")
            await conn.execute("INSERT INTO client_members(client_id,telegram_id,display_name) VALUES(?,?,?) ON CONFLICT(client_id,telegram_id) DO UPDATE SET display_name=excluded.display_name", (row['id'],telegram_id,display_name))
            await conn.execute("UPDATE clients SET telegram_id=COALESCE(telegram_id,?), responsible_id=COALESCE(responsible_id,?) WHERE id=?", (telegram_id,telegram_id,row['id']))
            await conn.commit()
            return await (await conn.execute("SELECT * FROM clients WHERE id=?", (row['id'],))).fetchone()

    async def list_members(self, client_id):
        async with self.connect() as conn:
            return await (await conn.execute("SELECT * FROM client_members WHERE client_id=? ORDER BY telegram_id", (client_id,))).fetchall()

    async def set_posts_audience(self, client_id, audience):
        if audience not in {"all", "responsible"}:
            raise ValueError("Неизвестный режим")
        async with self.connect() as conn:
            await conn.execute("UPDATE clients SET posts_audience=? WHERE id=?", (audience,client_id))
            await conn.commit()

    async def set_responsible(self, client_id, telegram_id):
        async with self.connect() as conn:
            member = await (await conn.execute("SELECT 1 FROM client_members WHERE client_id=? AND telegram_id=?", (client_id,telegram_id))).fetchone()
            if not member:
                raise ValueError("Участник не найден")
            await conn.execute("UPDATE clients SET responsible_id=? WHERE id=?", (telegram_id,client_id))
            await conn.commit()

    async def remove_member(self, client_id, telegram_id):
        async with self.connect() as conn:
            c = await (await conn.execute("SELECT * FROM clients WHERE id=?", (client_id,))).fetchone()
            if telegram_id in (c['telegram_id'], c['responsible_id']):
                raise ValueError("Нельзя удалить владельца документов или текущего ответственного.")
            await conn.execute("DELETE FROM client_members WHERE client_id=? AND telegram_id=?", (client_id,telegram_id))
            await conn.commit()

    async def post_delivered(self, client_id, day, telegram_id, source_row):
        async with self.connect() as conn:
            return bool(await (await conn.execute("SELECT 1 FROM post_deliveries WHERE client_id=? AND day=? AND telegram_id=? AND source_row=?", (client_id,day,telegram_id,source_row))).fetchone())

    async def mark_post_delivered(self, client_id, day, telegram_id, source_row):
        async with self.connect() as conn:
            await conn.execute("INSERT OR IGNORE INTO post_deliveries VALUES(?,?,?,?)", (client_id,day,telegram_id,source_row))
            await conn.commit()

    async def update_client_links(self, client_id: int, *, sheet_url: str | None = None, content_plan_url: str | None = None):
        fields, values = [], []
        if sheet_url is not None:
            fields.append("sheet_url = ?"); values.append(sheet_url)
        if content_plan_url is not None:
            fields.append("content_plan_url = ?"); values.append(content_plan_url)
        fields.append("updated_at = ?"); values.append(datetime.utcnow().isoformat())
        values.append(client_id)
        async with self.connect() as conn:
            cur = await conn.execute(f"UPDATE clients SET {', '.join(fields)} WHERE id = ?", tuple(values))
            if cur.rowcount == 0:
                await conn.rollback()
                raise LookupError("Клиент больше не существует в текущей базе")
            await conn.commit()

    async def set_topic(self, client_id: int, topic_id: int):
        async with self.connect() as conn:
            await conn.execute("UPDATE clients SET topic_id = ?, updated_at = ? WHERE id = ?", (topic_id, datetime.utcnow().isoformat(), client_id))
            await conn.commit()

    async def archive_client(self, client_id: int):
        async with self.connect() as conn:
            cur = await conn.execute(
                "UPDATE clients SET is_active = 0, updated_at = ? WHERE id = ?",
                (datetime.utcnow().isoformat(), client_id),
            )
            if cur.rowcount == 0:
                await conn.rollback()
                raise LookupError("Клиент не найден")
            await conn.commit()

    async def restore_client(self, client_id: int):
        async with self.connect() as conn:
            row = await (await conn.execute(
                "SELECT * FROM clients WHERE id = ?",
                (client_id,),
            )).fetchone()
            if not row:
                raise LookupError("Клиент не найден")
            if row["is_active"]:
                return row
            try:
                await conn.execute(
                    "UPDATE clients SET is_active = 1, updated_at = ? WHERE id = ?",
                    (datetime.utcnow().isoformat(), client_id),
                )
                await conn.commit()
            except aiosqlite.IntegrityError as exc:
                await conn.rollback()
                raise ValueError(
                    "Нельзя восстановить: уже есть активный клиент с таким Threads username"
                ) from exc
            return await (await conn.execute(
                "SELECT * FROM clients WHERE id = ?",
                (client_id,),
            )).fetchone()

    async def save_posts(self, client_id: int, post_date: str, posts: list[dict[str, str]]) -> list[aiosqlite.Row]:
        async with self.connect() as conn:
            for idx, post in enumerate(posts):
                await conn.execute(
                    """INSERT INTO daily_posts(client_id, post_date, slot, body, image_url, source_row, sent_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(client_id, post_date, source_row) DO UPDATE SET
                        slot=excluded.slot,
                        body=excluded.body,
                        image_url=excluded.image_url""",
                    (client_id, post_date, post.get("time"), post["text"], post.get("image_url") or None, int(post.get("source_row", idx)), datetime.utcnow().isoformat()),
                )
            await conn.commit()
            return await (await conn.execute("SELECT * FROM daily_posts WHERE client_id=? AND post_date=? ORDER BY slot", (client_id, post_date))).fetchall()

    async def count_posts_for_day(self, client_id: int, post_date: str) -> int:
        async with self.connect() as conn:
            row = await (await conn.execute(
                "SELECT COUNT(*) AS cnt FROM daily_posts WHERE client_id=? AND post_date=?",
                (client_id, post_date),
            )).fetchone()
            return int(row["cnt"] or 0)


    async def posts_sent(self, client_id: int, post_date: str) -> bool:
        async with self.connect() as conn:
            row = await (await conn.execute("SELECT 1 FROM post_deliveries WHERE client_id=? AND day=? LIMIT 1", (client_id, post_date))).fetchone()
            return bool(row)

    async def save_publication_confirmation(self, client_id: int, day: str, total: int, published: int, status: str, comment: str | None = None):
        async with self.connect() as conn:
            await conn.execute(
                """INSERT INTO publication_confirmations(client_id, confirmation_date, total_posts, published_posts, status, comment, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(client_id, confirmation_date) DO UPDATE SET total_posts=excluded.total_posts, published_posts=excluded.published_posts, status=excluded.status, comment=excluded.comment, created_at=excluded.created_at""",
                (client_id, day, total, published, status, comment, datetime.utcnow().isoformat()),
            )
            await conn.commit()

    async def save_client_result(self, client_id: int, start: str, end: str, responses: int, leads: int, comment: str | None):
        async with self.connect() as conn:
            await conn.execute(
                """INSERT INTO client_results(client_id, period_start, period_end, responses_count, leads_count, comment, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (client_id, start, end, responses, leads, comment, datetime.utcnow().isoformat()),
            )
            await conn.commit()

    async def save_weekly_stats(self, client_id: int, week_start: str, week_end: str, data: dict[str, Any]):
        async with self.connect() as conn:
            await conn.execute(
                """INSERT INTO weekly_stats(client_id, week_start, week_end, views, likes, replies, reposts, quotes, new_followers, telegram_clicks, best_post, manager_comment, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(client_id, week_start) DO UPDATE SET week_end=excluded.week_end, views=excluded.views, likes=excluded.likes, replies=excluded.replies, reposts=excluded.reposts, quotes=excluded.quotes, new_followers=excluded.new_followers, telegram_clicks=excluded.telegram_clicks, best_post=excluded.best_post, manager_comment=excluded.manager_comment, updated_at=excluded.updated_at""",
                (client_id, week_start, week_end, data["views"], data["likes"], data["replies"], data["reposts"], data["quotes"], data["new_followers"], data["telegram_clicks"], data.get("best_post"), data.get("manager_comment"), datetime.utcnow().isoformat(), datetime.utcnow().isoformat()),
            )
            await conn.commit()

    async def save_baseline(self, client_id: int, data: dict[str, Any]):
        now = datetime.utcnow().isoformat()
        async with self.connect() as conn:
            await conn.execute(
                """INSERT INTO client_baseline(client_id, total_views, threads_followers, telegram_followers, weekly_leads, overview_file_id, content_file_id, telegram_file_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(client_id) DO UPDATE SET total_views=excluded.total_views, threads_followers=excluded.threads_followers, telegram_followers=excluded.telegram_followers, weekly_leads=excluded.weekly_leads, overview_file_id=excluded.overview_file_id, content_file_id=excluded.content_file_id, telegram_file_id=excluded.telegram_file_id, updated_at=excluded.updated_at""",
                (client_id, data["total_views"], data["threads_followers"], data["telegram_followers"], data["weekly_leads"], data["overview_file_id"], _encode_file_ids(data["content_file_id"]), data.get("telegram_file_id"), now, now),
            )
            await conn.commit()

    async def get_baseline(self, client_id: int):
        async with self.connect() as conn:
            return await (await conn.execute("SELECT * FROM client_baseline WHERE client_id=?", (client_id,))).fetchone()

    async def clients_missing_baseline(self):
        async with self.connect() as conn:
            return await (await conn.execute("""SELECT c.* FROM clients c LEFT JOIN client_baseline b ON b.client_id=c.id WHERE c.is_active=1 AND b.client_id IS NULL ORDER BY c.name COLLATE NOCASE""")).fetchall()

    async def save_weekly_analytics(self, client_id: int, week_start: str, week_end: str, data: dict[str, Any]):
        now = datetime.utcnow().isoformat()
        async with self.connect() as conn:
            await conn.execute(
                """INSERT INTO weekly_stats(client_id, week_start, week_end, total_views, views, likes, replies, reposts, quotes, new_followers, telegram_clicks, best_post, manager_comment, created_at, updated_at, threads_followers, telegram_followers, applications, overview_file_id, content_file_id, telegram_file_id)
                VALUES (?, ?, ?, ?, ?, 0, 0, 0, 0, 0, 0, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(client_id, week_start) DO UPDATE SET week_end=excluded.week_end, total_views=excluded.total_views, views=excluded.views, threads_followers=excluded.threads_followers, telegram_followers=excluded.telegram_followers, applications=excluded.applications, overview_file_id=excluded.overview_file_id, content_file_id=excluded.content_file_id, telegram_file_id=excluded.telegram_file_id, updated_at=excluded.updated_at""",
                (client_id, week_start, week_end, data["total_views"], data["views"], now, now, data["threads_followers"], data["telegram_followers"], data["applications"], data["overview_file_id"], _encode_file_ids(data["content_file_id"]), data.get("telegram_file_id")),
            )
            await conn.commit()

    async def get_weekly_history(self, client_id: int, limit: int = 12):
        async with self.connect() as conn:
            return await (await conn.execute(
                "SELECT * FROM weekly_stats WHERE client_id=? ORDER BY week_start DESC LIMIT ?",
                (client_id, limit),
            )).fetchall()

    async def move_statistics_week(self, client_id, source, target, expected_updated_at):
        from datetime import date, timedelta
        start = date.fromisoformat(target)
        if start.weekday() != 0:
            raise ValueError("Укажите понедельник нужной недели.")
        if source == target:
            raise ValueError("Эта статистика уже относится к выбранной неделе.")
        async with self.connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            row = await (await conn.execute("SELECT * FROM weekly_stats WHERE client_id=? AND week_start=?", (client_id, source))).fetchone()
            if not row or row["updated_at"] != expected_updated_at:
                raise ValueError("Запись изменилась. Откройте выбор недели заново.")
            exists = await (await conn.execute("SELECT 1 FROM weekly_stats WHERE client_id=? AND week_start=?", (client_id, target))).fetchone()
            if exists:
                raise ValueError("На выбранную неделю уже есть статистика. Перенос отменён, обе записи сохранены.")
            await conn.execute("UPDATE weekly_stats SET week_start=?,week_end=?,updated_at=? WHERE client_id=? AND week_start=?", (target,(start+timedelta(days=6)).isoformat(),datetime.utcnow().isoformat(),client_id,source))
            # Recompute changes from cumulative snapshots; leave legacy rows intact.
            baseline = await (await conn.execute("SELECT total_views FROM client_baseline WHERE client_id=?",(client_id,))).fetchone()
            previous = int(baseline["total_views"] or 0) if baseline else 0
            history = await (await conn.execute("SELECT week_start,total_views,overview_file_id FROM weekly_stats WHERE client_id=? ORDER BY week_start",(client_id,))).fetchall()
            for item in history:
                if item["overview_file_id"] is None and not item["total_views"]:
                    continue
                current = int(item["total_views"] or 0)
                if item["week_start"] >= min(source, target):
                    await conn.execute("UPDATE weekly_stats SET views=? WHERE client_id=? AND week_start=?",(current-previous,client_id,item["week_start"]))
                previous = current
            await conn.commit()
        await self.log_event(client_id,"statistics_week_corrected",{"from":source,"to":target,"previous_record":dict(row)})

    async def has_weekly_stats(self, client_id: int, week_start: str) -> bool:
        async with self.connect() as conn:
            row = await (await conn.execute(
                "SELECT 1 FROM weekly_stats WHERE client_id=? AND week_start=? LIMIT 1",
                (client_id, week_start),
            )).fetchone()
            return bool(row)

    async def weekly_content_done(self, client_id: int, week_start: str) -> bool:
        async with self.connect() as conn:
            row = await (await conn.execute(
                "SELECT 1 FROM weekly_content_status WHERE client_id=? AND week_start=? LIMIT 1",
                (client_id, week_start),
            )).fetchone()
            return bool(row)

    async def mark_weekly_content_done(self, client_id: int, week_start: str) -> None:
        now = datetime.utcnow().isoformat()
        async with self.connect() as conn:
            await conn.execute(
                """INSERT INTO weekly_content_status(client_id, week_start, content_done_at, updated_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(client_id, week_start) DO UPDATE SET
                       content_done_at=excluded.content_done_at,
                       updated_at=excluded.updated_at""",
                (client_id, week_start, now, now),
            )
            await conn.commit()

    async def previous_total_views(self, client_id: int) -> int:
        totals = await self.previous_account_totals(client_id)
        return totals["total_views"]

    async def previous_account_totals(self, client_id: int) -> dict[str, int]:
        async with self.connect() as conn:
            baseline = await (await conn.execute(
                """SELECT total_views, threads_followers, telegram_followers
                   FROM client_baseline
                   WHERE client_id=?""",
                (client_id,),
            )).fetchone()

            result = {
                "total_views": int(baseline["total_views"] or 0) if baseline else 0,
                "threads_followers": int(baseline["threads_followers"] or 0) if baseline else 0,
                "telegram_followers": int(baseline["telegram_followers"] or 0) if baseline else 0,
            }

            # Old weekly rows sometimes contain zeros because cumulative values
            # were not recorded by the legacy form. Resolve every metric separately
            # so one valid field cannot force the other fields back to zero.
            for field in ("total_views", "threads_followers", "telegram_followers"):
                row = await (await conn.execute(
                    f"""SELECT {field}
                        FROM weekly_stats
                        WHERE client_id=? AND {field} IS NOT NULL AND {field} > 0
                        ORDER BY week_start DESC
                        LIMIT 1""",
                    (client_id,),
                )).fetchone()
                if row:
                    result[field] = int(row[field])

            return result


    async def previous_account_totals_before(self, client_id: int, week_start: str) -> dict[str, int]:
        async with self.connect() as conn:
            baseline = await (await conn.execute(
                """SELECT total_views, threads_followers, telegram_followers
                   FROM client_baseline WHERE client_id=?""",
                (client_id,),
            )).fetchone()

            result = {
                "total_views": int(baseline["total_views"] or 0) if baseline else 0,
                "threads_followers": int(baseline["threads_followers"] or 0) if baseline else 0,
                "telegram_followers": int(baseline["telegram_followers"] or 0) if baseline else 0,
            }

            for field in ("total_views", "threads_followers", "telegram_followers"):
                row = await (await conn.execute(
                    f"""SELECT {field}
                        FROM weekly_stats
                        WHERE client_id=? AND week_start < ?
                          AND {field} IS NOT NULL AND {field} > 0
                        ORDER BY week_start DESC
                        LIMIT 1""",
                    (client_id, week_start),
                )).fetchone()
                if row:
                    result[field] = int(row[field])

            return result


    async def get_client_screenshots(self, client_id: int) -> list[dict[str, str]]:
        show_telegram = tracks_telegram(await self.get_client(client_id))
        screenshots: list[dict[str, str]] = []
        seen: set[str] = set()

        def add(file_id, label):
            for item in _decode_file_ids(file_id):
                if item and item not in seen:
                    seen.add(item)
                    screenshots.append({"file_id": item, "label": label})

        async with self.connect() as conn:
            baseline = await (await conn.execute(
                """SELECT overview_file_id, content_file_id, telegram_file_id, created_at
                   FROM client_baseline
                   WHERE client_id=?""",
                (client_id,),
            )).fetchone()

            if baseline:
                add(baseline["overview_file_id"], "🚀 Старт проекта — Обзор")
                add(baseline["content_file_id"], "🚀 Старт проекта — Контент")
                if show_telegram:
                    add(baseline["telegram_file_id"], "🚀 Старт проекта — Telegram")

            rows = await (await conn.execute(
                """SELECT week_start, week_end, overview_file_id, content_file_id, telegram_file_id
                   FROM weekly_stats
                   WHERE client_id=?
                     AND (
                        overview_file_id IS NOT NULL
                        OR content_file_id IS NOT NULL
                        OR telegram_file_id IS NOT NULL
                     )
                   ORDER BY week_start ASC""",
                (client_id,),
            )).fetchall()

            for row in rows:
                period = f"{row['week_start']}–{row['week_end']}"
                add(row["overview_file_id"], f"📊 {period} — Обзор")
                add(row["content_file_id"], f"📊 {period} — Контент")
                if show_telegram:
                    add(row["telegram_file_id"], f"📊 {period} — Telegram")

        return screenshots

    async def clients_missing_weekly_stats(self, week_start: str):
        async with self.connect() as conn:
            return await (await conn.execute("""SELECT c.* FROM clients c LEFT JOIN weekly_stats w ON w.client_id=c.id AND w.week_start=? WHERE c.is_active=1 AND w.id IS NULL ORDER BY c.name COLLATE NOCASE""", (week_start,))).fetchall()

    async def analytics(self, client_id: int) -> dict[str, Any]:
        async with self.connect() as conn:
            sent = (await (await conn.execute("SELECT COUNT(*) FROM daily_posts WHERE client_id=?", (client_id,))).fetchone())[0]
            published = (await (await conn.execute("SELECT COALESCE(SUM(published_posts),0) FROM publication_confirmations WHERE client_id=?", (client_id,))).fetchone())[0]
            responses, leads = await (await conn.execute("SELECT COALESCE(SUM(responses_count),0), COALESCE(SUM(leads_count),0) FROM client_results WHERE client_id=?", (client_id,))).fetchone()
            latest = await (await conn.execute("SELECT * FROM weekly_stats WHERE client_id=? ORDER BY week_start DESC LIMIT 1", (client_id,))).fetchone()
            baseline = await (await conn.execute("SELECT * FROM client_baseline WHERE client_id=?", (client_id,))).fetchone()
            return {"sent": sent, "published": published, "discipline": round((published / sent * 100), 1) if sent else 0, "responses": responses, "leads": leads, "latest": latest, "baseline": baseline}

    async def log_event(self, client_id: int, event_type: str, payload: dict[str, Any] | None = None) -> bool:
        """Write an event only for an existing client.

        Telegram can keep old inline cards after a Railway redeploy. If the database
        was recreated, callbacks from such cards must not crash the bot with a
        FOREIGN KEY error.
        """
        async with self.connect() as conn:
            exists = await (await conn.execute("SELECT 1 FROM clients WHERE id = ?", (client_id,))).fetchone()
            if not exists:
                return False
            await conn.execute(
                "INSERT INTO client_events(client_id, event_type, payload_json, created_at) VALUES (?, ?, ?, ?)",
                (client_id, event_type, json.dumps(payload or {}, ensure_ascii=False), datetime.utcnow().isoformat()),
            )
            await conn.commit()
            return True


    async def act_results(self, client_id: int, period_start: str, period_end: str) -> dict[str, int]:
        async with self.connect() as conn:
            # One weekly_stats row = one weekly analytics report.
            analytics_row = await (await conn.execute(
                """SELECT COUNT(*) AS cnt
                   FROM weekly_stats
                   WHERE client_id=? AND week_end >= ? AND week_start <= ?""",
                (client_id, period_start, period_end),
            )).fetchone()

            rows = await (await conn.execute(
                """SELECT * FROM weekly_stats
                   WHERE client_id=? AND week_end >= ? AND week_start <= ?
                   ORDER BY week_start ASC""",
                (client_id, period_start, period_end),
            )).fetchall()

            baseline = await (await conn.execute(
                "SELECT * FROM client_baseline WHERE client_id=?",
                (client_id,),
            )).fetchone()

            if rows:
                first = rows[0]
                last = rows[-1]

                # The period should start from the value before the first weekly
                # update whenever it can be reconstructed from that week's growth.
                first_total = int(first["total_views"] or 0)
                first_growth = int(first["views"] or 0)
                reconstructed_views = max(first_total - first_growth, 0)

                baseline_views = int(baseline["total_views"] or 0) if baseline else 0
                first_views = reconstructed_views if reconstructed_views > 0 else baseline_views

                # Followers are cumulative values. Prefer baseline for the first
                # period; otherwise use the first recorded weekly total.
                first_threads = int(baseline["threads_followers"] or 0) if baseline else int(first["threads_followers"] or 0)
                first_telegram = int(baseline["telegram_followers"] or 0) if baseline else int(first["telegram_followers"] or 0)

                end_views = int(last["total_views"] or 0)
                end_threads = int(last["threads_followers"] or 0)
                end_telegram = int(last["telegram_followers"] or 0)
            else:
                first_views = int(baseline["total_views"] or 0) if baseline else 0
                first_threads = int(baseline["threads_followers"] or 0) if baseline else 0
                first_telegram = int(baseline["telegram_followers"] or 0) if baseline else 0
                end_views = first_views
                end_threads = first_threads
                end_telegram = first_telegram

            return {
                # Prepared content is confirmed separately; never infer from deliveries.
                "analytics_count": int(analytics_row["cnt"] or 0),
                "has_period_statistics": bool(rows),
                "views_start": first_views,
                "views_end": end_views,
                "views_growth": end_views - first_views,
                "threads_start": first_threads,
                "threads_end": end_threads,
                "threads_growth": end_threads - first_threads,
                "telegram_start": first_telegram,
                "telegram_end": end_telegram,
                "telegram_growth": end_telegram - first_telegram,
            }


    async def save_service_act(
        self,
        client_id: int,
        period_start: str,
        period_end: str,
        services_text: str,
        amount: int,
        results: dict,
    ):
        import json
        now = datetime.utcnow().isoformat()
        act_number = f"{client_id}-{period_end.replace('-', '')}"
        async with self.connect() as conn:
            await conn.execute(
                """INSERT INTO service_acts(
                    client_id, period_start, period_end, act_number,
                    services_text, amount, results_json, status,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?)
                ON CONFLICT(client_id, period_start, period_end) DO UPDATE SET
                    services_text=excluded.services_text,
                    amount=excluded.amount,
                    results_json=excluded.results_json,
                    status='draft',
                    draft_file_id=NULL,
                    signed_file_id=NULL,
                    sent_at=NULL,
                    signed_at=NULL,
                    signer_name=NULL,
                    signer_telegram_id=NULL,
                    signer_telegram_username=NULL,
                    remarks=NULL,
                    updated_at=excluded.updated_at""",
                (
                    client_id, period_start, period_end, act_number,
                    services_text.strip(), int(amount), json.dumps(results, ensure_ascii=False),
                    now, now,
                ),
            )
            await conn.commit()
            return await (await conn.execute(
                "SELECT * FROM service_acts WHERE client_id=? AND period_start=? AND period_end=?",
                (client_id, period_start, period_end),
            )).fetchone()

    async def get_service_act(self, act_id: int):
        async with self.connect() as conn:
            return await (await conn.execute(
                "SELECT * FROM service_acts WHERE id=?",
                (act_id,),
            )).fetchone()

    async def get_service_act_for_period(self, client_id: int, period_start: str, period_end: str):
        async with self.connect() as conn:
            return await (await conn.execute(
                """SELECT * FROM service_acts
                   WHERE client_id=? AND period_start=? AND period_end=?""",
                (client_id, period_start, period_end),
            )).fetchone()

    async def set_service_act_sent(self, act_id: int, draft_file_id: str) -> None:
        now = datetime.utcnow().isoformat()
        async with self.connect() as conn:
            await conn.execute(
                """UPDATE service_acts
                   SET status='sent', draft_file_id=?, sent_at=?, updated_at=?
                   WHERE id=?""",
                (draft_file_id, now, now, act_id),
            )
            await conn.commit()

    async def sign_service_act(
        self,
        act_id: int,
        signer_name: str,
        telegram_id: int,
        telegram_username: str | None,
        signed_file_id: str | None = None,
    ) -> None:
        now = datetime.utcnow().isoformat()
        async with self.connect() as conn:
            await conn.execute(
                """UPDATE service_acts
                   SET status='signed', signed_file_id=?, signed_at=?,
                       signer_name=?, signer_telegram_id=?,
                       signer_telegram_username=?, remarks=NULL, updated_at=?
                   WHERE id=?""",
                (
                    signed_file_id, now, signer_name.strip(), telegram_id,
                    telegram_username, now, act_id,
                ),
            )
            await conn.commit()

    async def set_service_act_signed_file(self, act_id: int, signed_file_id: str) -> None:
        async with self.connect() as conn:
            await conn.execute(
                "UPDATE service_acts SET signed_file_id=?, updated_at=? WHERE id=?",
                (signed_file_id, datetime.utcnow().isoformat(), act_id),
            )
            await conn.commit()

    async def set_service_act_remarks(self, act_id: int, remarks: str) -> None:
        async with self.connect() as conn:
            await conn.execute(
                """UPDATE service_acts
                   SET status='remarks', remarks=?, updated_at=?
                   WHERE id=?""",
                (remarks.strip(), datetime.utcnow().isoformat(), act_id),
            )
            await conn.commit()

    async def set_client_documents(
        self,
        client_id: int,
        contract_file_id: str | None = None,
        policy_file_id: str | None = None,
        contract_version: str | None = None,
        policy_version: str | None = None,
        reset_acceptance: bool = True,
    ) -> None:
        async with self.connect() as conn:
            row = await (await conn.execute("SELECT * FROM clients WHERE id = ?", (client_id,))).fetchone()
            if not row:
                raise LookupError("Client not found")
            contract = contract_file_id if contract_file_id is not None else row["contract_file_id"]
            policy = policy_file_id if policy_file_id is not None else row["policy_file_id"]
            cver = contract_version if contract_version is not None else row["contract_version"]
            pver = policy_version if policy_version is not None else row["policy_version"]
            await conn.execute(
                """UPDATE clients
                   SET contract_file_id = ?, policy_file_id = ?,
                       contract_version = ?, policy_version = ?, updated_at = ?
                   WHERE id = ?""",
                (contract, policy, cver, pver, datetime.utcnow().isoformat(), client_id),
            )
            if reset_acceptance:
                await conn.execute("DELETE FROM client_consents WHERE client_id = ?", (client_id,))
            await conn.commit()

    async def save_client_legal_details(self, client_id: int, data: dict[str, Any]) -> None:
        fields = [
            "legal_name", "signer_name", "customer_type", "customer_inn",
            "customer_tax_status", "customer_ogrn", "customer_kpp",
            "customer_address", "customer_email", "customer_phone",
            "signer_authority",
        ]
        values = [data.get(field) for field in fields]
        async with self.connect() as conn:
            await conn.execute(
                """UPDATE clients SET
                    legal_name=?, signer_name=?, customer_type=?, customer_inn=?,
                    customer_tax_status=?, customer_ogrn=?, customer_kpp=?,
                    customer_address=?, customer_email=?, customer_phone=?,
                    signer_authority=?, contract_file_id=NULL, policy_file_id=NULL,
                    contract_version=NULL, policy_version=NULL, updated_at=?
                   WHERE id=?""",
                (*values, datetime.utcnow().isoformat(), client_id),
            )
            await conn.execute("DELETE FROM client_consents WHERE client_id=?", (client_id,))
            await conn.commit()

    async def set_client_legal_name(self, client_id: int, legal_name: str) -> None:
        async with self.connect() as conn:
            await conn.execute(
                "UPDATE clients SET legal_name = ?, updated_at = ? WHERE id = ?",
                (legal_name.strip(), datetime.utcnow().isoformat(), client_id),
            )
            await conn.commit()

    async def invalidate_client_documents(self, client_id: int) -> None:
        async with self.connect() as conn:
            await conn.execute(
                """UPDATE clients
                   SET contract_file_id = NULL, policy_file_id = NULL,
                       contract_version = NULL, policy_version = NULL,
                       updated_at = ?
                   WHERE id = ?""",
                (datetime.utcnow().isoformat(), client_id),
            )
            await conn.execute("DELETE FROM client_consents WHERE client_id = ?", (client_id,))
            await conn.commit()

    async def get_client_consent(self, client_id: int):
        async with self.connect() as conn:
            return await (await conn.execute(
                "SELECT * FROM client_consents WHERE client_id = ?",
                (client_id,),
            )).fetchone()

    async def save_contract_acceptance(
        self,
        client_id: int,
        signer_name: str,
        telegram_id: int,
        telegram_username: str | None,
        contract_file_id: str,
        policy_file_id: str,
    ) -> None:
        now = datetime.utcnow().isoformat()
        async with self.connect() as conn:
            await conn.execute(
                """
                INSERT INTO client_consents(
                    client_id, signer_name, telegram_id, telegram_username,
                    contract_file_id, policy_file_id, accepted_at,
                    contract_accepted_at, pd_consent_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT(client_id) DO UPDATE SET
                    signer_name=excluded.signer_name,
                    telegram_id=excluded.telegram_id,
                    telegram_username=excluded.telegram_username,
                    contract_file_id=excluded.contract_file_id,
                    policy_file_id=excluded.policy_file_id,
                    accepted_at=excluded.accepted_at,
                    contract_accepted_at=excluded.contract_accepted_at,
                    pd_consent_at=NULL
                """,
                (
                    client_id, signer_name.strip(), telegram_id, telegram_username,
                    contract_file_id, policy_file_id, now, now,
                ),
            )
            await conn.commit()

    async def save_pd_consent(self, client_id: int) -> None:
        async with self.connect() as conn:
            await conn.execute(
                "UPDATE client_consents SET pd_consent_at = ?, accepted_at = ? WHERE client_id = ?",
                (datetime.utcnow().isoformat(), datetime.utcnow().isoformat(), client_id),
            )
            await conn.commit()

    async def documents_fully_accepted(self, client_id: int) -> bool:
        row = await self.get_client_consent(client_id)
        return bool(row and row["contract_accepted_at"] and row["pd_consent_at"])
