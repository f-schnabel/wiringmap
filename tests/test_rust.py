"""Rust support, from a hand-written SCIP index: no rust-analyzer needed to run these."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from conftest import call_targets, edge

from wiringmap.builder import build_graph
from wiringmap.parsers import rust
from wiringmap.parsers.scip import parse_descriptors, read_index

PKG = "rust-analyzer cargo demo 0.1.0 "
SERDE = "rust-analyzer cargo serde_json 1.0.0 "
ALLOC = "rust-analyzer cargo alloc https://github.com/rust-lang/rust/library/alloc "


# A tiny protobuf writer for the few SCIP fields wiringmap reads ---------------------------


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _bytes(number: int, payload: bytes) -> bytes:
    return _varint(number << 3 | 2) + _varint(len(payload)) + payload


def _int(number: int, value: int) -> bytes:
    return _varint(number << 3) + _varint(value)


def _packed(number: int, values: list[int]) -> bytes:
    return _bytes(number, b"".join(_varint(v) for v in values))


def occ(symbol: str, at: list[int], roles: int = 0, body: list[int] | None = None) -> bytes:
    data = _packed(1, at) + _bytes(2, symbol.encode()) + (_int(3, roles) if roles else b"")
    return data + (_packed(7, body) if body else b"")


def define(symbol: str, at: list[int], body: list[int] | None = None) -> bytes:
    return occ(symbol, at, roles=1, body=body)


def info(symbol: str, signature: str = "", doc: str = "") -> bytes:
    data = _bytes(1, symbol.encode())
    if doc:
        data += _bytes(3, doc.encode())
    if signature:
        data += _bytes(7, _bytes(5, signature.encode()))
    return data


def document(path: str, occurrences: list[bytes], symbols: list[bytes] = ()) -> bytes:
    data = _bytes(1, path.encode()) + b"".join(_bytes(2, o) for o in occurrences)
    return data + b"".join(_bytes(3, s) for s in symbols)


def index(*documents: bytes) -> bytes:
    return b"".join(_bytes(2, d) for d in documents)


# The project ------------------------------------------------------------------------------

FILES = {
    "Cargo.toml": '[package]\nname = "demo"\n',
    "src/lib.rs": "pub mod net;\nuse net::Client;\npub fn run() {\n    net::fetch();\n}\n",
    "src/net.rs": "pub struct Client { url: String }\n"
    + "// ...\n" * 25
    + "#[cfg(test)]\nmod tests {\n    use crate::run;\n    fn t() { run(); }\n}\n"
    + "#[test]\nfn loose() { fetch(); }\n",
    "src/main.rs": "fn main() {\n    demo::run();\n}\n",
    "tests/smoke.rs": "fn helper() {}\nfn smoke() { helper(); }\n",
    "tests/other.rs": "fn helper() {}\nfn other() { helper(); }\n",
    "src/orphan.rs": "fn lost() {}\n",
}

INDEX = index(
    document(
        "src/lib.rs",
        [
            define(PKG + "crate/", [0, 0, 5, 0], [0, 0, 5, 0]),
            occ(PKG + "net/", [0, 8, 11]),  # `pub mod net;` is structure, not a dependency
            occ(PKG + "net/Client#", [1, 9, 15], roles=2),  # `use net::Client;`
            define(PKG + "run().", [2, 7, 10], [2, 0, 4, 1]),
            occ(PKG + "net/fetch().", [3, 9, 14]),
        ],
        [info(PKG + "run().", "pub fn run()", doc="Run the demo.")],
    ),
    document(
        "src/net.rs",
        [
            define(PKG + "net/", [0, 0, 40, 0], [0, 0, 40, 0]),
            define(PKG + "net/Client#", [0, 11, 17], [0, 0, 0, 33]),
            define(PKG + "net/Client#url.", [0, 20, 23]),
            define(PKG + "net/impl#[Client]get().", [2, 7, 10], [2, 4, 4, 5]),
            define(PKG + "net/impl#[Client][`From<&'a str>`]from().", [6, 7, 11], [6, 4, 6, 40]),
            define(PKG + "net/impl#[Client][`From<String>`]from().", [8, 7, 11], [8, 4, 8, 40]),
            define(PKG + "net/Greeter#", [10, 10, 17], [10, 0, 12, 1]),
            define(PKG + "net/Greeter#hello().", [11, 7, 12], [11, 4, 11, 20]),
            define(PKG + "net/impl#[Client][Greeter]hello().", [14, 7, 12], [14, 4, 14, 30]),
            define(PKG + "net/fetch().", [20, 7, 12], [20, 0, 25, 1]),
            occ(SERDE + "to_string().", [21, 4, 13]),
            occ(ALLOC + "vec/Vec#new().", [22, 4, 12]),
            occ(PKG + "net/impl#[Client]get().", [23, 11, 14]),
            occ(PKG + "net/Client#url.", [24, 4, 7]),
            define(PKG + "net/tests/", [27, 4, 9], [26, 0, 30, 1]),
            occ(PKG + "run().", [28, 15, 18], roles=2),
            define(PKG + "net/tests/t().", [29, 7, 8], [29, 4, 29, 21]),
            occ(PKG + "run().", [29, 13, 16]),
            define(PKG + "net/loose().", [32, 3, 8], [31, 0, 32, 23]),
            occ(PKG + "net/fetch().", [32, 13, 18]),
        ],
        [
            info(PKG + "net/Client#", "pub struct Client"),
            info(PKG + "net/Greeter#", "pub trait Greeter"),
            info(PKG + "net/fetch().", "pub fn fetch(\n    url: &str,\n) -> String"),
        ],
    ),
    document(
        "src/main.rs",
        [
            define(PKG + "crate/", [0, 0, 3, 0], [0, 0, 3, 0]),
            define(PKG + "main().", [0, 3, 7], [0, 0, 2, 1]),
            occ(PKG + "run().", [1, 10, 13]),
        ],
    ),
    # Every crate root of a package shares one symbol namespace: both tests define helper().
    document(
        "tests/smoke.rs",
        [
            define(PKG + "crate/", [0, 0, 2, 0], [0, 0, 2, 0]),
            define(PKG + "helper().", [0, 3, 9], [0, 0, 0, 14]),
            define(PKG + "smoke().", [1, 3, 8], [1, 0, 1, 24]),
            occ(PKG + "helper().", [1, 13, 19]),
        ],
    ),
    document(
        "tests/other.rs",
        [
            define(PKG + "crate/", [0, 0, 2, 0], [0, 0, 2, 0]),
            define(PKG + "helper().", [0, 3, 9], [0, 0, 0, 14]),
            define(PKG + "other().", [1, 3, 8], [1, 0, 1, 24]),
            occ(PKG + "helper().", [1, 13, 19]),
        ],
    ),
)


@pytest.fixture
def rust_graph(make_repo, monkeypatch):
    root = make_repo(FILES)
    cache = root / ".wiringmap" / "rust.scip"
    cache.parent.mkdir()
    cache.write_bytes(INDEX)
    os.utime(cache, (2**31, 2**31))  # newer than every source file, so it is reused
    monkeypatch.setattr(rust, "find_rust_analyzer", lambda: pytest.fail("index not reused"))
    return build_graph(root, rust_index=lambda: cache)


def test_files_are_modules_named_by_crate_and_module_path(rust_graph):
    modules = {n.path: n.id for n in rust_graph.nodes.values() if n.kind == "module"}
    assert modules == {
        "src/lib.rs": "demo",
        "src/net.rs": "demo.net",
        "src/main.rs": "demo.main",
        "tests/smoke.rs": "demo.tests.smoke",
        "tests/other.rs": "demo.tests.other",
        "src/orphan.rs": "src.orphan",
    }
    assert edge(rust_graph, "contains", "dir:src", "demo.net")
    assert "parse_error" in rust_graph.nodes["src.orphan"].attrs


def test_types_functions_and_methods(rust_graph):
    nodes = rust_graph.nodes
    assert nodes["demo.net:Client"].kind == "class"
    assert nodes["demo.net:Client"].attrs["rust"] == "struct"
    assert nodes["demo.net:Greeter"].attrs["rust"] == "trait"
    assert nodes["demo.net:Client.get"].kind == "method"
    assert nodes["demo.net:fetch"].kind == "function"
    assert nodes["demo.net:fetch"].signature == "(url: &str) -> String"
    assert nodes["demo:run"].docstring == "Run the demo."
    assert (nodes["demo:run"].line, nodes["demo:run"].end_line) == (3, 5)
    assert edge(rust_graph, "contains", "demo.net:Client", "demo.net:Client.get")
    assert "demo.net:Client.url" not in nodes  # fields are not nodes


def test_methods_of_several_impls_of_one_trait_stay_apart(rust_graph):
    assert "demo.net:Client.from[From<&str>]" in rust_graph.nodes
    assert "demo.net:Client.from[From<String>]" in rust_graph.nodes
    assert rust_graph.nodes["demo.net:Client.hello"].attrs["trait"] == "Greeter"


def test_calls_are_resolved_from_the_enclosing_function(rust_graph):
    assert call_targets(rust_graph, "demo:run") == {"demo.net:fetch": "resolved"}
    assert call_targets(rust_graph, "demo.net:fetch") == {"demo.net:Client.get": "resolved"}
    assert call_targets(rust_graph, "demo.main:main") == {"demo:run": "resolved"}


def test_crate_roots_sharing_a_symbol_link_to_their_own_definition(rust_graph):
    assert call_targets(rust_graph, "demo.tests.smoke:smoke") == {
        "demo.tests.smoke:helper": "resolved"
    }
    assert call_targets(rust_graph, "demo.tests.other:other") == {
        "demo.tests.other:helper": "resolved"
    }


def test_imports_link_files_and_record_used_names(rust_graph):
    imports = edge(rust_graph, "imports", "demo", "demo.net")
    assert imports and imports.attrs["names"] == ["Client"]
    assert edge(rust_graph, "imports", "demo.main", "demo")


def test_other_crates_are_external_packages(rust_graph):
    assert rust_graph.nodes["ext:serde_json"].attrs == {"stdlib": False}
    assert rust_graph.nodes["ext:alloc"].attrs == {"stdlib": True}
    assert edge(rust_graph, "imports", "demo.net", "ext:serde_json")
    # Standard library calls are everywhere; only other crates are listed.
    assert rust_graph.nodes["demo.net:fetch"].attrs["external_calls"] == ["serde_json::to_string"]


def test_trait_impls_are_inheritance(rust_graph):
    inherits = edge(rust_graph, "inherits", "demo.net:Client", "demo.net:Greeter")
    assert inherits and inherits.confidence == "inferred"


def test_main_is_an_entry_point(rust_graph):
    assert rust_graph.nodes["demo.main:main"].attrs["entry_point"] == "main"
    assert "entry_point" not in rust_graph.nodes["demo:run"].attrs


def test_test_code_and_links_only_it_makes_are_marked(rust_graph):
    nodes = rust_graph.nodes
    assert nodes["demo.tests.smoke"].attrs["test"]  # tests/ target
    assert nodes["demo.net:tests.t"].attrs["test"]  # inside `#[cfg(test)] mod tests`
    assert nodes["demo.net:loose"].attrs["test"]  # `#[test]`
    assert "test" not in nodes["demo.net"].attrs
    assert "test" not in nodes["demo.net:fetch"].attrs
    assert edge(rust_graph, "imports", "demo.net", "demo").attrs["test"]
    assert edge(rust_graph, "calls", "demo.net:loose", "demo.net:fetch").attrs["test"]
    # Also made by library code: not test-only.
    assert "test" not in edge(rust_graph, "imports", "demo", "demo.net").attrs


def test_without_rust_analyzer_files_are_still_shown(make_repo, monkeypatch):
    monkeypatch.setattr(rust, "find_rust_analyzer", lambda: None)
    graph = build_graph(make_repo({"Cargo.toml": "", "src/lib.rs": "pub fn f() {}\n"}))
    module = graph.nodes["src.lib"]
    assert module.kind == "module"
    assert "rust-analyzer is not installed" in module.attrs["parse_error"]


def test_scip_descriptors_and_ranges():
    assert [(d.name, d.suffix) for d in parse_descriptors("net/impl#[`Vec<T>`][Trait]m().")] == [
        ("net", "/"),
        ("impl", "#"),
        ("Vec<T>", "[]"),
        ("Trait", "[]"),
        ("m", "()"),
    ]
    (doc,) = read_index(index(document("a.rs", [occ(PKG + "f().", [3, 1, 4])])))
    assert doc.occurrences[0].range.start == (3, 1)
    assert doc.occurrences[0].range.end == (3, 4)


def test_index_is_rebuilt_when_a_rust_file_changes(make_repo, monkeypatch, tmp_path: Path):
    root = make_repo({"Cargo.toml": "", "src/lib.rs": "pub fn f() {}\n"})
    cache = tmp_path / "rust.scip"
    cache.write_bytes(b"")
    os.utime(cache, (1, 1))  # older than the sources
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs["env"]))
        config = json.loads(Path(cmd[cmd.index("--config-path") + 1]).read_text())
        assert config == rust.ANALYZER_CONFIG  # no build scripts, no proc-macros
        Path(cmd[cmd.index("--output") + 1]).write_bytes(b"")

    monkeypatch.setattr(rust, "find_rust_analyzer", lambda: "rust-analyzer")
    monkeypatch.setattr(rust.subprocess, "run", fake_run)
    build_graph(root, rust_index=lambda: cache)
    ((cmd, env),) = calls
    assert cmd[:2] == ["rust-analyzer", "scip"]
    assert env["CARGO_NET_OFFLINE"] == "true"
    assert cache.is_file()
