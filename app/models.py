from .db_import import db


class Settings(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80))
    value = db.Column(db.String(250))
    __table_args__ = (db.UniqueConstraint("id"),)


class Accounts(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    address = db.Column(db.String(70))
    crypto = db.Column(db.String(20))
    amount = db.Column(db.Numeric(precision=52, scale=26), default=0)
    last_update = db.Column(
        db.DateTime,
        default=db.func.current_timestamp(),
        onupdate=db.func.current_timestamp(),
    )
    status = db.Column(db.String(10))
    type = db.Column(db.String(30))
    __table_args__ = (db.UniqueConstraint("id"),)


class Wallets(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    pub_address = db.Column(db.String(70))
    priv_key = db.Column(db.String(300))
    create_time = db.Column(
        db.DateTime,
        default=db.func.current_timestamp(),
        onupdate=db.func.current_timestamp(),
    )
    status = db.Column(db.String(10))
    type = db.Column(db.String(30))
    __table_args__ = (db.UniqueConstraint("id"),)


class ManualReview(db.Model):
    """Incoming payment that failed multi-source verification.

    Rows here are NOT auto-credited in SHKeeper: the scanner re-checks them
    periodically, and anything that stays unresolved needs manual review.
    """

    id = db.Column(db.Integer, primary_key=True)
    txid = db.Column(db.String(80))
    symbol = db.Column(db.String(20))
    recipient = db.Column(db.String(70))
    contract_address = db.Column(db.String(70))
    reason = db.Column(db.String(500))
    status = db.Column(db.String(20), default="pending")
    create_time = db.Column(
        db.DateTime,
        default=db.func.current_timestamp(),
        onupdate=db.func.current_timestamp(),
    )
    __table_args__ = (db.UniqueConstraint("txid", "symbol", name="uq_review_tx"),)


class TxNotifications(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    symbol = db.Column(db.String(30))
    txid = db.Column(db.String(80))
    source = db.Column(db.String(32))
    status = db.Column(db.String(10))
    claimed_at = db.Column(db.DateTime)
    __table_args__ = (db.UniqueConstraint("symbol", "txid"),)


class RpcPolicy(db.Model):
    """One scanner policy per deployment chain/network. Never store RPC URLs."""

    coin = db.Column(db.String(32), primary_key=True)
    network = db.Column(db.String(64), primary_key=True)
    revision = db.Column(db.Integer, nullable=False)
    catalog = db.Column(db.String(64), nullable=False)
    selection = db.Column(db.Text, nullable=False)
    applied_revision = db.Column(db.Integer)
    applied_selection = db.Column(db.Text)
    applied_catalog = db.Column(db.String(64))
    applied_at = db.Column(db.DateTime)
    failed = db.Column(db.Boolean, nullable=False, default=False)
