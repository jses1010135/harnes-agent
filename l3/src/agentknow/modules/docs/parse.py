"""A document's bytes -> its sections (D9)."""

import io
import re
from pathlib import PurePosixPath
from typing import TypedDict

from pypdf import PdfReader

SUPPORTED = (".md", ".txt", ".pdf")

_TEXT_SECTION = 1500  # characters
_HEADING = re.compile(r" {0,3}#{1,6}[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*")
_FENCES = ("```", "~~~")


class Section(TypedDict):
    title: str
    body: str
    span: dict  # md: {start_line, end_line} from 1; txt: {start, end}; pdf: {page}


def _markdown(file_name: str, text: str) -> list[Section]:
    """One section per heading, the heading line included; text before the first heading is a
    section named after the file. A "#" inside a code fence is not a heading."""
    lines = [line.removesuffix("\r") for line in text.split("\n")]
    starts: list[tuple[int, str]] = [(0, file_name)]
    fence = None
    for number, line in enumerate(lines):
        mark = line.lstrip()[:3]
        if fence is not None:
            if mark == fence:
                fence = None
        elif mark in _FENCES:
            fence = mark
        elif heading := _HEADING.fullmatch(line):
            starts.append((number, heading[1] or file_name))
    ends = [number for number, _ in starts[1:]] + [len(lines)]
    sections = []
    for (start, title), end in zip(starts, ends):
        while end > start and not lines[end - 1].strip():
            end -= 1
        body = "\n".join(lines[start:end])
        if body.strip():
            sections.append(Section(
                title=title, body=body, span={"start_line": start + 1, "end_line": end}))
    return sections


def _text(file_name: str, text: str) -> list[Section]:
    sections = []
    for number, start in enumerate(range(0, len(text), _TEXT_SECTION), start=1):
        body = text[start:start + _TEXT_SECTION]
        sections.append(Section(
            title=f"{file_name} #{number}", body=body,
            span={"start": start, "end": start + len(body)}))
    return sections


def _pdf(file_name: str, data: bytes) -> list[Section]:
    """One section per page, empty ones too, so that #s{n} is page n."""
    sections = []
    for number, page in enumerate(PdfReader(io.BytesIO(data)).pages, start=1):
        # A broken font map can give lone surrogates, which cannot be stored.
        body = page.extract_text().encode("utf-8", "replace").decode("utf-8")
        sections.append(Section(
            title=f"{file_name} p.{number}", body=body, span={"page": number}))
    return sections


def parse_document(file_name: str, data: bytes) -> list[Section]:
    """ValueError for a suffix that is not supported, or text that is not UTF-8."""
    suffix = PurePosixPath(file_name).suffix.lower()
    if suffix == ".pdf":
        return _pdf(file_name, data)
    if suffix not in SUPPORTED:
        raise ValueError(f"unsupported document type: {file_name}")
    text = data.decode("utf-8-sig")
    return (_markdown if suffix == ".md" else _text)(file_name, text)
