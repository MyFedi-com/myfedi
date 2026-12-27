from flask import Blueprint

bp = Blueprint('main', __name__)

from app.main import routes
from app.discovery import views as discovery_views  # noqa: E402,F401  fork: /discovery/<id>/resolve
from app.jpeg import views as jpeg_views  # noqa: E402,F401  fork: /media/jpeg/<id>.jpg
from app.main import app_signup  # noqa: E402,F401  fork: Pixelfed's in-app sign-up, its web step
