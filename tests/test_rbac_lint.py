"""Checks of the source that keep permission checks sound:

* no `is_staff` or `is_admin_or_staff` in `app/`;
* no role constants, and no role found by its name or id;
* `anywhere=True` never in a route, `shared/` or the API;
* no scopable permission checked without the object it is about (`on=`) outside the menus, except the places listed in
  UNSCOPED_ON_PURPOSE. A place that goes has to leave the list;
* every function under `@permission_held_anywhere` filters to the holder's domains or names the object it is about.

Python is read with `ast`, because a regex can't tell a call from the same words in a docstring.
"""
import ast
import pathlib
import re
from collections import Counter

from app.permissions import SCOPABLE_PERMISSIONS

APP_ROOT = pathlib.Path(__file__).resolve().parent.parent / 'app'
TEMPLATES = APP_ROOT / 'templates'

# The menus ask "does this user hold it anywhere?", which is the right question for a link.
NAV_TEMPLATES = {'templates/base.html', 'templates/admin/_nav.html', 'templates/admin/_tabbed_nav.html'}


def rel(path):
    return str(path.relative_to(APP_ROOT))


def python_files():
    return sorted(APP_ROOT.rglob('*.py'))


def template_files():
    return sorted(TEMPLATES.rglob('*.html'))


def parsed(path):
    return ast.parse(path.read_text(), filename=str(path))


def enclosing_functions(tree):
    """Map each node to the name of the innermost function or method it is in, as 'Class.method' or 'function'."""
    owner = {}

    def visit(node, name):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = f'{name}.{child.name}' if name and not name.islower() else child.name
                visit(child, inner)
            elif isinstance(child, ast.ClassDef):
                visit(child, child.name)
            else:
                owner[child] = name
                visit(child, name)
    visit(tree, None)
    return owner


def call_name(node):
    return getattr(node.func, 'id', None) or getattr(node.func, 'attr', None)


def template_calls(text, function):
    """Each `function(...)` call in a template, as (line, the argument text with its parentheses)."""
    for match in re.finditer(rf'\b{function}\(', text):
        depth, start = 0, match.end() - 1
        for end in range(start, len(text)):
            depth += {'(': 1, ')': -1}.get(text[end], 0)
            if depth == 0:
                break
        yield text.count('\n', 0, match.start()) + 1, text[start:end + 1]


GONE = {'is_staff', 'is_admin_or_staff'}


def test_nothing_asks_is_staff_or_is_admin_or_staff():
    """Staff is an ordinary role: what it may do is its permissions, asked with `user_access`."""
    found = []
    for path in python_files():
        for node in ast.walk(parsed(path)):
            named = (node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name)
                     else node.name if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else None)
            if named in GONE:
                found.append(f'{rel(path)}:{node.lineno}')
    for path in template_files():
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if re.search(r'\bis_(admin_or_)?staff\b', line):
                found.append(f'{rel(path)}:{number}')
    assert found == []


ROLE_CONSTANTS = {'ROLE_STAFF', 'ROLE_ADMIN', 'ROLE_STAFF_NAME', 'ROLE_ADMIN_NAME', 'EDITABLE_ROLE_IDS'}


def test_no_role_constant_is_left():
    found = [f'{rel(path)}:{node.lineno}' for path in python_files() for node in ast.walk(parsed(path))
             if (isinstance(node, ast.Name) and node.id in ROLE_CONSTANTS)
             or (isinstance(node, ast.alias) and node.name in ROLE_CONSTANTS)]
    assert found == []




