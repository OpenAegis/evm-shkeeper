from celery import Celery
from flask import Flask

# import flask_sqlalchemy


from . import events  # noqa: F401
from .config import config
from .db_import import db


celery = Celery(
    __name__,
    broker=f'redis://{config["REDIS_HOST"]}',
    backend=f'redis://{config["REDIS_HOST"]}',
    task_serializer="pickle",
    accept_content=["pickle"],
    result_serializer="pickle",
    result_accept_content=["pickle"],
)


def create_app():

    app = Flask(__name__)
    app.config.from_mapping(config)

    from . import utils

    # utils.init_wallet(app)

    app.url_map.converters["decimal"] = utils.DecimalConverter

    from .api import api as api_blueprint

    app.register_blueprint(api_blueprint)

    from .api import metrics_blueprint

    app.register_blueprint(metrics_blueprint)

    from .webhooks import webhook_blueprint

    app.register_blueprint(webhook_blueprint)

    db.init_app(app)
    with app.app_context():
        db.create_all()

    return app
