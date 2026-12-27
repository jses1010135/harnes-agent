"""Python source parsed with tree-sitter: its symbols, imports and calls, and the AST of D16.

Symbols are the classes and functions defined at module level or in a class body (also
inside if/try/with/for/while blocks there); a function nested in a function is part of the
one around it. Lines are counted from 1, both ends included, as items' spans are; the AST
keeps tree-sitter's rows and columns, counted from 0.
"""

import ast as python_ast
import inspect
import re
from typing import Literal, TypedDict

import tree_sitter
import tree_sitter_python

PYTHON = tree_sitter.Language(tree_sitter_python.language())

_DEFINITIONS = ("function_definition", "class_definition")
_NEWLINE = re.compile(r"\s*\n\s*")


class Symbol(TypedDict):
    qualname: str
    kind: Literal["function", "class", "method"]
    start_line: int  # from 1; a decorator belongs to the symbol
    end_line: int  # included
    start_byte: int
    end_byte: int
    signature: str  # "def f(a, b):", on one line
    doc: str | None
    calls: list[str]  # what is called, as written: "fmt", "self.sum", "os.path.join"
    bases: list[str]  # a class's superclasses that are names, as written: "Base", "m.Base"


class ParsedFile(TypedDict):
    tree: tree_sitter.Tree
    has_errors: bool
    symbols: list[Symbol]
    # local name -> the module it comes from, as written ("util", ".pkg.mod"). For
    # `import a.b` the name is "a.b".
    imports: dict[str, str]
    # for `from m import a as b`: "b" -> "a" (the name in that module)
    imported_names: dict[str, str]
    doc: str | None  # the module's docstring
    ast: dict
    node_count: int


def _text(node: tree_sitter.Node) -> str:
    return node.text.decode("utf-8", errors="replace")


def _dotted(node: tree_sitter.Node) -> str:
    return "".join(_text(node).split())


def docstring(block: tree_sitter.Node | None) -> str | None:
    """The docstring that opens a module or a block, cleaned as inspect.getdoc does."""
    if block is None:
        return None
    first = next((c for c in block.named_children if c.type != "comment"), None)
    if first is None or first.type != "expression_statement" or first.named_child_count != 1:
        return None
    string = first.named_children[0]
    if string.type != "string":
        return None
    try:
        value = python_ast.literal_eval(_text(string))
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        value = "".join(_text(c) for c in string.named_children if c.type == "string_content")
    return inspect.cleandoc(value) if isinstance(value, str) else None


def _signature(definition: tree_sitter.Node) -> str:
    """From `def`/`class` (or `async`) to the colon before the body."""
    body = definition.child_by_field_name("body")
    end = definition.end_byte
    for child in definition.children:
        if body is not None and child.start_byte >= body.start_byte:
            break
        if child.type == ":":
            end = child.end_byte
    source = definition.text[:end - definition.start_byte].decode("utf-8", errors="replace")
    return _NEWLINE.sub(" ", source).strip()


def _name_chain(expression: tree_sitter.Node | None) -> str | None:
    """`f` or a chain of names such as `self.items.append`; None for anything else."""
    node = expression
    while node is not None and node.type == "attribute":
        node = node.child_by_field_name("object")
    if node is None or node.type != "identifier":
        return None
    return _dotted(expression)


def _callee(call: tree_sitter.Node) -> str | None:
    return _name_chain(call.child_by_field_name("function"))


def _bases(definition: tree_sitter.Node) -> list[str]:
    """The superclasses of a class that are names; keywords (metaclass=) and other
    expressions (Generic[T], make()) are left out."""
    arguments = definition.child_by_field_name("superclasses")
    if arguments is None:
        return []
    found = (_name_chain(child) for child in arguments.named_children)
    return list(dict.fromkeys(name for name in found if name is not None))


def _calls(node: tree_sitter.Node, skip: set[int]) -> list[str]:
    """What node calls, in order, once each; the nodes in skip (other symbols) are left out."""
    found: dict[str, None] = {}
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type == "call" and (name := _callee(current)) is not None:
            found[name] = None
        stack.extend(c for c in reversed(current.named_children) if c.id not in skip)
    return list(found)


