"""Persist desired scanner order separately from the last scanner acknowledgement."""

import hashlib
import json
from datetime import datetime, timezone
from urllib.parse import urlsplit

from sqlalchemy import and_, select
from sqlalchemy.exc import IntegrityError

from .chains import CHAINS
from .config import config
from .models import RpcPolicy, db

table = RpcPolicy.__table__


class StalePolicy(Exception):
    pass


def catalog():
    coin, network = config["COIN"], config["CURRENT_NETWORK"]
    entries = CHAINS[coin].PUBLIC_ENDPOINTS.get(network, [])
    minimum = config["VERIFICATION_MIN_OPERATORS"]
    version = json.dumps([coin, network, entries, minimum], sort_keys=True)
    return {
        "coin": coin,
        "network": network,
        "catalog": hashlib.sha256(version.encode()).hexdigest(),
        "minimum": minimum,
        "candidates": [
            {"id": i, "host": urlsplit(item["url"]).hostname, "operator": item["operator"]}
            for i, item in enumerate(entries)
        ],
    }


def resolve(info, order):
    if not isinstance(order, list):
        raise ValueError
    if not order:
        return config["FULLNODE_ENDPOINTS"]
    entries = CHAINS[info["coin"]].PUBLIC_ENDPOINTS[info["network"]]
    if any(type(i) is not int or i < 0 or i >= len(entries) for i in order):
        raise ValueError
    selected = [(entries[i]["url"], entries[i]["operator"]) for i in order]
    if len(set(order)) != len(order) or len({op for _, op in selected}) < info["minimum"]:
        raise ValueError
    return selected


def scope(info):
    return and_(table.c.coin == info["coin"], table.c.network == info["network"])


def read_row(info):
    with db.engine.connect() as conn:
        return conn.execute(select(table).where(scope(info))).mappings().first()


def snapshot():
    info = catalog()
    row = read_row(info)
    info.update(revision=0, order=[], applied_revision=None, applied_order=None,
                applied_at=None, state="pending")
    if not row:
        return info
    info["revision"] = row["revision"]
    if row["applied_catalog"] == info["catalog"]:
        info.update(applied_revision=row["applied_revision"],
                    applied_order=json.loads(row["applied_selection"]),
                    applied_at=row["applied_at"].isoformat() + "Z")
    if row["catalog"] != info["catalog"]:
        # A catalog change can give an ordinal an entirely different meaning.
        info["state"] = "error"
        return info
    info["order"] = json.loads(row["selection"])
    if row["failed"]:
        info["state"] = "error"
    elif info["applied_revision"] == info["revision"]:
        info["state"] = "applied"
    return info


def save(payload):
    info = catalog()
    if not isinstance(payload, dict) or set(payload) != {"coin", "network", "catalog", "revision", "order"}:
        raise ValueError
    if any(payload[k] != info[k] for k in ("coin", "network", "catalog")):
        raise StalePolicy
    revision = payload["revision"]
    if type(revision) is not int or revision < 0:
        raise ValueError
    resolve(info, payload["order"])
    values = dict(revision=revision + 1, catalog=info["catalog"],
                  selection=json.dumps(payload["order"]), failed=False)
    with db.engine.begin() as conn:
        if revision == 0:
            try:
                conn.execute(table.insert().values(coin=info["coin"], network=info["network"], **values))
            except IntegrityError as exc:
                raise StalePolicy from exc
        else:
            update = table.update().where(scope(info), table.c.revision == revision)
            if conn.execute(update.values(**values)).rowcount != 1:
                raise StalePolicy


def acknowledge(info, row, install=None):
    # Don't activate a superseded selection if a save raced the provider probe.
    update = table.update().where(scope(info), table.c.revision == row["revision"])
    values = {"failed": install is None}
    if install is not None:
        values.update(applied_revision=row["revision"], applied_selection=row["selection"],
                      applied_catalog=row["catalog"], applied_at=datetime.now(timezone.utc).replace(tzinfo=None))
    with db.engine.begin() as conn:
        if conn.execute(update.values(**values)).rowcount == 1 and install is not None:
            install()
            return True
    return False
