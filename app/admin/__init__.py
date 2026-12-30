from app.admin.blueprint import bp  # noqa: F401

from app.admin import routes
from app.admin import picker  # noqa: E402,F401
from app.admin import navigation  # noqa: E402,F401
from app.admin import bulk_routes  # noqa: E402,F401
from app.admin import roles_routes  # noqa: E402,F401
from app.admin import theme_routes  # noqa: E402,F401
from app.admin import payments_routes  # noqa: E402,F401
from app.admin import sidebar_routes  # noqa: E402,F401
from app.admin import hls_routes  # noqa: E402,F401
from app.admin import connections_routes  # noqa: E402,F401
from app.admin import messaging_routes  # noqa: E402,F401
from app.admin import member_site_routes  # noqa: E402
from app.discovery import admin_views as discovery_admin_views  # noqa: E402,F401
from app.relays import admin_views as relay_admin_views  # noqa: E402,F401

member_site_routes.register(bp)