def _blocks(statement: tree_sitter.Node):
    """The blocks of a compound statement (if/elif/else, try/except, with, for, while)."""
    for child in statement.named_children:
        if child.type == "block":
            yield child
        elif child.type.endswith("_clause"):
            yield from _blocks(child)


def _definitions(block: tree_sitter.Node):
    """(node, definition) of each def/class directly in block: node includes decorators."""
    for child in block.named_children:
        definition = child
        if child.type == "decorated_definition":
            definition = child.child_by_field_name("definition")
        if definition is not None and definition.type in _DEFINITIONS:
            yield child, definition
        elif child.type in ("if_statement", "try_statement", "with_statement",
                            "for_statement", "while_statement"):
            for inner in _blocks(child):
                yield from _definitions(inner)


def _symbols(block: tree_sitter.Node, prefix: str, in_class: bool,
             found: dict[str, Symbol]) -> set[int]:
    """Add the symbols defined in block to found; returns the ids of their nodes."""
    nodes = set()
    for node, definition in _definitions(block):
        nodes.add(node.id)
        name = definition.child_by_field_name("name")
        if name is None:
            continue
        qualname = prefix + _text(name)
        if qualname in found:  # defined again (a property's setter, if/else): keep the first
            continue
        is_class = definition.type == "class_definition"
        body = definition.child_by_field_name("body")
        start, end = node.start_point, node.end_point
        symbol: Symbol = {
            "qualname": qualname,
            "kind": "class" if is_class else "method" if in_class else "function",
            "start_line": start.row + 1,
            # a node that ends at the start of a line does not take that line
            "end_line": end.row + (0 if end.column == 0 and end.row > start.row else 1),
            "start_byte": node.start_byte, "end_byte": node.end_byte,
            "signature": _signature(definition), "doc": docstring(body), "calls": [],
            "bases": _bases(definition) if is_class else []}
        found[qualname] = symbol
        inner = _symbols(body, qualname + ".", True, found) if is_class and body else set()
        symbol["calls"] = _calls(node, inner)
    return nodes


def _imports(root: tree_sitter.Node) -> tuple[dict[str, str], dict[str, str]]:
    modules, names = {}, {}
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "import_statement":
            for child in node.named_children:
                if child.type == "aliased_import":
                    module = _dotted(child.child_by_field_name("name"))
                    modules[_dotted(child.child_by_field_name("alias"))] = module
                elif child.type == "dotted_name":
                    modules[_dotted(child)] = _dotted(child)
        elif node.type == "import_from_statement":
            source = node.child_by_field_name("module_name")
            if source is None:
                continue
            module = _dotted(source)
            for child in node.children_by_field_name("name"):
                if child.type == "aliased_import":
                    local = _dotted(child.child_by_field_name("alias"))
                    original = _dotted(child.child_by_field_name("name"))
                else:
                    local = original = _dotted(child)
                modules[local], names[local] = module, original
        else:
            stack.extend(reversed(node.named_children))
    return modules, names


def _ast(root: tree_sitter.Node) -> tuple[dict, int]:
    """D16: named nodes only, as {t, s, e, n?, c}; and how many there are."""
    def entry(node):
        out = {"t": node.type, "s": list(node.start_point), "e": list(node.end_point), "c": []}
        name = node.child_by_field_name("name")
        if name is not None:
            out["n"] = _text(name)
        return out

    top = entry(root)
    count = 1
    stack = [(root, top)]
    while stack:
        node, out = stack.pop()
        for child in node.named_children:
            inner = entry(child)
            out["c"].append(inner)
            stack.append((child, inner))
            count += 1
    return top, count


def parse_python(source: bytes) -> ParsedFile:
    tree = tree_sitter.Parser(PYTHON).parse(source)
    root = tree.root_node
    found: dict[str, Symbol] = {}
    _symbols(root, "", False, found)
    imports, imported_names = _imports(root)
    ast, node_count = _ast(root)
    return {"tree": tree, "has_errors": root.has_error, "symbols": list(found.values()),
            "imports": imports, "imported_names": imported_names, "doc": docstring(root),
            "ast": ast, "node_count": node_count}
