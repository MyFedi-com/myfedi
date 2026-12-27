"""No lookup of a local user or community by its bare name is left without a domain. Local names are unique only per
domain, so a lookup by name alone finds whichever row the database returns first. Every local lookup goes through
app/local_names.py (`split_local_name` and `local_named`).

This sweep finds the spellings that bypass it, by AST; the last test shows each. ALLOWED holds the sites that rightly
look a name up on any domain, with a reason. Never add a local lookup there to make the sweep pass: move it onto
`local_named`. Feed names are unique across the site, so a query of Feed is no finding.
"""
import ast

from tests.app_source import APP, app_trees

ALLOWED = {
    # (path under the repo, enclosing function): reason
    ('app/plain_names.py', '_resolve'): "a remote-row lookup: the local one is found through local_clause first, then "
                                        "remote communities of the name (ap_id set) on any domain",
    ('app/user/utils.py', '_get_user_same_name'): "not a lookup of one account: v1.8.10's admin report lists every "
                                                 "account, local or remote, that shares the name",
    ('app/api/alpha/utils/post.py', 'get_post_list'): 'scoped by ap_domain: a community named with its instance',
    ('app/api/alpha/utils/post.py', 'get_post_list2'): 'scoped by ap_domain: a community named with its instance',
    ('app/api/alpha/views.py', 'community_view'): 'scoped by ap_domain: a community named with its instance',
    ('app/shared/community_flair.py', 'get_comm_flair_list'): 'scoped by ap_domain: a community named with its instance',
    ('app/api/alpha/utils/user.py', 'get_user'): 'scoped by ap_domain: the remote arm; a local name goes through '
                                                 'local_named',
    ('app/mastodon/routes.py', 'lookup_account'): 'scoped by ap_domain: the remote arm, as get_user; a local name '
                                                  'goes through local_named (reads.users.person_named)',
    ('app/mastodon/chats.py', '_person'): 'scoped by ap_domain: the remote arm, a person a direct status names with '
                                          'their host; a local name goes through local_named (reads.users.person_named)',
    ('app/mastodon/compose.py', '_mentioned_community'): 'scoped by ap_domain: the remote arm, a community a status '
                                                         'names with its host; a hosted one goes through local_named',
    ('app/user/routes.py', 'edit_user_note'): 'deliberately every domain and instance: "apply to all" notes every '
                                              'namesake, local or remote; a namesake search, not an identity lookup',
    ('app/models.py', 'UserRegistration.search_similar_names'): 'deliberately every domain and instance: look-alike '
                                                                'accounts, local or remote, for the admin approving a '
                                                                'sign-up; a namesake search, not an identity lookup',
}

USER_COLUMNS = {('User', 'user_name'), ('Community', 'name')}


def _is_name_column(node) -> bool:
    return isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and \
        (node.value.id, node.attr) in USER_COLUMNS


def _is_feed_query(receiver) -> bool:
    """Whether a `filter_by` receiver is a query of the Feed model itself: `Feed.query...` or `....query(Feed)...`.
    A join to Feed, or FeedItem and FeedMember, is not."""
    node = receiver
    while True:
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr == 'query' and node.args and \
                    isinstance(node.args[0], ast.Name) and node.args[0].id == 'Feed':
                return True
            node = node.func
        elif isinstance(node, ast.Attribute):
            node = node.value
        else:
            return isinstance(node, ast.Name) and node.id == 'Feed'


def _finding(node) -> bool:
    """Whether an AST node is one of the spellings that look a user or community up by name."""
    if isinstance(node, ast.Compare):
        sides = [node.left, *node.comparators]
        return any(isinstance(op, ast.Eq) for op in node.ops) and any(_is_name_column(side) for side in sides)
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr == 'lower' and isinstance(func.value, ast.Name) and \
            func.value.id == 'func':
        return any(_is_name_column(arg) for arg in node.args)
    if isinstance(func, ast.Attribute) and func.attr == 'filter_by':
        keywords = {keyword.arg: keyword.value for keyword in node.keywords}
        by_name = 'user_name' in keywords or 'name' in keywords
        local = isinstance(keywords.get('ap_id'), ast.Constant) and keywords['ap_id'].value is None
        return by_name and local and not _is_feed_query(func.value)
    return False


def name_lookups() -> list[tuple[str, str, int]]:
    """(path, enclosing function, line) for every bare-name lookup spelling under app/."""
    found = []
    for path, _source, tree in app_trees():
        relative = str(path.relative_to(APP.parent))
        if relative == 'app/local_names.py':  # the one place that may look a local name up
            continue

        def visit(node, scope):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    inner = f'{scope}.{child.name}' if scope else child.name
                else:
                    inner = scope
                if _finding(child):
                    found.append((relative, scope or '<module>', child.lineno))
                visit(child, inner)

        visit(tree, '')
    return sorted(set(found))


def test_no_bare_name_lookup_is_left_unscoped():
    unscoped = [f'{path}:{line} in {scope}' for path, scope, line in name_lookups() if (path, scope) not in ALLOWED]
    assert unscoped == [], ('move these onto app/local_names.py (split_local_name + local_named), or, if the '
                            'lookup is not of a local name, add it to ALLOWED with its reason: ' + ', '.join(unscoped))


def test_every_allowed_site_is_still_there():
    """A site that moved onto `local_named` must take its entry out, or the entry would excuse a new mistake there."""
    present = {(path, scope) for path, scope, _line in name_lookups()}
    assert sorted(set(ALLOWED) - present) == []


def test_the_sweep_sees_each_spelling():
    source = '''
def lookups(x):
    User.query.filter(User.user_name == x)
    User.query.filter(func.lower(User.user_name) > x)
    Community.query.filter(x == Community.name)
    Community.query.filter(func.lower(Community.name).in_(x))
    User.query.filter_by(user_name=x, ap_id=None)
    Community.query.filter_by(name=x, ap_id=None)
    Feed.query.filter_by(name=x, ap_id=None)
    Community.query.filter_by(name=x)
    db.session.query(Feed).filter_by(name=x, ap_id=None)
    FeedItem.query.filter_by(name=x, ap_id=None)
    Community.query.join(Feed).filter_by(name=x, ap_id=None)
'''
    hits = [node.lineno for node in ast.walk(ast.parse(source)) if _finding(node)]
    assert sorted(hits) == [3, 4, 5, 6, 7, 8, 12, 13]
