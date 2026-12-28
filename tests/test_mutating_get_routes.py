"""A ratchet over routes that accept GET and change state without a form.

`login_required` (app/utils.py) validates the CSRF token only for POST, so a route that writes on a GET has no
protection there: loading it in an `<img>` tag is enough. This lists such routes by reading the source of every
routes.py.

`KNOWN_GET_MUTATORS` is an inventory, not a list of safe routes. A new route of this shape fails the test and has to be
justified, and one that is fixed fails it too until it is taken out, so the list only shrinks unless somebody gives a
reason.
"""
import ast
import pathlib

import pytest

APP_ROOT = pathlib.Path(__file__).resolve().parent.parent / 'app'

# Routes that accept GET and write to the database without a form, grouped by why they are here. The grouping is triage,
# not an assertion of safety.
KNOWN_GET_MUTATORS = {
    # Read paths that also write: view counters, last-seen stamps, cached aggregates. A forged GET achieves nothing the
    # visitor could not do by following the link.
    'admin.admin_activities', 'admin.admin_home',
    'chat.chat_conversation', 'instance.list_instances',
    'main.about_page', 'main.bot_challenge_result', 'main.find_voters',
    'main.index_rss', 'main.modlog', 'main.random', 'main.random_nsfw',
    'main.test', 'tag.tag_cloud', 'tag.tag_posts',
    'topic.show_topic', 'topic.show_topic_rss', 'user.user_hidden_posts',
    'main.statistics',   # caches the instance's monthly active count, at most daily

    # Read-only reports that run a SELECT through db.session.execute(text(...)), which this detector cannot tell from a
    # raw-SQL write.
    'admin.admin_high_posts_per_day', 'admin.admin_no_link_diversity', 'admin.admin_votes_for_noone',
    'admin.admin_votes_serial_downvoters', 'user.user_voting_patterns', 'user.user_voting_patterns_down',
    'admin.admin_votes_without_posting', 'admin.admin_old_silent_voters_weekly',

    # GET by protocol: an external service or an e-mailed link sends the browser here, so the method is not ours to
    # choose.
    'auth.google_connect_callback',
    'auth.mastodon_connect_callback', 'auth.discord_connect_callback',
    'user.connect_oauth', 'user.user_newsletter_unsubscribe',
    'user.user_email_notifs_unsubscribe',

    # A form does gate the write, but through a helper this detector cannot follow: a nested call, or a second form
    # object.
    'admin.admin_federation_preload', 'admin.admin_federation_remote_scan',
    'dev.tools', 'post.add_reply_inline',
    'search.run_search', 'user.notifications', 'user.user_files',

    # The write is gated by what kind of request it is (app.utils.opened_as_a_page): opening a notification's link marks
    # it read, and a page that loads the address as a picture, a frame or a fetch does not.
    'user.notification_goto',
}

MUTATIONS = ('db.session.add(', 'db.session.delete(', 'db.session.commit()',
             'db.session.execute')

# Writes that reach the database through a shared helper instead of through `db.session` in the view itself; the
# detector would miss them otherwise. Each name is a function in `app/shared/` that commits.
MUTATING_HELPERS = (
    'add_mod_to_community(', 'remove_mod_from_community(', 'do_subscribe(',
    'community_ban_user(', 'unsubscribe_from_everything_then_delete(',
    'make_post(', 'make_reply(', 'edit_post(', 'delete_post(', 'restore_post(',
    'vote_for_post(', 'vote_for_reply(', 'bookmark_post(', 'subscribe_post(',
    'subscribe_reply(', 'sticky_post(', 'lock_post(', 'mark_post_read(',
    'block_another_user(', 'toggle_post_notification(', 'report_post(',
    'purge_user_then_delete(',
    # reached as `shared_user.delete_notifications(`, an attribute call that `_calls_by_name` does not follow
    'delete_notifications(',
)

SHARED_ROOT = APP_ROOT / 'shared'


def _calls_by_name(node):
    """The names of the functions called in `node` as bare names; attribute calls are left out."""
    return {call.func.id for call in ast.walk(node)
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)}


