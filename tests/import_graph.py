"""app/'s import graph: which module names which, and the cycles among them. No app code runs.

An edge is a dependency the code writes down: `from app.x import y` is an edge to app.x.y when that is a module, else to
app.x. Python also runs the `__init__` of every package on the way; those are not edges here, or every module would
depend on `app` and nothing could be told apart. `tests/test_import_order.py` checks what really happens at load.

`python -m tests.import_graph` prints the sizes of the cycles, and the most imported modules of the largest: once for
every import, once for those that run at load.
"""
import ast
import sys
from collections import Counter

from tests.app_source import APP, app_trees

FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _imports(tree, inside_functions: bool):
    """The import statements that run when the module loads and, if asked, those inside functions too."""
    pending = [tree]
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield node
        elif inside_functions or not isinstance(node, FUNCTIONS):
            pending.extend(ast.iter_child_nodes(node))


def _module(name: str, modules) -> str | None:
    """The module a dotted name is in: itself, or its nearest parent that is a module."""
    while name and name not in modules:
        name = name.rpartition('.')[0]
    return name or None


def import_graph(inside_functions: bool = True, sources=None) -> dict[str, set[str]]:
    """{module: the modules of app/ it imports}. `sources`: (dotted name, is a package, tree) triples, else app/'s."""
    if sources is None:
        sources = []
        for path, _source, tree in app_trees():
            parts = ('app', *path.relative_to(APP).with_suffix('').parts)
            package = parts[-1] == '__init__'
            sources.append(('.'.join(parts[:-1] if package else parts), package, tree))
    modules = {name for name, _package, _tree in sources}
    graph = {}
    for name, package, tree in sources:
        named = set()
        for node in _imports(tree, inside_functions):
            if isinstance(node, ast.Import):
                named.update(alias.name for alias in node.names)
                continue
            base = node.module or ''
            if node.level:
                here = name.split('.') if package else name.split('.')[:-1]
                base = '.'.join(here[:len(here) - node.level + 1] + ([node.module] if node.module else []))
            named.update(f'{base}.{alias.name}' for alias in node.names)
        graph[name] = {found for target in named if (found := _module(target, modules))} - {name}
    return graph


def cycles(graph: dict[str, set[str]]) -> list[set[str]]:
    """The groups of modules that all reach each other (Tarjan), largest first, without the single modules."""
    order, low, stack, waiting, found = {}, {}, [], set(), []
    for start in sorted(graph):
        if start in order:
            continue
        work = [(start, iter(sorted(graph[start])))]
        order[start] = low[start] = len(order)
        stack.append(start)
        waiting.add(start)
        while work:
            module, targets = work[-1]
            for target in targets:
                if target not in order:
                    order[target] = low[target] = len(order)
                    stack.append(target)
                    waiting.add(target)
                    work.append((target, iter(sorted(graph[target]))))
                    break
                if target in waiting:
                    low[module] = min(low[module], order[target])
            else:
                work.pop()
                if work:
                    low[work[-1][0]] = min(low[work[-1][0]], low[module])
                if low[module] == order[module]:
                    group = set()
                    while module not in group:
                        group.add(stack.pop())
                    waiting -= group
                    if len(group) > 1:
                        found.append(group)
    return sorted(found, key=lambda group: (-len(group), min(group)))


def main() -> None:
    for title, inside in (('every import', True), ('imports at load', False)):
        graph = import_graph(inside)
        groups = cycles(graph)
        print(f'{title}: {len(graph)} modules, cycles of {[len(group) for group in groups]}')
        if groups:
            imported = Counter(target for module in groups[0] for target in graph[module] & groups[0])
            for module in sorted(groups[0], key=lambda m: -imported[m])[:15]:
                print(f'  {module}: imported by {imported[module]} of them, imports '
                      f'{len(graph[module] & groups[0])}: {sorted(graph[module] & groups[0])[:12]}')


if __name__ == '__main__':
    sys.exit(main())
