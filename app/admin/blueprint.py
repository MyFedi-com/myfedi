"""The admin blueprint, which the route modules add their pages to. The package, app.admin, re-exports it."""
from flask import Blueprint

bp = Blueprint('admin', 'app.admin')
