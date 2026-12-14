"""Conservative static detection of boto service-model usage."""

import ast
from pathlib import Path


_FACTORIES = {"client", "resource", "create_client"}
_MAX_STRING_CANDIDATES = 32


def find_boto_services(
    files: set[Path], *, boto_available: bool = False
) -> tuple[set[str], bool]:
    """Return detected service names and whether any boto factory is unresolved.

    This intentionally favors false positives (refusing to trim) over dropping a
    service. It handles common import aliases, literal import_module/__import__,
    typing.cast wrappers, and Session instances assigned to local names.
    """
    services: set[str] = set()
    uncertain = False
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        symbols = _Symbols(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            factory = symbols.factory(node.func)
            if factory == "__unknown_boto_factory__":
                uncertain = True
                continue
            if factory is None:
                # A session may come from another module. Generic dispatch,
                # however, is only suspect in files that reference boto.
                if (
                    (symbols.boto_referenced or boto_available)
                    and _looks_like_factory(node.func)
                ) or (
                    symbols.boto_referenced
                    and isinstance(node.func, ast.Name)
                    and node.func.id in symbols.unknown_callable_names
                ):
                    uncertain = True
                continue
            service = _service_argument(node, symbols)
            if service is None:
                uncertain = True
            else:
                services.add(service)
    return services, uncertain


class _Symbols:
    def __init__(self, tree: ast.AST) -> None:
        self.modules: set[str] = set()
        self.session_modules: set[str] = set()
        self.session_types: set[str] = set()
        self.botocore_modules: set[str] = set()
        self.botocore_session_modules: set[str] = set()
        self.get_session_names: set[str] = set()
        self.factories: set[str] = set()
        self.importlib_modules = {"importlib"}
        self.import_module_names: set[str] = set()
        self.sessions: set[str] = set()
        self.unknown_callable_names: set[str] = set()
        self.strings: dict[str, set[str]] = {}
        self.ambiguous_strings: set[str] = set()
        self.boto_referenced = False

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    bound = alias.asname or alias.name.split(".", 1)[0]
                    if alias.name.partition(".")[0] in {"boto3", "botocore"}:
                        self.boto_referenced = True
                    if alias.name == "boto3":
                        self.modules.add(bound)
                    elif alias.name == "boto3.session":
                        if alias.asname:
                            self.session_modules.add(alias.asname)
                        else:
                            self.modules.add("boto3")
                    elif alias.name == "botocore":
                        self.botocore_modules.add(bound)
                    elif alias.name == "botocore.session":
                        if alias.asname:
                            self.botocore_session_modules.add(alias.asname)
                        else:
                            self.botocore_modules.add("botocore")
                    elif alias.name in {"importlib", "importlib.util"}:
                        self.importlib_modules.add(bound)
            elif isinstance(node, ast.ImportFrom):
                if not node.level and (node.module or "").partition(".")[0] in {
                    "boto3", "botocore"
                }:
                    self.boto_referenced = True
                if node.module in {"boto3", "boto3.session"}:
                    for alias in node.names:
                        name = alias.asname or alias.name
                        if alias.name in _FACTORIES and node.module == "boto3":
                            self.factories.add(name)
                        elif alias.name == "Session":
                            self.session_types.add(name)
                        elif alias.name == "session" and node.module == "boto3":
                            self.session_modules.add(name)
                elif node.module == "botocore.session":
                    for alias in node.names:
                        if alias.name == "get_session":
                            self.get_session_names.add(alias.asname or alias.name)
                elif node.module in {"importlib", "importlib.util"}:
                    for alias in node.names:
                        if alias.name == "import_module":
                            self.import_module_names.add(alias.asname or alias.name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _is_boto_import_call(node, self):
                self.boto_referenced = True

        # Resolve simple alias assignments to modules, sessions, and factories.
        changed = True
        while changed:
            changed = False
            for node in ast.walk(tree):
                if not isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
                    continue
                value = node.value
                targets = (
                    node.targets
                    if isinstance(node, ast.Assign)
                    else [node.target]
                )
                names = {
                    target.id
                    for target in targets
                    if isinstance(target, ast.Name)
                }
                if self.is_module(value):
                    before = len(self.modules)
                    self.modules.update(names)
                    changed |= len(self.modules) != before
                    self.boto_referenced = True
                if self.is_session(value):
                    before = len(self.sessions)
                    self.sessions.update(names)
                    changed |= len(self.sessions) != before
                    self.boto_referenced = True
                if self.factory(value) in _FACTORIES:
                    before = len(self.factories)
                    self.factories.update(names)
                    changed |= len(self.factories) != before
                    self.boto_referenced = True
                elif isinstance(value, ast.Call) and not (
                    self.is_module(value) or self.is_session(value)
                ):
                    self.unknown_callable_names.update(names)
                constants, depends_on_ambiguous = self._string_candidates(value)
                for name in names:
                    if depends_on_ambiguous and name not in self.ambiguous_strings:
                        self.ambiguous_strings.add(name)
                        changed = True
                    candidates = self.strings.setdefault(name, set())
                    if name in self.ambiguous_strings:
                        continue
                    before = len(candidates)
                    candidates.update(constants)
                    if len(candidates) > _MAX_STRING_CANDIDATES:
                        candidates.clear()
                        self.ambiguous_strings.add(name)
                        changed = True
                    elif len(candidates) != before:
                        changed = True

    def is_module(self, node: ast.AST | None) -> bool:
        node = _uncast(node)
        if isinstance(node, ast.Name):
            return node.id in self.modules
        return _is_boto_import_call(node, self)

    def is_session(self, node: ast.AST | None) -> bool:
        node = _uncast(node)
        if isinstance(node, ast.Name):
            return node.id in self.sessions
        if not isinstance(node, ast.Call):
            return False
        function = node.func
        if isinstance(function, ast.Name):
            return (
                function.id in self.session_types
                or function.id in self.get_session_names
            )
        if isinstance(function, ast.Attribute) and function.attr == "Session":
            receiver = function.value
            return (
                self.is_module(receiver)
                or (
                    isinstance(receiver, ast.Attribute)
                    and receiver.attr == "session"
                    and self.is_module(receiver.value)
                )
                or (
                    isinstance(receiver, ast.Name)
                    and receiver.id in self.session_modules
                )
            )
        return False

    def factory(self, node: ast.AST) -> str | None:
        node = _uncast(node)
        if isinstance(node, ast.Name) and node.id in self.factories:
            return node.id
        if isinstance(node, ast.Attribute) and node.attr in _FACTORIES:
            receiver = node.value
            if self.is_module(receiver) or self.is_session(receiver):
                return node.attr
            # botocore.session.get_session().create_client(...)
            if node.attr == "create_client" and _is_botocore_session(receiver, self):
                return node.attr
        if isinstance(node, ast.Call) and _is_getattr_on_boto(node, self):
            name = _getattr_name(node)
            return name if name in _FACTORIES else "__unknown_boto_factory__"
        return None

    def constant_string(self, node: ast.AST | None) -> str | None:
        values, depends_on_ambiguous = self._string_candidates(node)
        if depends_on_ambiguous or len(values) != 1:
            return None
        return next(iter(values))

    def _string_candidates(
        self, node: ast.AST | None
    ) -> tuple[set[str], bool]:
        node = _uncast(node)
        if isinstance(node, ast.Name):
            if node.id in self.ambiguous_strings:
                return set(), True
            return set(self.strings.get(node.id, set())), False
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return {node.value}, False
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, left_ambiguous = self._string_candidates(node.left)
            right, right_ambiguous = self._string_candidates(node.right)
            if left_ambiguous or right_ambiguous:
                return set(), True
            values = {
                left_value + right_value
                for left_value in left
                for right_value in right
            }
            if len(values) > _MAX_STRING_CANDIDATES:
                return set(), True
            return values, False
        if isinstance(node, ast.JoinedStr):
            values = {""}
            for value in node.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    part_values = {value.value}
                elif isinstance(value, ast.FormattedValue):
                    part_values, ambiguous = self._string_candidates(value.value)
                    if ambiguous:
                        return set(), True
                else:
                    return set(), False
                values = {
                    prefix + part
                    for prefix in values
                    for part in part_values
                }
                if len(values) > _MAX_STRING_CANDIDATES:
                    return set(), True
            return values, False
        return set(), False


def _uncast(node: ast.AST | None) -> ast.AST | None:
    """Unwrap typing.cast(Type, value) and typing_extensions.cast(Type, value)."""
    while isinstance(node, ast.Call) and _is_cast(node.func) and len(node.args) >= 2:
        node = node.args[1]
    return node


def _is_cast(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id == "cast"
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "cast"
        and isinstance(node.value, ast.Name)
        and node.value.id in {"typing", "typing_extensions"}
    )


def _is_boto_import_call(node: ast.AST | None, symbols: _Symbols) -> bool:
    if not isinstance(node, ast.Call):
        return False
    function = node.func
    is_importer = (
        isinstance(function, ast.Name)
        and function.id in symbols.import_module_names
    ) or (
        isinstance(function, ast.Attribute)
        and function.attr == "import_module"
        and isinstance(function.value, ast.Name)
        and function.value.id in symbols.importlib_modules
    )
    if is_importer:
        return bool(node.args and _literal(node.args[0]) == "boto3")
    return (
        isinstance(function, ast.Name)
        and function.id == "__import__"
        and bool(node.args and _literal(node.args[0]) == "boto3")
    )


def _is_botocore_session(node: ast.AST, symbols: _Symbols) -> bool:
    # Detect botocore.session.get_session() as a receiver.
    if not isinstance(node, ast.Call):
        return False
    function = node.func
    if isinstance(function, ast.Name):
        return function.id in symbols.get_session_names
    return (
        isinstance(function, ast.Attribute)
        and function.attr == "get_session"
        and isinstance(function.value, ast.Attribute)
        and function.value.attr == "session"
        and isinstance(function.value.value, ast.Name)
        and function.value.value.id in symbols.botocore_modules
    ) or (
        isinstance(function, ast.Attribute)
        and function.attr == "get_session"
        and isinstance(function.value, ast.Name)
        and function.value.id in symbols.botocore_session_modules
    )


def _is_getattr_on_boto(node: ast.Call, symbols: _Symbols) -> bool:
    if not isinstance(node.func, ast.Name) or node.func.id != "getattr" or len(node.args) < 2:
        return False
    return symbols.is_module(node.args[0]) or symbols.is_session(node.args[0])


def _getattr_name(node: ast.Call) -> str | None:
    return _literal(node.args[1]) if len(node.args) > 1 else None


def _looks_like_factory(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute) and node.attr in _FACTORIES
    ) or (isinstance(node, ast.Name) and node.id in _FACTORIES)


def _literal(node: ast.AST) -> str | None:
    node = _uncast(node)
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _service_argument(call: ast.Call, symbols: _Symbols) -> str | None:
    value = call.args[0] if call.args else None
    for keyword in call.keywords:
        if keyword.arg in {"service_name", "service"}:
            value = keyword.value
            break
    service = symbols.constant_string(value) if value is not None else None
    return service.lower() if service else None
