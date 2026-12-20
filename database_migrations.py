from datetime import datetime, timezone


def ensure_column(connection, table, column, definition):
    columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
    if column not in columns:
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def migrate_support_requests(connection):
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS support_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT NOT NULL,
            customer_key TEXT NOT NULL DEFAULT '',
            message TEXT NOT NULL,
            created_at TEXT NOT NULL
                , notification_status TEXT NOT NULL DEFAULT 'pending',
                notified_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_support_requests_chat_created
            ON support_requests(chat_id, created_at);
        CREATE TABLE IF NOT EXISTS ai_call_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_key TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_ai_call_events_customer_created
            ON ai_call_events(customer_key, created_at);
        CREATE INDEX IF NOT EXISTS idx_ai_call_events_created
            ON ai_call_events(created_at);
    """)
    ensure_column(connection, "support_requests", "customer_key", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "support_requests", "notification_status", "TEXT NOT NULL DEFAULT 'pending'")
    ensure_column(connection, "support_requests", "notified_at", "TEXT")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_support_requests_customer_created "
        "ON support_requests(customer_key, created_at)"
    )


def migrate_customizations(connection, utc_now=None):
    if utc_now is None:
        utc_now = lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")

    connection.executescript("""
        CREATE TABLE IF NOT EXISTS customization_options (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE COLLATE NOCASE,
            category TEXT NOT NULL DEFAULT 'extra',
            price INTEGER,
            available INTEGER NOT NULL DEFAULT 1,
            is_test_data INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS product_customizations (
            product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
            option_id INTEGER NOT NULL REFERENCES customization_options(id) ON DELETE CASCADE,
            PRIMARY KEY(product_id, option_id)
        );
        CREATE TABLE IF NOT EXISTS order_item_customizations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_item_id INTEGER NOT NULL REFERENCES order_items(id) ON DELETE CASCADE,
            option_name TEXT NOT NULL,
            category TEXT NOT NULL,
            unit_price INTEGER,
            quantity INTEGER NOT NULL DEFAULT 1,
            line_charge INTEGER NOT NULL DEFAULT 0,
            uncertain_pricing INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_customizations_category ON customization_options(category, available);
        CREATE INDEX IF NOT EXISTS idx_product_customizations_option ON product_customizations(option_id);
        CREATE INDEX IF NOT EXISTS idx_order_item_customizations_item ON order_item_customizations(order_item_id);
    """)

    ensure_column(connection, "orders", "accepted_at", "TEXT")
    ensure_column(connection, "orders", "rejected_at", "TEXT")
    ensure_column(connection, "orders", "rejection_reason", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "orders", "prepared_at", "TEXT")
    ensure_column(connection, "orders", "ready_at", "TEXT")
    ensure_column(connection, "orders", "out_for_delivery_at", "TEXT")
    ensure_column(connection, "orders", "delivered_at", "TEXT")
    ensure_column(connection, "orders", "cancelled_at", "TEXT")
    ensure_column(connection, "orders", "general_note", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "orders", "confirmation_key", "TEXT")
    ensure_column(connection, "orders", "notification_pending", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(connection, "orders", "notification_attempts", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(connection, "orders", "notification_error", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "orders", "customer_chat_id", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "orders", "accepted_by", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "orders", "rejected_by", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "orders", "acceptance_notification_status", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "orders", "acceptance_notification_attempts", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(connection, "orders", "acceptance_notification_error", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "orders", "rejection_notification_status", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "orders", "rejection_notification_attempts", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(connection, "orders", "rejection_notification_error", "TEXT NOT NULL DEFAULT ''")

    ensure_column(connection, "order_items", "selected_extras_json", "TEXT NOT NULL DEFAULT '[]'")
    ensure_column(connection, "order_items", "removed_ingredients_json", "TEXT NOT NULL DEFAULT '[]'")
    ensure_column(connection, "order_items", "preparation_preferences_json", "TEXT NOT NULL DEFAULT '[]'")
    ensure_column(connection, "order_items", "packaging_preferences_json", "TEXT NOT NULL DEFAULT '[]'")
    ensure_column(connection, "order_items", "special_instructions", "TEXT NOT NULL DEFAULT ''")
    ensure_column(connection, "order_items", "customization_charge", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(connection, "order_items", "customization_uncertain", "INTEGER NOT NULL DEFAULT 0")

    try:
        connection.execute("DROP TRIGGER IF EXISTS prevent_duplicate_pending_status")
        connection.execute(
            "CREATE TRIGGER prevent_duplicate_pending_status "
            "BEFORE INSERT ON order_status_history "
            "WHEN EXISTS (SELECT 1 FROM order_status_history h WHERE h.order_id=NEW.order_id AND h.new_status=NEW.new_status) "
            "BEGIN SELECT RAISE(ABORT, 'duplicate status'); END"
        )
    except Exception:
        pass

    try:
        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_confirmation_key ON orders(confirmation_key) WHERE confirmation_key IS NOT NULL")
    except Exception:
        pass

    connection.executescript("""
        CREATE TABLE IF NOT EXISTS notification_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
            recipient TEXT NOT NULL,
            message TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'owner',
            attempts INTEGER NOT NULL DEFAULT 0,
            delivered INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            next_attempt_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
    """)
