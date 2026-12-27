from agentknow.modules.code.parse import parse_python

SRC = b'''from util import fmt\n\nclass Invoice:\n    """Bill."""\n    def total(self):\n        return fmt(self.sum())\n    def sum(self):\n        return 1\n'''


def test_parse_python_symbols_and_calls():
    p = parse_python(SRC)
    assert [s["qualname"] for s in p["symbols"]] == ["Invoice", "Invoice.total", "Invoice.sum"]
    total = p["symbols"][1]
    assert total["signature"] == "def total(self):" and set(total["calls"]) >= {"fmt", "self.sum"}
    assert p["imports"] == {"fmt": "util"} and not p["has_errors"]


def test_parse_error_flag():
    assert parse_python(b"def f(:\n  pass")["has_errors"]


def test_symbol_kinds_lines_bytes_and_doc():
    p = parse_python(SRC)
    invoice, total, _ = p["symbols"]
    assert (invoice["kind"], total["kind"]) == ("class", "method")
    assert (invoice["start_line"], invoice["end_line"]) == (3, 8)  # 1-based, inclusive
    assert (total["start_line"], total["end_line"]) == (5, 6)
    assert SRC[total["start_byte"]:total["end_byte"]].startswith(b"def total")
    assert invoice["doc"] == "Bill." and total["doc"] is None
    assert invoice["signature"] == "class Invoice:"


def test_decorators_nesting_and_signatures():
    src = (b"import functools\n\n"
           b"@functools.lru_cache(1)\n"
           b"async def g(a,\n        b=1) -> int:  # note\n"
           b"    '''Do g.\n\n    More.\n    '''\n"
           b"    def inner():\n        helper()\n    return inner()\n\n"
           b"class A(Base):\n    class B:\n        def m(self):\n            pass\n"
           b"if True:\n    def h():\n        pass\n")
    p = parse_python(src)
    by_name = {s["qualname"]: s for s in p["symbols"]}
    assert list(by_name) == ["g", "A", "A.B", "A.B.m", "h"]
    g = by_name["g"]
    assert g["signature"] == "async def g(a, b=1) -> int:"
    assert g["start_line"] == 3  # the decorator belongs to the symbol
    assert g["doc"] == "Do g.\n\nMore."
    assert {"functools.lru_cache", "helper", "inner"} <= set(g["calls"])
    assert by_name["A.B"]["kind"] == "class" and by_name["A.B.m"]["kind"] == "method"
    assert by_name["h"]["kind"] == "function"


def test_a_class_does_not_take_its_methods_calls():
    p = parse_python(b"class A:\n    x = make()\n    def m(self):\n        other()\n")
    a, m = p["symbols"]
    assert a["calls"] == ["make"] and m["calls"] == ["other"]


def test_a_repeated_name_keeps_the_first_definition():
    p = parse_python(b"def f():\n    one()\ndef f():\n    two()\n")
    assert [(s["qualname"], s["calls"]) for s in p["symbols"]] == [("f", ["one"])]


def test_imports():
    p = parse_python(
        b"import os.path as osp, json\nimport a.b\nfrom . import x\n"
        b"from .pkg.mod import a as b, c\nfrom m import *\n")
    assert p["imports"] == {"osp": "os.path", "json": "json", "a.b": "a.b", "x": ".",
                            "b": ".pkg.mod", "c": ".pkg.mod"}
    assert p["imported_names"] == {"x": "x", "b": "a", "c": "c"}


def test_ast_keeps_named_nodes_only():
    p = parse_python(b"def f(x):\n    return x\n")
    ast = p["ast"]
    assert ast["t"] == "module" and ast["s"] == [0, 0]
    [f] = ast["c"]
    assert (f["t"], f["n"], f["s"], f["e"]) == ("function_definition", "f", [0, 0], [1, 12])
    assert [c["t"] for c in f["c"]] == ["identifier", "parameters", "block"]

    def count(node):
        return 1 + sum(count(c) for c in node["c"])

    assert p["node_count"] == count(ast)


def test_bom_and_crlf_keep_line_numbers():
    p = parse_python(b"\xef\xbb\xbfdef f():\r\n    pass\r\n\r\ndef g():\r\n    pass\r\n")
    assert [(s["qualname"], s["start_line"], s["end_line"]) for s in p["symbols"]] == [
        ("f", 1, 2), ("g", 4, 5)]
    assert p["symbols"][0]["signature"] == "def f():"


def test_a_class_lists_its_bases():
    p = parse_python(b"class A(Base, util.Mixin, metaclass=M):\n    pass\n"
                     b"class B:\n    pass\nclass C(make()[0], Generic[T]):\n    pass\n"
                     b"def f():\n    pass\n")
    bases = {s["qualname"]: s["bases"] for s in p["symbols"]}
    assert bases == {"A": ["Base", "util.Mixin"], "B": [], "C": [], "f": []}
