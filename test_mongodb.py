import os

import pytest
from dotenv import load_dotenv
from pymongo import MongoClient

load_dotenv()


@pytest.mark.skipif(not os.getenv("MONGODB_URI"), reason="MONGODB_URI is not configured")
def test_mongodb_atlas_connection_and_crud():
    client = MongoClient(
        os.environ["MONGODB_URI"],
        serverSelectionTimeoutMS=5000,
        connectTimeoutMS=5000,
    )
    try:
        server_info = client.server_info()
        assert isinstance(server_info, dict)

        database_name = os.getenv("MONGODB_DB_NAME", "ishmartshop")
        database = client[database_name]
        collection = database["connection_test"]
        marker = {"name": "ishmartshop", "purpose": "test"}
        collection.replace_one(marker, marker, upsert=True)
        assert collection.find_one(marker) is not None
        collection.delete_many(marker)
    finally:
        client.close()
