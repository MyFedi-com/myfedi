from app.admin.blueprint import bp  # noqa: F401  the routes take it from here

from app.admin import routes
from app.admin import picker  # noqa: E402,F401  the domain picker every admin page shows (MT4)
from app.admin import navigation  # noqa: E402,F401  the one admin navigation (usability D1)
from app.admin import bulk_routes  # noqa: E402,F401  bulk actions in the queues and lists (usability D19)
from app.admin import roles_routes  # noqa: E402,F401  /admin/roles (RBAC, RB17)
from app.admin import theme_routes  # noqa: E402,F401  /admin/domains/.../themes (each domain's themes)
from app.admin import payments_routes  # noqa: E402,F401  /admin/payments (monetization)
from app.admin import sidebar_routes  # noqa: E402,F401  /admin/sidebar (the sidebars' boxes)
from app.admin import hls_routes  # noqa: E402,F401  /admin/video_hls (videos as HLS too)
from app.admin import connections_routes  # noqa: E402,F401  /admin/connections (connected accounts)
from app.admin import messaging_routes  # noqa: E402,F401  /admin/messaging (every email, admin messages)
from app.discovery import admin_views as discovery_admin_views  # noqa: E402,F401  fork (interop D24): /admin/federation/discovery
from app.relays import admin_views as relay_admin_views  # noqa: E402,F401  fork: /admin/federation/relays
