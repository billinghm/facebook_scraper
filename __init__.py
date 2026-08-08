from flask import Blueprint

facebook_bp = Blueprint(
    'facebook',
    __name__,
    template_folder='templates',
    static_folder='static',
    url_prefix='/facebook',
)

from . import routes
