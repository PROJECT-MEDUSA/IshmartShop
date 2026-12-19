"""Optional MongoDB migration support; the primary application database is SQLite."""

import os
from typing import Optional

from pymongo import MongoClient
from pymongo.database import Database
from pymongo.errors import PyMongoError


class MongoUnavailableError(RuntimeError):
    pass


_client: Optional[MongoClient] = None
_database: Optional[Database] = None


def get_mongo_database() -> Database:
    """Return a process-shared synchronous PyMongo database."""
    global _client, _database
    uri = os.getenv("MONGODB_URI", "").strip()
    if not uri:
        raise MongoUnavailableError("MONGODB_URI is not configured")
    if _database is None:
        try:
            _client = MongoClient(
                uri,
                serverSelectionTimeoutMS=5000,
                connectTimeoutMS=5000,
                retryWrites=True,
            )
            _database = _client[os.getenv("MONGODB_DB_NAME", "ishmartshop")]
            _database.command("ping")
            ensure_indexes(_database)
        except PyMongoError as exc:
            _client = None
            _database = None
            raise MongoUnavailableError("MongoDB is unavailable") from exc
    return _database


def close_mongo_database():
    global _client, _database
    if _client is not None:
        _client.close()
    _client = None
    _database = None


def ensure_indexes(database: Database):
    database["categories"].create_index("name", unique=True)
    database["products"].create_index("name", unique=True, collation={"locale": "en", "strength": 2})
    database["products"].create_index([("archived", 1), ("available", 1), ("category", 1)])
    database["customers"].create_index("phone", unique=True)
    database["orders"].create_index("order_id", unique=True)
    orders = database["orders"]
    for index_name, index in orders.index_information().items():
        if index.get("key") == [("confirmation_key", 1)] and index.get("unique") and not index.get("partialFilterExpression"):
            orders.drop_index(index_name)
    orders.create_index(
        "confirmation_key",
        unique=True,
        partialFilterExpression={"confirmation_key": {"$type": "string"}},
    )
    database["orders"].create_index([("created_at", -1), ("status", 1)])
    database["orders"].create_index("customer_id")
    database["order_items"].create_index("order_id")
    database["order_status_history"].create_index([("order_id", 1), ("new_status", 1)])
    database["processed_webhook_events"].create_index("event_key", unique=True)
    database["processed_webhook_events"].create_index("processed_at", expireAfterSeconds=7 * 24 * 60 * 60)
    database["customization_options"].create_index("name", unique=True, collation={"locale": "en", "strength": 2})
    database["customization_options"].create_index([("category", 1), ("available", 1)])
    database["product_customizations"].create_index([("product_id", 1), ("option_id", 1)], unique=True)
    database["notification_queue"].create_index([("delivered", 1), ("next_attempt_at", 1)])
