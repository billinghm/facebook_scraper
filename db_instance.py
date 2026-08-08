import os
import sqlite3

from sqlalchemy import event
from sqlalchemy.engine import Engine

# Bind key + db file used by this app's models, whether running standalone
# or embedded. Computed relative to this file so both entry points resolve
# to the same physical database.
BIND_KEY = "facebook_scraper"
DB_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "instance", "marketplace.db"
).replace(os.sep, "/")

try:
    # Embedded in a portal: use the shared SQLAlchemy instance from the
    # project root, so all apps register models on the same db/app.
    from extensions import db
except ImportError:
    # Standalone: this package's own instance.
    from flask_sqlalchemy import SQLAlchemy
    db = SQLAlchemy()


@event.listens_for(Engine, "connect")
def _set_sqlite_pragmas(dbapi_connection, connection_record):
    if isinstance(dbapi_connection, sqlite3.Connection):
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.close()
