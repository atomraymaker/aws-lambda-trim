"""Static detection of boto3 service models used by reachable source files."""

import ast
from pathlib import Path


def find_boto_services(files: set[Path]) -> tuple[set[str], bool]:
    """Return literal boto3 services and whether an unresolvable call was found."""
    services: set[str] = set()
    dynamic = False
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        modules = {"boto3"}
        session_types = {"Session"}
        direct_factories: set[str] = set()
        sessions: set[str] = set()

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "boto3":
                        modules.add(alias.asname or "boto3")
            elif isinstance(node, ast.ImportFrom):
                if node.module in {"boto3", "boto3.session"}:
                    for alias in node.names:
                        if alias.name in {"client", "resource"} and node.module == "boto3":
                            direct_factories.add(alias.asname or alias.name)
                        if alias.name == "Session":
                            session_types.add(alias.asname or alias.name)

        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                value = node.value
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if _is_session_constructor(value, modules, session_types):
                    sessions.update(
                        target.id for target in targets if isinstance(target, ast.Name)
                    )

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            function = node.func
            factory = None
            if isinstance(function, ast.Attribute) and function.attr in {"client", "resource"}:
                receiver = function.value
                if (
                    isinstance(receiver, ast.Name)
                    and (receiver.id in modules or receiver.id in sessions)
                ) or _is_session_constructor(receiver, modules, session_types):
                    factory = function.attr
            elif isinstance(function, ast.Name) and function.id in direct_factories:
                factory = function.id
            if factory is None:
                continue
            service = _service_argument(node)
            if service is None:
                dynamic = True
            else:
                services.add(service)
    return services, dynamic


def _is_session_constructor(
    node: ast.AST | None, modules: set[str], session_types: set[str]
) -> bool:
    if not isinstance(node, ast.Call):
        return False
    function = node.func
    if isinstance(function, ast.Name):
        return function.id in session_types
    if isinstance(function, ast.Attribute) and function.attr == "Session":
        receiver = function.value
        return isinstance(receiver, ast.Name) and receiver.id in modules
    return False


def _service_argument(call: ast.Call) -> str | None:
    value = call.args[0] if call.args else None
    for keyword in call.keywords:
        if keyword.arg == "service_name":
            value = keyword.value
            break
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return value.value.lower()
    return None
