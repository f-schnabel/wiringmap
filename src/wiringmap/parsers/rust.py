"""Rust support: link a Cargo project through rust-analyzer's SCIP index.

rust-analyzer resolves every name the way the compiler does, including method calls,
trait methods and macros. wiringmap asks it for a SCIP index (``rust-analyzer scip``)
and turns that into the same graph the Python resolver builds:

* every ``.rs`` file is a module, named by its crate and module path
  (``my_crate.net.http``);
* structs, enums, unions, traits and type aliases are classes, functions are functions,
  and functions in ``impl`` or ``trait`` blocks are methods (``Type.method``);
* a reference from one function to another is a ``calls`` edge, any reference from one
  file to another is an ``imports`` edge, and ``impl Trait for Type`` is an ``inherits``
  edge.

Because the index is compiler-accurate, every call edge is ``resolved``.
"""

from __future__ import annotations

import bisect
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from wiringmap.graph import CodeGraph, Confidence, Edge, EdgeKind, Node, NodeKind
from wiringmap.parsers.scip import Descriptor, Document, Range, SymbolInfo, load_index, parse_symbol
from wiringmap.scanner import SourceFile

STD_CRATES = frozenset({"std", "core", "alloc", "proc_macro", "test"})
SIDE_TARGETS = ("tests", "examples", "benches")
CARGO_FILES = frozenset({"Cargo.toml", "Cargo.lock", "rust-toolchain", "rust-toolchain.toml"})
INDEX_TIMEOUT = 1800  # seconds; large workspaces take minutes on a cold start
MAX_EXTERNAL_CALLS = 30
_TYPE_KEYWORDS = ("struct", "enum", "union", "trait", "type")
_GENERICS = re.compile(r"<.*>")
_SPACES = re.compile(r"\s+")
_LIFETIME = re.compile(r"'\w+\s*")
_PATH_PREFIX = re.compile(r"\b\w+::")
# `#[cfg(test)]`, `#[cfg(all(test, ...))]`, `#[test]`, `#[tokio::test]`
_TEST_ATTR = re.compile(r"#\[\s*(?:cfg\s*\(\s*(?:all\s*\(\s*)?test\b|(?:\w+\s*::\s*)*test\s*\])")


# Indexing ------------------------------------------------------------------------------


def find_rust_analyzer() -> str | None:
    return shutil.which("rust-analyzer")


# `rust-analyzer scip` always runs `cargo check` to collect build-script output and
# proc-macro libraries, ignoring `enable: false`; replacing that command with one that
# prints nothing means no build script or proc-macro runs. Their output (generated code,
# derive expansions) is simply missing from the index. The no-op is an isolated Python
# (-I -S): no PYTHON* variables, site or user packages are loaded.
# Cargo and rustup still honour repository configuration (.cargo/config.toml,
# rust-toolchain.toml), which can name other tools: this is not a sandbox.
ANALYZER_CONFIG = {
    "cargo": {
        "buildScripts": {"enable": False, "overrideCommand": [sys.executable, "-I", "-S", "-c", ""]}
    },
    "procMacro": {"enable": False},
}