def role_lookups(path):
    """The function around each place where `path` finds a role by name or id.

    By name: `Role.name` compared with something, `Role.query.filter_by(name=...)`, or 'Admin' or 'Staff' compared with
    anything. By id: `db.session.get(Role, 4)`, `Role.query.get(4)` or `Role.id == 4`. An id that the admin chose
    (`form.role.data`) is not a fixed role, and creating a role is not finding one.
    """
    tree = parsed(path)
    owner = enclosing_functions(tree)
    found = []

    def is_role(node, attribute):
        return (isinstance(node, ast.Attribute) and node.attr == attribute and isinstance(node.value, ast.Name)
                and node.value.id == 'Role')

    def is_number(node):
        return isinstance(node, ast.Constant) and isinstance(node.value, int)

    def queries_role(node):
        """`Role.query.<x>(...)`."""
        return (isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Attribute)
                and node.func.value.attr == 'query' and isinstance(node.func.value.value, ast.Name)
                and node.func.value.value.id == 'Role')

    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            if any(is_role(o, 'name') for o in operands) \
                    or any(isinstance(o, ast.Constant) and o.value in ('Admin', 'Staff') for o in operands) \
                    or (any(is_role(o, 'id') for o in operands) and any(is_number(o) for o in operands)):
                found.append(owner.get(node))
        elif isinstance(node, ast.Call):
            if queries_role(node) and ((node.func.attr == 'get' and node.args and is_number(node.args[0]))
                                       or any(k.arg == 'name' for k in node.keywords)):
                found.append(owner.get(node))
            elif call_name(node) == 'get' and len(node.args) == 2 and isinstance(node.args[0], ast.Name) \
                    and node.args[0].id == 'Role' and is_number(node.args[1]):
                found.append(owner.get(node))
    return found


def test_no_role_is_found_by_its_name_or_id():
    """Admin is the built-in role, found by `Role.built_in`. Every other role is what an admin made of it, so its name
    or id says nothing about what it may do.
    """
    found = {}
    for path in python_files():
        where = role_lookups(path)
        if where:
            found[f'app/{rel(path)}'] = set(where)
    assert found == {}


def test_the_role_lookup_lint_catches_each_form(tmp_path):
    source = tmp_path / 'sample.py'
    source.write_text('\n'.join([
        'def by_name(): return Role.query.filter_by(name=x).first()',
        'def by_compare(): return User.roles.any(Role.name == x)',
        'def by_literal(r): return r.name == "Staff"',
        'def by_get(): return db.session.get(Role, 4)',
        'def by_query_get(): return Role.query.get(3)',
        'def by_id(): return Role.query.filter(Role.id == 4)',
        'def creating(): return Role(name="Staff")',
        'def by_flag(): return Role.query.filter(Role.built_in.is_(True))',
        'def chosen(): return db.session.get(Role, form.role.data)',
    ]))
    assert sorted(role_lookups(source)) == ['by_compare', 'by_get', 'by_id', 'by_literal', 'by_name',
                                            'by_query_get']


def authorising(path):
    """Code that authorises an action: routes, the shared actions both the web and the API call, and the API."""
    name = rel(path)
    return path.name == 'routes.py' or name.startswith(('shared/', 'api/'))


def test_anywhere_is_asked_only_by_menus():
    """`anywhere=True` passes a holder scoped to any domain. A link may follow that; an action may not, or a holder
    on X could act on Y."""
    found = [f'{rel(path)}:{node.lineno}' for path in python_files() if authorising(path)
             for node in ast.walk(parsed(path))
             if isinstance(node, ast.Call) and call_name(node) == 'user_access'
             and any(k.arg == 'anywhere' for k in node.keywords)]
    assert found == []


# About the whole instance on purpose: what is acted on has no home domain, so no scoped grant could reach it.
UNSCOPED_ON_PURPOSE = {
    # may_reset_password: only an instance-wide holder resets the password of somebody who holds a role
    'permissions.py': {'administer all users': 1},
    'community/routes.py': {'administer all communities': 1},   # fixup_from_remote: a remote community
    # the person list, and a remote instance's people for the people page and Mastodon's directory
    'reads/users.py': {'administer all users': 2},
    # a conversation, and so its reports: reporting one, and listing and resolving them
    'api/alpha/utils/private_message.py': {'administer all users': 5},
    'lemmy/moderation.py': {'administer all users': 1},   # Lemmy's count of the reports of messages
    'lemmy/v4/moderation.py': {'administer all users': 1},   # Lemmy 1.0's list of the same reports
    'lemmy/v4/images.py': {'administer all users': 1},   # the admin media page's deletion, an instance-wide permission
    # deleting a report, which only an instance-wide holder sees afterwards
    'shared/report.py': {'administer all users': 1},
}


