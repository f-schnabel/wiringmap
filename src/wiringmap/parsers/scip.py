"""A small reader for SCIP indexes (https://github.com/sourcegraph/scip).

Language servers such as rust-analyzer write a SCIP index: every definition and reference
in a project, already resolved by the compiler front end. This module decodes the
protobuf by hand, reading only the fields wiringmap needs, so no protobuf dependency is
required.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

ROLE_DEFINITION = 1
ROLE_IMPORT = 2

Position = tuple[int, int]


def _varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = result = 0
    while True:
        byte = buf[i]
        i += 1
        result |= (byte & 0x7F) << shift
        if byte < 0x80:
            return result, i
        shift += 7


def _fields(buf: bytes) -> Iterator[tuple[int, int | bytes]]:
    """Yield (field number, value): an int for varints, bytes for everything else."""
    i, end = 0, len(buf)
    while i < end:
        key, i = _varint(buf, i)
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, i = _varint(buf, i)
            yield number, value
        elif wire == 2:
            size, i = _varint(buf, i)
            yield number, buf[i : i + size]
            i += size
        elif wire == 1:
            yield number, buf[i : i + 8]
            i += 8
        elif wire == 5:
            yield number, buf[i : i + 4]
            i += 4
        else:
            raise ValueError(f"unsupported protobuf wire type {wire}")


def _ints(value: int | bytes) -> list[int]:
    """A repeated int32 field, packed or not."""
    if isinstance(value, int):
        return [value]
    out, i = [], 0
    while i < len(value):
        number, i = _varint(value, i)
        out.append(number)
    return out


def _text(value: int | bytes) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else ""


@dataclass
class Range:
    start: Position
    end: Position

    @classmethod
    def parse(cls, numbers: list[int]) -> Range | None:
        if len(numbers) == 3:
            return cls((numbers[0], numbers[1]), (numbers[0], numbers[2]))
        if len(numbers) == 4:
            return cls((numbers[0], numbers[1]), (numbers[2], numbers[3]))
        return None

    def contains(self, pos: Position) -> bool:
        return self.start <= pos <= self.end


@dataclass
class Occurrence:
    range: Range
    symbol: str
    roles: int = 0
    enclosing: Range | None = None

    @property
    def is_definition(self) -> bool:
        return bool(self.roles & ROLE_DEFINITION)

    @property
    def is_import(self) -> bool:
        return bool(self.roles & ROLE_IMPORT)


@dataclass
class SymbolInfo:
    symbol: str
    documentation: list[str] = field(default_factory=list)
    signature: str = ""
    implements: list[str] = field(default_factory=list)


@dataclass
class Document:
    path: str
    occurrences: list[Occurrence] = field(default_factory=list)
    symbols: list[SymbolInfo] = field(default_factory=list)


def _occurrence(buf: bytes) -> Occurrence | None:
    numbers: list[int] = []
    enclosing: list[int] = []
    symbol, roles = "", 0
    for number, value in _fields(buf):
        if number == 1:
            numbers += _ints(value)
        elif number == 2:
            symbol = _text(value)
        elif number == 3 and isinstance(value, int):
            roles = value
        elif number == 7:
            enclosing += _ints(value)
    where = Range.parse(numbers)
    if where is None or not symbol:
        return None
    return Occurrence(where, symbol, roles, Range.parse(enclosing))


def _symbol_info(buf: bytes) -> SymbolInfo:
    info = SymbolInfo("")
    for number, value in _fields(buf):
        if number == 1:
            info.symbol = _text(value)
        elif number == 3:
            info.documentation.append(_text(value))
        elif number == 4 and isinstance(value, bytes):
            target, implementation = "", False
            for rel_number, rel_value in _fields(value):
                if rel_number == 1:
                    target = _text(rel_value)
                elif rel_number == 3:
                    implementation = bool(rel_value)
            if implementation and target:
                info.implements.append(target)
        elif number == 7 and isinstance(value, bytes):
            # signature_documentation is a Document whose `text` (field 5) is the signature
            for doc_number, doc_value in _fields(value):
                if doc_number == 5:
                    info.signature = _text(doc_value)
    return info


def _document(buf: bytes) -> Document:
    doc = Document("")
    for number, value in _fields(buf):
        if not isinstance(value, bytes):
            continue
        if number == 1:
            doc.path = _text(value).replace("\\", "/")
        elif number == 2:
            occurrence = _occurrence(value)
            if occurrence:
                doc.occurrences.append(occurrence)
        elif number == 3:
            doc.symbols.append(_symbol_info(value))
    return doc


def read_index(data: bytes) -> list[Document]:
    """The documents of a SCIP index (field 2 of the ``Index`` message)."""
    return [
        _document(value)
        for number, value in _fields(data)
        if number == 2 and isinstance(value, bytes)
    ]


def load_index(path: Path) -> list[Document]:
    return read_index(path.read_bytes())


# Symbols ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Descriptor:
    name: str
    # "/" namespace, "#" type, "." term, "()" method, "!" macro, "[]" type parameter,
    # "(param)" parameter, ":" meta
    suffix: str


@dataclass(frozen=True)
class Symbol:
    scheme: str
    manager: str
    package: str
    version: str
    descriptors: tuple[Descriptor, ...]

    @property
    def is_local(self) -> bool:
        return self.scheme == "local"


def _name(text: str, i: int) -> tuple[str, int]:
    if text[i] == "`":
        out, i = [], i + 1
        while i < len(text):
            if text[i] == "`":
                if i + 1 < len(text) and text[i + 1] == "`":
                    out.append("`")
                    i += 2
                    continue
                return "".join(out), i + 1
            out.append(text[i])
            i += 1
        return "".join(out), i
    j = i
    while j < len(text) and (text[j].isalnum() or text[j] in "_+-$"):
        j += 1
    return text[i:j], j


def parse_descriptors(text: str) -> tuple[Descriptor, ...]:
    out: list[Descriptor] = []
    i = 0
    while i < len(text):
        if text[i] in "[(":
            closing = "]" if text[i] == "[" else ")"
            name, i = _name(text, i + 1)
            if i < len(text) and text[i] == closing:
                i += 1
            out.append(Descriptor(name, "[]" if closing == "]" else "(param)"))
            continue
        name, i = _name(text, i)
        if i >= len(text):
            out.append(Descriptor(name, ""))
            break
        mark = text[i]
        if mark == "(":
            end = text.find(").", i)
            if end < 0:
                out.append(Descriptor(name, ""))
                break
            out.append(Descriptor(name, "()"))
            i = end + 2
        elif mark in "/#.!:":
            out.append(Descriptor(name, mark))
            i += 1
        else:  # not valid SCIP; keep what was read rather than guessing
            out.append(Descriptor(name + text[i:], ""))
            break
    return tuple(out)


def parse_symbol(text: str) -> Symbol | None:
    """``<scheme> <manager> <package> <version> <descriptors>``, or ``local <n>``."""
    if text.startswith("local "):
        return Symbol("local", "", "", "", ())
    parts = text.split(" ", 4)
    if len(parts) != 5:
        return None
    return Symbol(parts[0], parts[1], parts[2], parts[3], parse_descriptors(parts[4]))
