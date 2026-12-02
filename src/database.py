from datetime import datetime, timedelta, timezone
import aiosqlite
import os
from dotenv import load_dotenv
import bcrypt

from src.membership import DEFAULT_PLANS, period_from_offset
from src.automation_config import AUTOMATION_SETTING_DEFAULTS
from src.legacy_migration import run_legacy_migration

async def init_db(db_path: str = None):
    load_dotenv()
    db_path = db_path or os.getenv("DB_PATH", "data/reservation.db")
    os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    conn = await aiosqlite.connect(db_path)
    conn.row_factory = aiosqlite.Row
    # WAL: 쓰는 도중에도 백업·점검 도구가 읽을 수 있고, 갑작스러운 종료에도 DB가 덜 깨진다.
    await conn.execute("PRAGMA journal_mode=WAL")
    await conn.execute("PRAGMA synchronous=NORMAL")
    await conn.execute("PRAGMA busy_timeout=5000")
    await setup_database(conn)
    return conn

async def _column_exists(conn: aiosqlite.Connection, table: str, column: str) -> bool:
    async with conn.execute(f"PRAGMA table_info({table})") as cursor:
        rows = await cursor.fetchall()
    return any(row["name"] == column for row in rows)

async def _migrate_users_table(conn: aiosqlite.Connection):
    columns = [
        ("email", "TEXT"),
        ("name", "TEXT"),
        ("phone", "TEXT"),
        ("custom_allowed_hours", "INTEGER"),
        ("custom_monthly_fee", "INTEGER"),
        ("created_at", "TEXT"),
        # 관리자가 임시 비밀번호를 발급하면 1 — 로그인 후 새 비밀번호를 설정할 때까지 다른 기능을 막는다
        ("must_change_password", "INTEGER NOT NULL DEFAULT 0"),
        # 비밀번호가 바뀌면 올려서 이전에 발급된 로그인 토큰을 무효화한다
        ("session_epoch", "INTEGER NOT NULL DEFAULT 0"),
        # 새벽(0~4시) 예약 허용 여부 (토큰 예약 시스템)
        ("dawn_allowed", "INTEGER NOT NULL DEFAULT 1"),
        # 마지막 접속 방식(app: 홈 화면 웹앱, mobile: 휴대폰 브라우저, pc)과 그 날짜(KST, YYYY-MM-DD)
        ("last_client", "TEXT"),
        ("last_client_at", "TEXT"),
        # 관리자 전용: 신청이 열릴 때마다 자동으로 충전되는 토큰 (0이면 안 함)
        ("open_charge_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ]
    for name, col_type in columns:
        if not await _column_exists(conn, table="users", column=name):
            await conn.execute(f"ALTER TABLE users ADD COLUMN {name} {col_type}")

async def _migrate_reservations_table(conn: aiosqlite.Connection):
    if not await _column_exists(conn, table="reservations", column="reservation_type"):
        await conn.execute(
            "ALTER TABLE reservations ADD COLUMN reservation_type TEXT NOT NULL DEFAULT 'monthly'"
        )

async def _migrate_subscriptions_table(conn: aiosqlite.Connection):
    if not await _column_exists(conn, table="subscriptions", column="cancellation_effective_period"):
        await conn.execute(
            "ALTER TABLE subscriptions ADD COLUMN cancellation_effective_period TEXT"
        )
    if not await _column_exists(conn, table="subscriptions", column="start_period"):
        await conn.execute(
            "ALTER TABLE subscriptions ADD COLUMN start_period TEXT"
        )
    await conn.execute(
        """
        UPDATE subscriptions
        SET start_period = (
            SELECT MIN(period) FROM billing_cycles bc
            WHERE bc.username = subscriptions.username
        )
        WHERE start_period IS NULL
        AND EXISTS (
            SELECT 1 FROM billing_cycles bc WHERE bc.username = subscriptions.username
        )
        """
    )
    await conn.execute(
        "UPDATE subscriptions SET start_period = ? WHERE start_period IS NULL",
        (period_from_offset(1),),
    )

async def setup_database(conn: aiosqlite.Connection):
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            username TEXT PRIMARY KEY NOT NULL,
            password TEXT NOT NULL,
            allowed_hours INTEGER NOT NULL,
            role TEXT NOT NULL
        )
    """)
    await _migrate_users_table(conn)

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS reservations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            reservation_day TEXT NOT NULL,
            time_index INTEGER NOT NULL,
            reservation_type TEXT NOT NULL DEFAULT 'monthly',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(reservation_day, time_index)
        );
    """)
    await _migrate_reservations_table(conn)

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS system_settings (
            key TEXT PRIMARY KEY NOT NULL,
            value TEXT
        );
    """)

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            allowed_hours INTEGER NOT NULL,
            monthly_price INTEGER NOT NULL DEFAULT 0,
            sort_order INTEGER NOT NULL DEFAULT 0
        );
    """)

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS subscriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            plan_id INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending_payment',
            auto_renew INTEGER NOT NULL DEFAULT 1,
            created_at TEXT,
            updated_at TEXT,
            FOREIGN KEY (username) REFERENCES users(username),
            FOREIGN KEY (plan_id) REFERENCES plans(id)
        );
    """)
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS billing_cycles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            period TEXT NOT NULL,
            plan_id INTEGER NOT NULL,
            amount INTEGER NOT NULL,
            billing_type TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            paid_at TEXT,
            confirmed_by TEXT,
            created_at TEXT,
            UNIQUE(username, period),
            FOREIGN KEY (username) REFERENCES users(username),
            FOREIGN KEY (plan_id) REFERENCES plans(id)
        );
    """)

    await _migrate_subscriptions_table(conn)

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS plan_change_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            new_plan_id INTEGER NOT NULL,
            effective_period TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT,
            FOREIGN KEY (username) REFERENCES users(username),
            FOREIGN KEY (new_plan_id) REFERENCES plans(id)
        );
    """)

    await conn.execute("""
        CREATE TABLE IF NOT EXISTS revoked_tokens (
            jti TEXT PRIMARY KEY NOT NULL,
            expires_at TEXT NOT NULL
        );
    """)

    # --- 토큰 시스템 (토큰은 최소 단위 1의 정수) ---
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS token_packs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            price_won INTEGER NOT NULL,
            tokens INTEGER NOT NULL,
            sort_order INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT
        );
    """)
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS token_purchases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            pack_id INTEGER,
            pack_name TEXT NOT NULL,
            price_won INTEGER NOT NULL,
            tokens INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT,
            confirmed_at TEXT,
            confirmed_by TEXT,
            memo TEXT,
            FOREIGN KEY (username) REFERENCES users(username)
        );
    """)
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS token_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            delta INTEGER NOT NULL,
            kind TEXT NOT NULL,
            ref_type TEXT,
            ref_id INTEGER,
            memo TEXT,
            created_at TEXT,
            created_by TEXT,
            FOREIGN KEY (username) REFERENCES users(username)
        );
    """)
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_token_ledger_user ON token_ledger(username, id)"
    )
    # 토큰 소멸·무료 프로모션 팩용 컬럼 (기존 DB 마이그레이션)
    for table, name, col_type in [
        ("token_ledger", "expires_at", "TEXT"),            # 지급분이 사라지는 시각 (NULL이면 소멸 없음)
        ("token_packs", "auto_confirm", "INTEGER NOT NULL DEFAULT 0"),  # 요청 즉시 지급
        ("token_packs", "expires_on", "TEXT"),             # 이 날짜(KST) 끝에 소멸 (NULL이면 기본 소멸 기간)
        ("token_packs", "audience", "TEXT NOT NULL DEFAULT 'all'"),     # all | free(자유이용 회원만)
        ("token_packs", "min_recent_spend", "INTEGER NOT NULL DEFAULT 0"),  # 최근 토큰 유효기간 안의 확정 충전액이 이 이상일 때만 살 수 있음 (0이면 제한 없음)
        ("token_purchases", "expires_on", "TEXT"),
        ("token_purchases", "deposit_name", "TEXT"),       # 같은 이름의 다른 회원이 대기 중일 때 입금자명으로 쓰게 안내하는 이름
    ]:
        if not await _column_exists(conn, table=table, column=name):
            await conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {col_type}")
    # 공지·이용 안내 (관리자 또는 에이전트 API로 작성)
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS notices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            body TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT 'notice',
            visibility TEXT NOT NULL DEFAULT 'members',
            pinned INTEGER NOT NULL DEFAULT 0,
            published INTEGER NOT NULL DEFAULT 0,
            created_at TEXT,
            updated_at TEXT,
            published_at TEXT,
            created_by TEXT
        );
    """)
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_notices_list ON notices(published, pinned, published_at)"
    )
    # 날짜 기반 예약 (토큰 시스템). 기존 reservations 테이블과는 완전히 분리돼 있다.
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS bookings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            booking_date TEXT NOT NULL,
            hour INTEGER NOT NULL,
            cost INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'active',
            refunded INTEGER NOT NULL DEFAULT 0,
            created_at TEXT,
            cancelled_at TEXT,
            created_by TEXT,
            FOREIGN KEY (username) REFERENCES users(username)
        );
    """)
    await conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_booking_slot ON bookings(booking_date, hour) WHERE status = 'active'"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_bookings_user ON bookings(username, booking_date)"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_token_purchases_status ON token_purchases(status, id)"
    )
    # 입금 알림 원문 보관 (iOS 단축어 → /api/deposit-notify). 파싱·자동 처리는 이 원문을 보고 나중에 붙인다.
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS deposit_notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            received_at TEXT NOT NULL,
            content_type TEXT,
            raw_body TEXT NOT NULL
        );
    """)
    # 자동 처리 결과 (confirmed:<구매 id> / manual:<구매 id> / no_match / ambiguous / unparsed)
    for name, col_type in [("result", "TEXT"), ("amount", "INTEGER"), ("depositor", "TEXT")]:
        if not await _column_exists(conn, "deposit_notifications", name):
            await conn.execute(f"ALTER TABLE deposit_notifications ADD COLUMN {name} {col_type}")

    # 회원 오류 신고 (설명 + 디버깅용 context JSON)
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS error_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            category TEXT NOT NULL,
            message TEXT NOT NULL,
            page TEXT,
            context TEXT,
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT NOT NULL
        );
    """)
    await conn.execute("CREATE INDEX IF NOT EXISTS idx_error_reports_status ON error_reports(status, id)")

    admin_password = os.getenv("ADMIN_PASSWORD")
    if admin_password:
        hashed_admin_password = bcrypt.hashpw(admin_password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
        await conn.execute(
            "INSERT OR IGNORE INTO users (username, password, allowed_hours, role) VALUES (?, ?, ?, ?)",
            ("admin", hashed_admin_password, 4, "admin")
        )

    settings_defaults = [
        ('reservation_enabled', 'true'),
        ('reservation_opens_at', None),
        ('last_cleared_for', None),
        ('current_access_period', None),
        ('last_free_reset_at', None),
        ('payment_guide', None),
        # 토큰 충전 메뉴를 회원에게 공개할지 (전환 전에는 꺼 둔다)
        ('token_charge_enabled', 'false'),
        # 예약 방식 전환 스위치: legacy(기존 월/자유이용) | token(날짜 기반 토큰 예약)
        ('reservation_mode', 'legacy'),
        # 충전한 토큰이 사용되지 않으면 사라지는 기간(개월)
        ('token_expiry_months', '3'),
        # 베타 모드에서 기존 월 예약을 매주 반복 적용할 달 (YYYY-MM)
        ('beta_month', ''),
        # 정식 토큰 예약으로 자동 전환할 시각 (KST). 이미 지났으면 배포 직후 바로 전환된다. 환경 변수 TOKEN_SWITCH_AT로 바꾸거나 비울 수 있다
        ('token_switch_at', os.getenv("TOKEN_SWITCH_AT", "2026-11-27T00:00:00+09:00")),
        # 에이전트가 공지를 올릴 때 쓰는 API 키의 해시 (평문은 저장하지 않는다)
        ('notice_api_key_hash', ''),
        *[(k, v) for k, v in AUTOMATION_SETTING_DEFAULTS.items()],
    ]
    for key, value in settings_defaults:
        await conn.execute(
            "INSERT OR IGNORE INTO system_settings (key, value) VALUES (?, ?)",
            (key, value)
        )

    # 11월 베타 안내 초안 (배포 후 관리자가 읽어보고 공개) — 한 번만 만든다
    from src.seed_notices import NOV_2026_BODY, NOV_2026_TITLE, SEED_KEY
    async with conn.execute("SELECT 1 FROM system_settings WHERE key = ?", (SEED_KEY,)) as cursor:
        seeded = await cursor.fetchone()
    if not seeded:
        now = datetime.now(timezone(timedelta(hours=9))).isoformat()
        await conn.execute(
            """INSERT INTO notices (title, body, category, visibility, pinned, published, created_at, updated_at, created_by)
               VALUES (?, ?, 'notice', 'members', 1, 0, ?, ?, 'system')""",
            (NOV_2026_TITLE, NOV_2026_BODY, now, now),
        )
        await conn.execute("INSERT INTO system_settings (key, value) VALUES (?, 'done')", (SEED_KEY,))

    from src.seed_notices import FIX_V2_KEY, FIX_V2_NEW, FIX_V2_OLD
    async with conn.execute("SELECT 1 FROM system_settings WHERE key = ?", (FIX_V2_KEY,)) as cursor:
        fixed = await cursor.fetchone()
    if not fixed:
        await conn.execute(
            "UPDATE notices SET body = replace(body, ?, ?) WHERE created_by = 'system' AND title = ?",
            (FIX_V2_OLD, FIX_V2_NEW, NOV_2026_TITLE),
        )
        await conn.execute("INSERT INTO system_settings (key, value) VALUES (?, 'done')", (FIX_V2_KEY,))

    from src.seed_notices import FIX_V3_KEY, FIX_V3_REPLACEMENTS
    async with conn.execute("SELECT 1 FROM system_settings WHERE key = ?", (FIX_V3_KEY,)) as cursor:
        fixed = await cursor.fetchone()
    if not fixed:
        for old_text, new_text in FIX_V3_REPLACEMENTS:
            await conn.execute(
                "UPDATE notices SET body = replace(body, ?, ?) WHERE created_by = 'system' AND title = ?",
                (old_text, new_text, NOV_2026_TITLE),
            )
        await conn.execute("INSERT INTO system_settings (key, value) VALUES (?, 'done')", (FIX_V3_KEY,))
    async with conn.execute("SELECT COUNT(*) FROM plans") as cursor:
        plan_count = (await cursor.fetchone())[0]
    if plan_count == 0:
        for plan in DEFAULT_PLANS:
            await conn.execute(
                "INSERT INTO plans (name, allowed_hours, monthly_price, sort_order) VALUES (?, ?, ?, ?)",
                (plan["name"], plan["allowed_hours"], plan["monthly_price"], plan["sort_order"]),
            )

    await run_legacy_migration(conn)
    await conn.commit()
