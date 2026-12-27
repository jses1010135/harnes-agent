import pytest

from agentknow.app.errors import ToolError
from agentknow.core.uri import ROOTS, Uri, module_of, parse_uri


def test_parse_uri():
    assert parse_uri("code://billing/src/a.py#Invoice.total") == Uri(
        "code", "billing/src/a.py", "Invoice.total")
    assert parse_uri("doc://hr/x.md") == Uri("doc", "hr/x.md", None)
    assert parse_uri("mem://session:s1/f_1") == Uri("mem", "session:s1/f_1", None)
    assert module_of("doc://hr/x.md") == "docs"
    assert [module_of(root + "x") for root in ROOTS] == ["code", "docs", "db", "memory"]


@pytest.mark.parametrize("bad", ["", "code://", "code://#f", "http://x", "code:/x", "x", "CODE://x"])
def test_parse_uri_refuses(bad):
    with pytest.raises(ToolError) as e:
        parse_uri(bad)
    assert e.value.code == "INVALID_ARGUMENT"
