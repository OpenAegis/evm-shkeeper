import hmac

from flask import g, request
from sqlalchemy.exc import SQLAlchemyError

from . import api
from .. import rpc_policy
from ..config import config


@api.route("/rpc-policy", methods=["GET", "POST"])
def scanner_policy():
    # The blueprint also enforces service Basic authentication.
    key = config["RPC_POLICY_KEY"]
    supplied = request.headers.get("X-RPC-Policy-Key", "")
    if not key.strip() or not hmac.compare_digest(key.encode(), supplied.encode()):
        return {"status": "forbidden"}, 403
    if g.symbol != config["COIN"]:
        return {"status": "wrong_chain"}, 400
    try:
        if request.method == "POST":
            rpc_policy.save(request.get_json(silent=True))
        return rpc_policy.snapshot(), 200, {"Cache-Control": "no-store"}
    except rpc_policy.StalePolicy:
        return {"status": "stale"}, 409
    except ValueError:
        return {"status": "invalid"}, 400
    except (SQLAlchemyError, KeyError, TypeError):
        return {"status": "unavailable"}, 503