def _shared_mutating_helpers():
    """Every function in `app/shared/` that writes, directly or through another one there, found rather than listed: a
    list kept by hand misses whatever nobody added.

    Calls are followed only within `app/shared/`. Following every function in `app/` matches by bare name and would flag
    most read paths.
    """
    functions = {}
    for path in SHARED_ROOT.rglob('*.py'):
        for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                functions.setdefault(node.name, []).append(node)
    mutating = {name for name, nodes in functions.items()
                if any(marker in ast.unparse(node) for node in nodes for marker in MUTATIONS)}
    calls = {name: set().union(*(_calls_by_name(node) for node in nodes))
             for name, nodes in functions.items()}
    grew = True
    while grew:
        grew = False
        for name, called in calls.items():
            if name not in mutating and called & mutating:
                mutating.add(name)
                grew = True
    return mutating


def _blueprint_name(path):
    """`app/community/routes.py` -> `community`; `app/main/routes.py` -> `main`."""
    return path.parent.name


def _get_mutating_routes():
    """'blueprint.view' for every route in a routes.py that accepts GET, writes, and never mentions
    `validate_on_submit`.
    """
    found = set()
    shared_helpers = _shared_mutating_helpers()
    for path in sorted(APP_ROOT.rglob('routes.py')):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            methods = None
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call):
                    continue
                if not ast.unparse(decorator.func).endswith('bp.route'):
                    continue
                methods = ['GET']
                for keyword in decorator.keywords:
                    if keyword.arg == 'methods':
                        methods = [element.value for element in keyword.value.elts]
            if methods is None or 'GET' not in methods:
                continue
            body = ast.unparse(node)
            if not any(marker in body for marker in MUTATIONS + MUTATING_HELPERS) and \
                    not _calls_by_name(node) & shared_helpers:
                continue
            if 'validate_on_submit' in body:
                continue
            found.add(f'{_blueprint_name(path)}.{node.name}')
    return found


def test_no_new_route_mutates_on_a_bare_get():
    """A new route of this shape has to be justified by adding it to `KNOWN_GET_MUTATORS` with a reason, and a fixed one
    has to be removed.
    """
    found = _get_mutating_routes()

    new = sorted(found - KNOWN_GET_MUTATORS)
    assert new == [], (
        'these routes accept GET and write to the database with no form '
        'gating them, and login_required validates CSRF only for POST -- so '
        'a forged GET reaches the write:\n  ' + '\n  '.join(new) +
        '\nEither make the route POST-only (see D955, D976, D987 and the '
        '`send_post` pattern in app/static/js/scripts.js) or add it to '
        'KNOWN_GET_MUTATORS with a comment saying why GET is correct.')

    fixed = sorted(KNOWN_GET_MUTATORS - found)
    assert fixed == [], (
        'these are listed in KNOWN_GET_MUTATORS but no longer match the '
        'shape, so the list is stale -- remove them:\n  ' + '\n  '.join(fixed))


def test_the_routes_this_campaign_fixed_are_not_in_the_set():
    """Naming the routes that were made POST-only stops one coming back as a new entry in `KNOWN_GET_MUTATORS`."""
    found = _get_mutating_routes()

    for endpoint in ('community.community_unban_user',
                     'community.community_moderate_report_ignore',
                     'post.post_instance_sticky',
                     'community.community_add_moderator',
                     'post.post_sticky', 'post.post_vote',
                     'user.remove_avatar', 'user.remove_cover',
                     'user.notifications_all_read',
                     'feed.subscribe',
                     'user.user_notification',
                     'community.community_wiki_revert_revision',
                     'topic.topic_notification',
                     'user.notification_delete'):
        assert endpoint not in found, (
            f'{endpoint} mutates on a GET again; it was fixed once already')


@pytest.mark.parametrize('endpoint', sorted(KNOWN_GET_MUTATORS))
def test_every_listed_route_still_exists(app, endpoint):
    """Names an entry whose route was renamed or deleted."""
    assert endpoint in app.view_functions, (
        f'{endpoint} is in KNOWN_GET_MUTATORS but is not a registered route')
