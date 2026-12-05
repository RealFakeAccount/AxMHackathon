from flask import Flask


def create_app():
    from . import attendees, catalog, commerce, identity, promos, teams, transfers, webhooks
    from .common import install_errors
    from .db import db, install_database

    app = Flask(__name__)
    app.config.update(MAX_CONTENT_LENGTH=6 * 1024 * 1024, MAX_FORM_PARTS=12)
    install_database(app)
    install_errors(app)
    for module in (identity, teams, catalog, commerce, attendees, promos, transfers, webhooks):
        app.register_blueprint(module.bp, url_prefix="/api")

    @app.get("/api/health")
    def health():
        db().execute("SELECT 1 FROM schema_migrations LIMIT 1")
        return {"status": "ok"}

    return app