def index_project(root: Path, files: list[SourceFile], cache: Path) -> list[Document]:
    """Index ``root`` with rust-analyzer, reusing ``cache`` while no Rust or Cargo file changed.

    Build scripts and proc-macros stay off and Cargo runs offline, so indexing neither runs
    project code nor touches the network. Raises ``RuntimeError`` with a readable message
    when indexing is impossible.
    """
    for path in (cache, cache.parent):
        if path.is_symlink():
            raise RuntimeError(f"refusing to use {path}: it is a symbolic link")
    newest = max(
        ((root / f.path).stat().st_mtime for f in files if _affects_index(f.path)),
        default=0.0,
    )
    if cache.is_file() and cache.stat().st_mtime >= newest:
        return load_index(cache)
    binary = find_rust_analyzer()
    if binary is None:
        raise RuntimeError(
            "rust-analyzer is not installed; install it with `rustup component add rust-analyzer`"
        )
    cache.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache.parent) as scratch:
        config = Path(scratch) / "config.json"
        config.write_text(json.dumps(ANALYZER_CONFIG), encoding="utf-8")
        output = Path(scratch) / "index.scip"
        try:
            subprocess.run(
                [binary, "scip", str(root), "--output", str(output), "--config-path", str(config)],
                check=True,
                capture_output=True,
                timeout=INDEX_TIMEOUT,
                env={**os.environ, "CARGO_NET_OFFLINE": "true"},
            )
        except subprocess.CalledProcessError as exc:
            lines = exc.stderr.decode("utf-8", errors="replace").strip().splitlines()
            raise RuntimeError(
                f"rust-analyzer could not index the project: {lines[-1] if lines else '?'}"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("rust-analyzer took too long to index the project") from exc
        # Written beside the cache, then moved: a link planted at the cache path is
        # replaced, never followed.
        os.replace(output, cache)
    return load_index(cache)


def _affects_index(path: str) -> bool:
    return path.endswith(".rs") or posixpath.basename(path) in CARGO_FILES


# Naming --------------------------------------------------------------------------------


def _type_name(raw: str) -> str:
    """``State<'g>`` -> ``State``; ``&mut Vec<T>`` -> ``Vec``; ``[T]`` stays ``[T]``."""
    name = _GENERICS.sub("", raw).strip().lstrip("&").strip()
    for prefix in ("mut ", "dyn "):
        name = name.removeprefix(prefix)
    return name.split("::")[-1].strip() or raw


def _trait_text(raw: str) -> str:
    """``From<&'a std::rc::Rc<T>>`` -> ``From<&Rc<T>>``: short, but keeps impls apart."""
    text = _LIFETIME.sub("", raw)
    text = _PATH_PREFIX.sub("", text)
    return text.replace(" ", "")


def _path_id(path: str) -> str:
    return path.removesuffix(".rs").replace("/", ".")


def _rust_kind(signature: str) -> str | None:
    words = signature.replace("(", " ").split()
    for keyword in _TYPE_KEYWORDS:
        if keyword in words[:6]:
            return keyword
    return None


def _fn_signature(name: str, signature: str) -> str | None:
    """The part after the name: ``<'a>(x: &'a str) -> bool``."""
    text = _SPACES.sub(" ", signature).strip()
    match = re.search(r"\bfn\s+" + re.escape(name) + r"\b", text)
    if not match:
        return None
    rest = text[match.end() :].strip()
    return rest.replace("( ", "(").replace(", )", ")").replace(" )", ")") or None


def _docstring(info: SymbolInfo | None) -> str | None:
    if not info:
        return None
    text = "\n\n".join(d.strip() for d in info.documentation if d.strip())
    return text[:1000] or None


# Resolution ----------------------------------------------------------------------------


@dataclass
class _Item:
    """A definition that becomes a node: class, function or method."""

    symbol: str
    kind: str
    name: str
    qual: str
    owner_qual: str | None  # the enclosing type or function, if any
    trait: str | None  # for methods in `impl Trait for Type`
    where: Range
    body: Range | None
    info: SymbolInfo | None
    rust: str | None = None
    node_id: str = ""
    trait_text: str | None = None  # the trait as written, generics included


@dataclass
class _File:
    source: SourceFile
    doc: Document | None
    module_id: str = ""
    prefix: tuple[str, ...] = ()  # module path in symbols, e.g. ("net", "http")
    package: str = ""
    primary: bool = True  # library code, not a binary, test, example or bench root
    symbol: str = ""  # the module symbol of this file
    test: bool = False  # only compiled for tests: under tests/ or a `#[cfg(test)]` module
    test_ranges: list[Range] = field(default_factory=list)  # `#[cfg(test)]` modules, `#[test]` fns
    items: list[_Item] = field(default_factory=list)
    bodies: list[tuple[Range, str]] = field(default_factory=list)  # (body, node id), by start
    # Every crate root of a package shares one symbol namespace, so two test files can
    # both define `helper()`: a file's own definitions win over everyone else's.
    local_node: dict[str, str] = field(default_factory=dict)
    local_module: dict[str, str] = field(default_factory=dict)


class RustResolver:
    """Adds Rust modules, definitions and their links to ``graph``."""

    def __init__(
        self,
        graph: CodeGraph,
        root: Path,
        files: list[SourceFile],
        docs: list[Document] | None,
        error: str | None = None,
    ) -> None:
        self.graph = graph
        self.root = root
        self.error = error
        by_path = {d.path: d for d in docs or []}
        self.files = [_File(f, by_path.get(f.path)) for f in files]
        self.packages: set[str] = set()
        self.symbol_node: dict[str, str] = {}  # definition symbol -> node id
        self.symbol_module: dict[str, str] = {}  # definition symbol -> module id
        self.symbol_primary: dict[str, bool] = {}  # whether that definition is library code
        self.module_symbols: set[str] = set()  # symbols that are modules (`mod x;`)
        self.traits: dict[str, list[str]] | None = None  # trait name -> class ids, built lazily

    def build(self) -> None:
        self._name_modules()
        self._find_tests()
        for f in self.files:
            self._add_module(f)
        for f in self.files:
            self._add_definitions(f)
        for f in self.files:
            self._add_references(f)

    # Modules ---------------------------------------------------------------------------

    def _name_modules(self) -> None:
        wanted: dict[str, list[_File]] = defaultdict(list)
        for f in self.files:
            file_symbol = self._file_symbol(f)
            if file_symbol is None:
                f.module_id = _path_id(f.source.path)
                continue
            f.symbol, package, path = file_symbol
            self.packages.add(package)
            f.package = package
            f.prefix = tuple(path)
            name, f.primary = self._module_name(f.source.path, package, path)
            f.test = name.startswith(f"{package.replace('-', '_')}.tests.")
            wanted[name].append(f)
        for name, owners in wanted.items():
            for f in owners:
                # Two files claiming one name (a binary's module shadowing the library's)
                # both fall back to their path, so neither silently wins.
                f.module_id = name if len(owners) == 1 else _path_id(f.source.path)

    def _file_symbol(self, f: _File) -> tuple[str, str, list[str]] | None:
        """The symbol, crate and module path of the module this file defines."""
        if f.doc is None:
            return None
        for occ in f.doc.occurrences:
            if not occ.is_definition or occ.range.start != (0, 0) or not occ.symbol.endswith("/"):
                continue
            symbol = parse_symbol(occ.symbol)
            if symbol is None or symbol.is_local:
                continue
            self.module_symbols.add(occ.symbol)
            names = [d.name for d in symbol.descriptors if d.suffix == "/"]
            return occ.symbol, symbol.package, [] if names == ["crate"] else names
        return None

    @staticmethod
    def _module_name(path: str, package: str, module_path: list[str]) -> tuple[str, bool]:
        """The module id, and whether the file is library code."""
        crate = package.replace("-", "_")
        parts = path.split("/")
        stem = parts[-1].removesuffix(".rs")
        for target in SIDE_TARGETS:
            if target in parts[:-1]:
                # Each test, example or bench is its own crate root, and `#[path]` modules
                # inside them reuse names freely: their path is the only unique name.
                below = parts[len(parts) - parts[::-1].index(target) :]
                inner = [p.removesuffix(".rs") for p in below if p != "mod.rs"]
                return ".".join([crate, target, *inner]), False
        if not module_path:
            if parts[-2:] == ["src", "lib.rs"]:
                return crate, True
            if "bin" in parts[:-1]:
                return f"{crate}.bin.{stem}", False
            return f"{crate}.{stem}", False  # src/main.rs, build.rs
        return ".".join([crate, *module_path]), True

    def _find_tests(self) -> None:
        """Mark `#[cfg(test)]` modules and `#[test]` functions, and files that are test modules.

        The index has no attributes, but a definition's enclosing range starts at its
        attributes, so the text up to its name holds them.
        """
        test_modules: list[str] = []
        for f in self.files:
            if f.doc is None:
                continue
            lines: list[str] | None = None
            for occ in f.doc.occurrences:
                if not occ.is_definition or occ.enclosing is None:
                    continue
                if not occ.symbol.endswith(("/", ").")) or occ.symbol.startswith("local "):
                    continue
                if lines is None:
                    lines = self._lines(f.source)
                header = "\n".join(lines[occ.enclosing.start[0] : occ.range.start[0] + 1])
                if _TEST_ATTR.search(header):
                    f.test_ranges.append(occ.enclosing)
                    if occ.symbol.endswith("/"):
                        test_modules.append(occ.symbol)
        for f in self.files:
            if f.symbol and any(f.symbol.startswith(m) for m in test_modules):
                f.test = True

    @staticmethod
    def _in_test(f: _File, pos: tuple[int, int]) -> bool:
        return f.test or any(r.contains(pos) for r in f.test_ranges)

    def _link(self, edge: Edge, test: bool) -> None:
        """Add ``edge``; it is marked ``test`` while only test code makes it."""
        new = edge.key not in self.graph.edges
        stored = self.graph.add_edge(edge)
        if new and test:
            stored.attrs["test"] = True
        elif not test:
            stored.attrs.pop("test", None)

    def _add_module(self, f: _File) -> None:
        attrs: dict = {}
        if f.test:
            attrs["test"] = True
        if f.doc is None and self.error:
            attrs["parse_error"] = self.error
        elif f.doc is None or not f.package:
            attrs["parse_error"] = "not indexed: not part of any Cargo target rust-analyzer loaded"
        self.graph.add_node(
            Node(
                id=f.module_id,
                kind=NodeKind.MODULE,
                name=posixpath.basename(f.source.path),
                path=f.source.path,
                loc=self._loc(f.source),
                attrs=attrs,
            )
        )
        parent = posixpath.dirname(f.source.path) or "."
        self.graph.add_edge(Edge(f"dir:{parent}", f.module_id, EdgeKind.CONTAINS))
        if f.doc:
            for occ in f.doc.occurrences:
                if occ.is_definition and occ.symbol in self.module_symbols:
                    self._define(f, occ.symbol, f.module_id)

    def _define(self, f: _File, symbol: str, node: str | None) -> None:
        """Record where ``symbol`` is defined; ``node`` is None for fields, variants and such."""
        if node:
            f.local_node[symbol] = node
        f.local_module[symbol] = f.module_id
        known = self.symbol_primary.get(symbol)
        if known is None or (f.primary and not known):
            if node:
                self.symbol_node[symbol] = node
            self.symbol_module[symbol] = f.module_id
            self.symbol_primary[symbol] = f.primary

    def _lookup(self, f: _File, symbol: str) -> tuple[str | None, str | None]:
        """(module, node) defining ``symbol``, preferring this file's own definition."""
        if symbol in f.local_module:
            return f.local_module[symbol], f.local_node.get(symbol)
        return self.symbol_module.get(symbol), self.symbol_node.get(symbol)

    def _lines(self, source: SourceFile) -> list[str]:
        try:
            return (
                (self.root / source.path).read_text(encoding="utf-8", errors="replace").splitlines()
            )
        except OSError:
            return []

    def _loc(self, source: SourceFile) -> int | None:
        if not source.parsable:
            return None
        return sum(1 for line in self._lines(source) if line.strip())

    # Definitions -----------------------------------------------------------------------

    def _add_definitions(self, f: _File) -> None:
        if f.doc is None or not f.package:
            return
        infos = {s.symbol: s for s in f.doc.symbols}
        for occ in f.doc.occurrences:
            if not occ.is_definition or occ.symbol in self.module_symbols:
                continue
            symbol = parse_symbol(occ.symbol)
            if symbol is None or symbol.is_local or symbol.package != f.package:
                continue
            item = self._item(f, occ.symbol, symbol.descriptors, occ.range, occ.enclosing, infos)
            if item is None:
                # Fields, variants, constants and inline modules belong to their file.
                self._define(f, occ.symbol, None)
                continue
            f.items.append(item)
        self._assign_ids(f)
        for item in f.items:
            self._add_item(f, item)
        for item in f.items:
            self.graph.add_edge(Edge(self._parent_of(f, item), item.node_id, EdgeKind.CONTAINS))
        f.bodies.sort(key=lambda b: (b[0].start, (-b[0].end[0], -b[0].end[1])))

    def _item(
        self,
        f: _File,
        symbol: str,
        descriptors: tuple[Descriptor, ...],
        where: Range,
        body: Range | None,
        infos: dict[str, SymbolInfo],
    ) -> _Item | None:
        rest = list(descriptors)
        prefix = list(f.prefix)
        if [d.name for d in rest[: len(prefix)] if d.suffix == "/"] == prefix:
            rest = rest[len(prefix) :]
        quals: list[str] = []
        owner_is_type = False
        trait = None
        i = 0
        while i < len(rest):
            d = rest[i]
            last = i == len(rest) - 1
            if d.suffix == "/":  # inline module: part of the name, not a node
                quals.append(d.name)
                owner_is_type = False
            elif (
                d.suffix == "#"
                and d.name == "impl"
                and i + 1 < len(rest)
                and rest[i + 1].suffix == "[]"
            ):
                quals.append(_type_name(rest[i + 1].name))
                i += 1
                if i + 1 < len(rest) and rest[i + 1].suffix == "[]":
                    trait = rest[i + 1].name
                    i += 1
                owner_is_type = True
            elif d.suffix == "#":
                if last:
                    info = infos.get(symbol)
                    return _Item(
                        symbol, NodeKind.CLASS, d.name, ".".join([*quals, d.name]),
                        ".".join(quals) or None, None, where, body, info,
                        rust=_rust_kind(info.signature) if info else None,
                    )  # fmt: skip
                quals.append(d.name)
                owner_is_type = True
            elif d.suffix in ("()", "!"):
                if last:
                    kind = NodeKind.METHOD if owner_is_type else NodeKind.FUNCTION
                    written = trait if owner_is_type else None
                    return _Item(
                        symbol, kind, d.name, ".".join([*quals, d.name]),
                        ".".join(quals) or None, _type_name(written) if written else None,
                        where, body, infos.get(symbol),
                        rust="macro" if d.suffix == "!" else None,
                        trait_text=_trait_text(written) if written else None,
                    )  # fmt: skip
                quals.append(d.name)
                owner_is_type = False
                trait = None
            else:  # field, variant, constant, parameter, type parameter
                return None
            i += 1
        return None

    @staticmethod
    def _assign_ids(f: _File) -> None:
        """``module:qual``; methods of different trait impls with one name get ``[Trait<T>]``."""
        by_qual: dict[str, list[_Item]] = defaultdict(list)
        for item in f.items:
            by_qual[item.qual].append(item)
        taken: Counter[str] = Counter()
        for qual, items in by_qual.items():
            for item in items:
                qual_id = (
                    f"{qual}[{item.trait_text}]" if len(items) > 1 and item.trait_text else qual
                )
                taken[qual_id] += 1
                if taken[qual_id] > 1:
                    qual_id = f"{qual_id}+{taken[qual_id] - 1}"
                item.node_id = f"{f.module_id}:{qual_id}"

    def _add_item(self, f: _File, item: _Item) -> None:
        span = item.body or item.where
        attrs: dict = {}
        if item.rust:
            attrs["rust"] = item.rust
        if item.trait:
            attrs["trait"] = item.trait
        if self._in_test(f, item.where.start):
            attrs["test"] = True
        signature = None
        if item.kind != NodeKind.CLASS and item.info and item.rust != "macro":
            signature = _fn_signature(item.name, item.info.signature)
        if item.name == "main" and item.kind == NodeKind.FUNCTION and not item.owner_qual:
            path = f.source.path
            if not f.prefix and (path.endswith("main.rs") or "/bin/" in f"/{path}"):
                attrs["entry_point"] = "main"
        self.graph.add_node(
            Node(
                id=item.node_id,
                kind=item.kind,
                name=item.name,
                path=f.source.path,
                line=span.start[0] + 1,
                end_line=span.end[0] + 1,
                docstring=_docstring(item.info),
                signature=signature,
                attrs=attrs,
            )
        )
        self._define(f, item.symbol, item.node_id)
        if item.body:
            f.bodies.append((item.body, item.node_id))

    def _parent_of(self, f: _File, item: _Item) -> str:
        if item.owner_qual:
            owner = f"{f.module_id}:{item.owner_qual}"
            if owner in self.graph.nodes:
                return owner
        return f.module_id

    # References ------------------------------------------------------------------------

    def _add_references(self, f: _File) -> None:
        if f.doc is None or not f.package:
            return
        starts = [body.start for body, _ in f.bodies]
        external_calls: dict[str, list[str]] = defaultdict(list)
        for occ in f.doc.occurrences:
            if occ.is_definition or occ.symbol.startswith("local "):
                continue
            line = occ.range.start[0] + 1
            test = self._in_test(f, occ.range.start)
            if occ.symbol in self.module_symbols and not occ.is_import:
                continue  # `mod x;` and path segments are structure, not use
            target_module, target = self._lookup(f, occ.symbol)
            if target_module is None:
                self._add_external(
                    f,
                    occ.symbol,
                    occ.is_import,
                    test,
                    line,
                    starts,
                    occ.range.start,
                    external_calls,
                )
                continue
            if target_module != f.module_id:
                attrs = {"names": [self._display_name(occ.symbol)]} if occ.is_import else {}
                self._link(
                    Edge(f.module_id, target_module, EdgeKind.IMPORTS, line=line, attrs=attrs), test
                )
            if occ.is_import or target is None:
                continue
            if self.graph.nodes[target].kind not in (NodeKind.FUNCTION, NodeKind.METHOD):
                continue
            caller = self._enclosing(f, starts, occ.range.start) or f.module_id
            if caller != target:
                self._link(
                    Edge(caller, target, EdgeKind.CALLS, confidence=Confidence.RESOLVED, line=line),
                    test,
                )
        for caller, calls in external_calls.items():
            self.graph.nodes[caller].attrs["external_calls"] = calls[:MAX_EXTERNAL_CALLS]
        self._add_inherits(f)

    @staticmethod
    def _enclosing(f: _File, starts: list[tuple[int, int]], pos: tuple[int, int]) -> str | None:
        """The innermost class or function whose body contains ``pos``."""
        i = bisect.bisect_right(starts, pos) - 1
        while i >= 0:
            body, node = f.bodies[i]
            if body.contains(pos):
                return node
            i -= 1
        return None

    def _add_external(
        self,
        f: _File,
        raw: str,
        is_import: bool,
        test: bool,
        line: int,
        starts: list[tuple[int, int]],
        pos: tuple[int, int],
        external_calls: dict[str, list[str]],
    ) -> None:
        symbol = parse_symbol(raw)
        if symbol is None or symbol.is_local or not symbol.package:
            return
        if symbol.package in self.packages:
            return  # a project symbol from a file that was not scanned
        crate = symbol.package
        ext = f"ext:{crate}"
        self.graph.add_node(
            Node(id=ext, kind=NodeKind.EXTERNAL, name=crate, attrs={"stdlib": crate in STD_CRATES})
        )
        attrs = {"names": [self._display_name(raw)]} if is_import else {}
        self._link(Edge(f.module_id, ext, EdgeKind.IMPORTS, line=line, attrs=attrs), test)
        if is_import or crate in STD_CRATES or not symbol.descriptors:
            return
        if symbol.descriptors[-1].suffix not in ("()", "!"):
            return
        caller = self._enclosing(f, starts, pos)
        if caller is None:
            return
        name = "::".join(
            [
                crate.replace("-", "_"),
                *(d.name for d in symbol.descriptors if d.suffix in ("#", "()", "!")),
            ]
        )
        calls = external_calls[caller]
        if name not in calls:
            calls.append(name)

    def _add_inherits(self, f: _File) -> None:
        """``impl Trait for Type``: the type inherits the trait, when both are in the project.

        The index names the trait only as written, so it is matched by name: a trait in the
        same crate first, otherwise the only project trait with that name.
        """
        for item in f.items:
            if not item.trait:
                continue
            owner = self._parent_of(f, item)
            if self.graph.nodes[owner].kind != NodeKind.CLASS:
                continue
            trait = self._trait_named(item.trait, f.module_id.split(".")[0])
            if trait and trait != owner:
                self._link(
                    Edge(owner, trait, EdgeKind.INHERITS, confidence=Confidence.INFERRED),
                    self._in_test(f, item.where.start),
                )

    def _trait_named(self, name: str, crate: str) -> str | None:
        if self.traits is None:
            self.traits = defaultdict(list)
            for node in self.graph.nodes.values():
                if node.kind == NodeKind.CLASS and node.attrs.get("rust") == "trait":
                    self.traits[node.name].append(node.id)
        found = self.traits.get(name, [])
        local = [t for t in found if t.split(".")[0].split(":")[0] == crate]
        if len(local) == 1:
            return local[0]
        return found[0] if len(found) == 1 else None

    @staticmethod
    def _display_name(raw: str) -> str:
        symbol = parse_symbol(raw)
        if symbol is None or not symbol.descriptors:
            return raw
        return symbol.descriptors[-1].name
