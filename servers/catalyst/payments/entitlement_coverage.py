"""
PAY-08: static scan that answers "every entitlement_key passed to
has_entitlement() anywhere in the codebase — does a seeded plan grant it?"

Best-effort AST resolution, not full data-flow analysis: it resolves
string literals, ENTITLEMENT_KEYS.X attribute lookups, simple same-name
aliases (`KEY = ENTITLEMENT_KEYS.X` then `has_entitlement(uid, KEY)`), and
`some_dict.get(x)` where `some_dict` is a module-level dict literal of
string keys/values (covers payments.policy.COURSE_ACCESS_REQUIREMENTS).
Anything else resolves to an empty set rather than raising — conservative:
it can undercount, it must never overcount (never claim a key is
referenced when it isn't).
"""
import ast
import os

_SKIP_DIRS = {".venv", "migrations", "__pycache__", "node_modules", ".git"}


def _resolve_keys(node, env):
    if node is None:
        return set()

    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}

    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "ENTITLEMENT_KEYS":
        from payments.constants import ENTITLEMENT_KEYS
        value = getattr(ENTITLEMENT_KEYS, node.attr, None)
        return {value} if isinstance(value, str) else set()

    if isinstance(node, ast.Name):
        return _resolve_keys(env.get(node.id), env)

    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
        container = node.func.value
        if isinstance(container, ast.Name):
            container = env.get(container.id)
        if isinstance(container, ast.Dict):
            keys = set()
            for v in container.values:
                keys |= _resolve_keys(v, env)
            return keys
        return set()

    return set()


def _build_alias_env(tree):
    """Maps every simple `name = <expr>` / `name: T = <expr>` assignment
    anywhere in the module to its value node — not scope-aware, but this
    is only ever used to chase simple aliases, not to execute code."""
    env = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    env[target.id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            env[node.target.id] = node.value
    return env


def collect_has_entitlement_keys(root_dir: str) -> set[str]:
    keys: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(root_dir):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for fname in filenames:
            if not fname.endswith(".py"):
                continue
            # Test files exercise has_entitlement() with arbitrary fixture
            # strings (e.g. "extra_courses" in HasEntitlementTests) that
            # aren't real production gates — scanning them would make this
            # test depend on every test fixture's literal instead of on
            # what the app actually gates.
            if fname == "tests.py" or fname.startswith("test_") or fname.endswith("_test.py"):
                continue
            path = os.path.join(dirpath, fname)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    tree = ast.parse(f.read(), filename=path)
            except (SyntaxError, UnicodeDecodeError):
                continue

            env = _build_alias_env(tree)
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "has_entitlement"
                    and len(node.args) >= 2
                ):
                    keys |= _resolve_keys(node.args[1], env)
    return keys