def unscoped_checks():
    """Each `user_access` of a scopable permission that names no object, as {file: Counter(permission)}."""
    found = {}
    for path in python_files():
        for node in ast.walk(parsed(path)):
            if isinstance(node, ast.Call) and call_name(node) == 'user_access' and node.args \
                    and isinstance(node.args[0], ast.Constant) and node.args[0].value in SCOPABLE_PERMISSIONS \
                    and len(node.args) < 3 and not any(k.arg in ('on', 'anywhere') for k in node.keywords):
                found.setdefault(rel(path), Counter())[node.args[0].value] += 1
    for path in template_files():
        if rel(path) in NAV_TEMPLATES:
            continue
        for _, arguments in template_calls(path.read_text(), 'user_access'):
            permission = re.match(r"\(\s*'([^']+)'", arguments)
            if permission and permission.group(1) in SCOPABLE_PERMISSIONS \
                    and not re.search(r'\b(on|anywhere)\s*=', arguments):
                found.setdefault(rel(path), Counter())[permission.group(1)] += 1
    return found


def test_a_scopable_permission_names_what_it_is_about():
    """`on=None` asks about the whole instance, so a holder scoped to a domain is refused even on that domain's own
    objects. Outside the menus, a scopable permission is asked about the object acted on."""
    assert unscoped_checks() == {path: Counter(counts) for path, counts in UNSCOPED_ON_PURPOSE.items()}


def test_the_template_scan_reads_nested_parentheses():
    text = "{% if user_access('ban users', current_user.get_id(), on=user) %}\n{% if user_access('ban users', x()) %}"
    assert [(n, '=' in a) for n, a in template_calls(text, 'user_access')] == [(1, True), (2, False)]


def held_anywhere_routes_that_neither_filter_nor_name_an_object():
    """Each function under `@permission_held_anywhere(...)` that neither filters to the holder's domains (`scope_for`,
    `creatable_domains`) nor asks about one object (`user_access(..., on=...)`, `may_act_on_user`,
    `may_reset_password`). In such a route, a holder on domain X would see or act on everything.
    """
    found = []
    for path in python_files():
        for node in ast.walk(parsed(path)):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not any(isinstance(d, ast.Call) and call_name(d) == 'permission_held_anywhere'
                       for d in node.decorator_list):
                continue
            calls = [n for n in ast.walk(node) if isinstance(n, ast.Call)]
            if not any(call_name(c) in ('scope_for', 'may_act_on_user', 'may_reset_password', 'creatable_domains') or
                       (call_name(c) == 'user_access' and any(k.arg == 'on' for k in c.keywords)) for c in calls):
                found.append(f'{rel(path)}:{node.name}')
    return found


def test_every_route_a_scoped_holder_may_open_filters_or_names_its_object():
    assert held_anywhere_routes_that_neither_filter_nor_name_an_object() == []


def test_the_held_anywhere_lint_finds_a_route_that_does_neither(tmp_path, monkeypatch):
    sample = tmp_path / 'app'
    sample.mkdir()
    (sample / 'routes.py').write_text('\n'.join([
        "@permission_held_anywhere('administer all users')",
        'def lists_everything(): return User.query.all()',
        "@permission_held_anywhere('administer all users')",
        "def filtered(): return User.query.filter(scope_for('administer all users').clause(User.site_domain_id))",
        "@permission_held_anywhere('administer all users')",
        "def one(user): return user_access('administer all users', 1, on=user)",
    ]))
    import tests.test_rbac_lint as lint
    monkeypatch.setattr(lint, 'APP_ROOT', sample)
    assert lint.held_anywhere_routes_that_neither_filter_nor_name_an_object() == ['routes.py:lists_everything']
