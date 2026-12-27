"""The admin blueprint, apart from the package so that a route module can take it without importing every other one."""
from flask import Blueprint

bp = Blueprint('admin', 'app.admin')
