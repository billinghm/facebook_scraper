import os
import sys

# Allow `python app.py` to import this directory as the `facebook_scraper`
# package, the same name the portal imports it under (`apps.facebook_scraper`).
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flask import Flask

from facebook_scraper import facebook_bp
from facebook_scraper.db_instance import db, BIND_KEY, DB_PATH

# Standalone entry points (this app.py, tasks.py, or a scraper module run
# directly) load THIS app's own .env. The portal never imports this file — it
# loads its own .env — so the two stay isolated. Imported defensively so a
# missing python-dotenv can't break standalone startup.
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except ImportError:
    pass


def create_app():
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev")

    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    db_uri = os.environ.get("DATABASE_URL", f"sqlite:///{DB_PATH}")
    app.config["SQLALCHEMY_DATABASE_URI"] = db_uri
    app.config["SQLALCHEMY_BINDS"] = {BIND_KEY: db_uri}
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

    db.init_app(app)
    app.register_blueprint(facebook_bp)

    with app.app_context():
        db.create_all()
        # create_all() adds missing tables but never missing columns, so a
        # database created before a column was introduced needs this too.
        from facebook_scraper.models import ensure_schema
        ensure_schema()

    return app


app = create_app()

if __name__ == "__main__":
    app.run(debug=True)
