"""Detect unsafe monetary arithmetic in application, import and browser code.

Structural checks supplement the executable pricing examples. No baseline exceptions.
"""
from __future__ import annotations

import ast
from enum import IntFlag, auto
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
_MONEY = re.compile(
    r"(?:^|_)(?:price|amount|money|cost|fee|subtotal|line_total|credit|exchange_rate|tax|freight|scrap|cents)(?:_|$)",
    re.I,
)
_JS_UNSAFE = re.compile(r"\bMath\.(?:round|ceil|floor|trunc)\s*\(|\.toFixed\s*\(|\bparseFloat\s*\(|\bNumber\.EPSILON\b")


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value if node.value.isidentifier() else ""
    return ""


class _Value(IntFlag):
    UNKNOWN = 0
    MONEY = auto()
    RAW = auto()  # Decimal or an untyped monetary input, safe after conversion.
    FRACTION = auto()
    LOSSY = auto()  # Rounding and floating-point arithmetic cannot be undone.


_EXACT = {"fraction", "Fraction", "read_amount"}
_ROUNDED = {"round", "isclose", "ceil", "floor", "quantize", "decimal_view"}


def _money(name: str) -> _Value:
    return _Value.MONEY if _MONEY.search(name) else _Value.UNKNOWN


class _PythonCheck(ast.NodeVisitor):
    """Track numeric origins through local assignments, including aliases."""

    def __init__(self, tree: ast.Module):
        self.lines: set[int] = set()
        self.names: dict[str, _Value] = {}
        self.context = _Value.UNKNOWN
        self.exact = _EXACT | {
            fn.name for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef)
            and fn.returns and "Fraction" in ast.unparse(fn.returns)
        }

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef):
        names, context = self.names, self.context
        self.names, self.context = {}, _money(node.name)
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            annotation = ast.unparse(arg.annotation) if arg.annotation else ""
            value = _money(arg.arg)
            if "Fraction" in annotation:
                value |= _Value.FRACTION
            elif annotation == "float":
                value |= _Value.LOSSY
            elif annotation == "Decimal" or (value and annotation not in {"int", "bool", "str"}):
                value |= _Value.RAW
            self.names[arg.arg] = value
        for statement in node.body:
            self.visit(statement)
        self.names, self.context = names, context

    visit_AsyncFunctionDef = visit_FunctionDef

    def _assign(self, targets, source):
        if source is None:
            return
        if len(targets) == 1 and isinstance(targets[0], (ast.Tuple, ast.List)) and isinstance(source, (ast.Tuple, ast.List)):
            for target, item in zip(targets[0].elts, source.elts):
                self._assign([target], item)
            return
        previous = self.context
        for target in targets:
            self.context |= _money(_name(target))
        value = self.visit(source) or _Value.UNKNOWN
        self.context = previous
        for target in targets:
            if isinstance(target, ast.Name):
                self.names[target.id] = value
        return value

    def visit_Assign(self, node):
        self._assign(node.targets, node.value)

    def visit_AnnAssign(self, node):
        self._assign([node.target], node.value)

    def visit_NamedExpr(self, node):
        return self._assign([node.target], node.value)

    def visit_Name(self, node):
        return _money(node.id) | self.names.get(node.id, _Value.UNKNOWN)

    def visit_Constant(self, node):
        return _Value.LOSSY if isinstance(node.value, float) else _money(_name(node))

    def visit_Attribute(self, node):
        return _money(node.attr) | (self.visit(node.value) or _Value.UNKNOWN)

    def visit_Subscript(self, node):
        return (self.visit(node.value) or _Value.UNKNOWN) | (self.visit(node.slice) or _Value.UNKNOWN)

    def visit_UnaryOp(self, node):
        return self.visit(node.operand)

    def visit_IfExp(self, node):
        self.visit(node.test)
        return (self.visit(node.body) or _Value.UNKNOWN) | (self.visit(node.orelse) or _Value.UNKNOWN)

    def visit_BoolOp(self, node):
        value = _Value.UNKNOWN
        for part in node.values:
            value |= self.visit(part) or _Value.UNKNOWN
        return value

    def visit_Call(self, node):
        name = _name(node.func)
        value = self.visit(node.func) or _Value.UNKNOWN
        for arg in (*node.args, *(kw.value for kw in node.keywords)):
            value |= self.visit(arg) or _Value.UNKNOWN
        monetary = (value | self.context) & _Value.MONEY
        if name in self.exact:
            # Parsing a Decimal is valid. Wrapping a rounded value in Fraction
            # cannot restore the lost digits.
            if monetary and value & _Value.LOSSY and any(
                isinstance(n, ast.Constant) and isinstance(n.value, float)
                or isinstance(n, ast.Call) and _name(n.func) == "float" for n in ast.walk(node)
            ):
                self.lines.add(node.lineno)
            return (value & ~_Value.RAW) | _Value.FRACTION
        if name in _ROUNDED:
            allowed = name in {"quantize", "decimal_view"} and not (
                isinstance(node.func, ast.Attribute) and name == "quantize"
            )
            if monetary and (not allowed or value & _Value.LOSSY):
                self.lines.add(node.lineno)
            return (value & ~_Value.FRACTION) | _Value.LOSSY
        if name == "len":
            return _Value.UNKNOWN
        if name == "float":
            value |= _Value.LOSSY
        if name == "Decimal":
            value |= _Value.RAW
        return value & ~_Value.FRACTION

    def _arithmetic(self, node, left, right):
        value = (self.visit(left) or _Value.UNKNOWN) | (self.visit(right) or _Value.UNKNOWN)
        if isinstance(node.op, ast.Div) and not value & _Value.FRACTION:
            value |= _Value.LOSSY  # Even two integers produce a float with /.
        if value & (_Value.RAW | _Value.LOSSY) and (value | self.context) & _Value.MONEY:
            self.lines.add(node.lineno)
        return value

    def visit_BinOp(self, node):
        return self._arithmetic(node, node.left, node.right)

    def visit_AugAssign(self, node):
        value = self._arithmetic(node, node.target, node.value)
        if isinstance(node.target, ast.Name):
            self.names[node.target.id] = value


