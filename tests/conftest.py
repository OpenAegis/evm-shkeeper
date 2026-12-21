import os
from unittest.mock import MagicMock, patch

import pytest

# Required before importing app.config (COIN is resolved at import time).
os.environ.setdefault("WALLET", "ETH")

# Load config module before app package shadows it with the config dict.
import app.config  # noqa: F401, E402

_mock_flask_app = MagicMock()
_mock_w3 = MagicMock()
patch("app.token.make_provider", return_value=_mock_w3).start()
patch("app.create_app", return_value=_mock_flask_app).start()
patch("app.api.views.create_app", return_value=_mock_flask_app).start()
patch("app.api.views.Web3", return_value=MagicMock()).start()

import app  # noqa: F401, E402


# In-memory SQLite needs a single shared connection so the dedup table is
# visible across threads; the production engine options (NullPool) would hand
# every connection a fresh empty database.
def _sqlite_static_pool_hacks(app_, sa_url, options):
    import flask_sqlalchemy

    from app.db_import import db as _db

    original = flask_sqlalchemy.SQLAlchemy.apply_driver_hacks
    sa_url, options = original(_db, app_, sa_url, options)
    if sa_url.drivername == "sqlite" and sa_url.database in (None, ":memory:"):
        # Only a shared single connection can see one in-memory database.
        # File-backed test databases must use normal per-connection pooling —
        # sharing one connection across webhook worker threads corrupts
        # statement results.
        from sqlalchemy.pool import StaticPool

        options["poolclass"] = StaticPool
        options.setdefault("connect_args", {})["check_same_thread"] = False
    return sa_url, options


patch("app.db_import.db.apply_driver_hacks", _sqlite_static_pool_hacks).start()

# The production engine options layer is merged after apply_driver_hacks and
# targets mysql; adjust it so tests can use sqlite across threads.
from app.db_import import db as _db  # noqa: E402

_db._engine_options["connect_args"] = {"check_same_thread": False}
_db._engine_options.pop("isolation_level", None)
_db._engine_options.pop("poolclass", None)  # NullPool breaks shared-memory sqlite


@pytest.fixture(autouse=True)
def sqlite_app(tmp_path):
    """A real Flask app backed by a throwaway sqlite file, for tests that
    exercise the notification dedup layer or webhook endpoints. A file is
    needed (not :memory:) because flask-sqlalchemy 2.x hands every app
    context its own connection, and concurrent webhook worker threads must
    share one database."""
    from flask import Flask

    from app import db
    from app.config import config
    from app.models import Accounts, TxNotifications

    flask_app = Flask("sqlite-test")
    flask_app.config.from_mapping(config)
    flask_app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{tmp_path}/test.db"
    flask_app.config["TESTING"] = True
    db.init_app(flask_app)
    with flask_app.app_context():
        db.create_all()
    ctx = flask_app.app_context()
    ctx.push()
    yield flask_app
    db.session.remove()
    TxNotifications.query.delete()
    Accounts.query.delete()
    db.session.commit()
    db.session.remove()
    ctx.pop()


@pytest.fixture(autouse=True)
def reset_encryption_key():
    from app.encryption import Encryption

    Encryption.key = None
    yield
    Encryption.key = None


@pytest.fixture(autouse=True)
def reset_unlock_acc_cache():
    import app.unlock_acc as unlock_acc

    unlock_acc.acc_password = False
    yield
    unlock_acc.acc_password = False


@pytest.fixture
def ethereum_chain():
    from app.chains import CHAINS

    return CHAINS["ETH"]


@pytest.fixture
def arbitrum_chain():
    from app.chains import CHAINS

    return CHAINS["ARBETH"]