def python_violations(source: str) -> list[int]:
    tree = ast.parse(source)
    check = _PythonCheck(tree)
    check.visit(tree)
    return sorted(check.lines)


_JS_COMMENT_OR_STRING = re.compile(r"""//[^\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'""")
_JS_STATEMENT = re.compile(r"[^;{}]+|[{}]")
_JS_BINDING = re.compile(r"(?:(const|let|var)\s+)?([\w$]+)\s*=(?!=|>)")
_JS_MATH = re.compile(r"(?<!\+)\+(?!\+)|(?<!-)-(?!-)|[*/%]")


def browser_violations(source: str) -> list[int]:
    """Follow Number conversions across statements in the project's JS style."""
    if not (_JS_UNSAFE.search(source) or re.search(r"\bNumber\s*\(", source)):
        return []
    # Keep the field name in row["unit_price"] while ignoring inert string literals.
    fields = re.sub(r"""\[[ \t]*(['"])([\w$]+)\1[ \t]*\]""", r".\2", source)
    clean = _JS_COMMENT_OR_STRING.sub(lambda m: re.sub(r"[^\n]", " ", m[0]), fields)
    scopes: list[dict[str, _Value]] = [{}]
    result = set()
    for match in _JS_STATEMENT.finditer(clean):
        statement = match[0].strip()
        if statement == "{":
            scopes.append({})
            continue
        if statement == "}":
            if len(scopes) > 1:
                scopes.pop()
            continue
        binding = _JS_BINDING.match(statement)
        expression = statement[binding.end():] if binding else statement
        value = _Value.LOSSY if re.search(r"\b(?:Number|parseFloat)\s*\(", expression) else _Value.UNKNOWN
        for identifier in re.findall(r"[\w$]+", expression):
            value |= _money(re.sub(r"([a-z])([A-Z])", r"\1_\2", identifier))
            value |= next((s[identifier] for s in reversed(scopes) if identifier in s), _Value.UNKNOWN)
        if binding:
            declaration, name = binding.groups()
            value |= _money(re.sub(r"([a-z])([A-Z])", r"\1_\2", name))
            target = scopes[-1] if declaration else next((s for s in reversed(scopes) if name in s), scopes[-1])
            target[name] = value
        if value & _Value.MONEY and (_JS_UNSAFE.search(statement) or value & _Value.LOSSY and _JS_MATH.search(expression)):
            start = match.start() + len(match[0]) - len(match[0].lstrip())
            result.add(clean.count("\n", 0, start) + 1)
    return sorted(result)


def violations(root: Path = ROOT) -> list[str]:
    failures = []
    for folder in ("app", "scripts", "tools", "static"):
        for path in (root / folder).rglob("*"):
            if path.suffix not in {".py", ".js", ".mjs"} or "vendor" in path.parts:
                continue
            check = python_violations if path.suffix == ".py" else browser_violations
            for line in check(path.read_text(encoding="utf-8")):
                failures.append(f"{path.relative_to(root)}:{line}")
    return sorted(failures)
