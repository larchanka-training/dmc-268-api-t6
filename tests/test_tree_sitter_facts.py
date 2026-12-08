"""AST facts of Python, TypeScript/TSX, JavaScript/JSX and Go sources."""

from __future__ import annotations

import pytest

from app.modules.reviews.application.ast_symbols import (
    AstFacts,
    AstLanguage,
    AstSymbol,
    ImportForm,
    ImportKind,
    SymbolKind,
    facts_from_json,
    facts_to_json,
    language_for_path,
)
from app.modules.reviews.infrastructure.tree_sitter_facts import ParseTimeout, extract_facts

_PYTHON = b'''"""Module doc."""
import os.path
import numpy as np
from .models import User as U, Role
from . import helpers
from pkg.sub import *

LIMIT = 10

@decorator
def handler(req: Request, limit=LIMIT) -> U:
    """Handle."""
    user = helpers.load(req)
    return user

class Service(Base):
    """Doc."""

    def run(self, x):
        return np.sum(x)
'''

_TYPESCRIPT = b"""import def, { a as b, c } from "./mod";
import * as ns from "../x";
import "./side";
/** Doc. */
export const handler = async (req: Req): Promise<void> => {
  const local = b(req);
};
export default class Foo extends Base {
  // method doc
  bar(x: number): ns.Type { return ns.make(x); }
}
export interface I { x: number }
type U = string | number;
const lazy = () => import("./lazy");
const cjs = require("./cjs");
function plain<T>(a: T): T { return a }
export { plain as renamed, U };
export * from "./re";
export declare function amb(x: number): void;
"""

_GO = b"""//go:build linux
// Package srv doc.
package srv

import (
	"fmt"
	al "example.com/m/pkg/util"
	_ "embed"
	. "math"
)

// Run does things.
// Second line.
func (s *Server) Run(ctx context.Context) error {
	x := al.Do()
	return fmt.Errorf("%v", x)
}

type (
	// Server doc.
	Server struct{ A int }
	Doer   interface{ Do() }
)
type ID = string
const Max, min = 3, 1
var count int
"""


def _facts(language: AstLanguage, source: bytes) -> AstFacts:
    return extract_facts(language, source, cpu_seconds=5.0)


def _symbol(facts: AstFacts, name: str | None) -> AstSymbol:
    return next(item for item in facts.symbols if item.name == name)


def _lines(symbol: AstSymbol) -> tuple[tuple[int, int], tuple[int, int], list[tuple[int, int]]]:
    declaration, signature = symbol.declaration_range, symbol.signature_ranges[0]
    return (
        (declaration.start_line, declaration.end_line),
        (signature.start_line, signature.end_line),
        [(item.start_line, item.end_line) for item in symbol.docstring_ranges],
    )


def test_language_is_chosen_by_extension() -> None:
    expected = {
        "a.py": AstLanguage.PYTHON,
        "a.pyi": AstLanguage.PYTHON,
        "src/a.ts": AstLanguage.TYPESCRIPT,
        "src/a.d.ts": AstLanguage.TYPESCRIPT,
        "a.tsx": AstLanguage.TSX,
        "a.js": AstLanguage.JAVASCRIPT,
        "a.jsx": AstLanguage.JAVASCRIPT,
        "a.mjs": AstLanguage.JAVASCRIPT,
        "a.cjs": AstLanguage.JAVASCRIPT,
        "cmd/main.go": AstLanguage.GO,
    }
    assert {path: language_for_path(path) for path in expected} == expected
    for path in ("README.md", "Makefile", ".py", "a.rb", "dir.py/file"):
        assert language_for_path(path) is None


def test_python_declarations_with_one_based_inclusive_lines() -> None:
    facts = _facts(AstLanguage.PYTHON, _PYTHON)

    assert [(item.kind, item.name, item.enclosing) for item in facts.symbols] == [
        (SymbolKind.VARIABLE, "LIMIT", None),
        (SymbolKind.FUNCTION, "handler", None),
        (SymbolKind.CLASS, "Service", None),
        (SymbolKind.METHOD, "run", 2),
    ]
    # The decorator belongs to the declaration and to its signature.
    assert _lines(_symbol(facts, "handler")) == ((10, 14), (10, 11), [(12, 12)])
    assert _lines(_symbol(facts, "Service")) == ((16, 20), (16, 16), [(17, 17)])
    assert _lines(_symbol(facts, "run")) == ((19, 20), (19, 19), [])
    handler = _symbol(facts, "handler")
    assert ("helpers", "load") in handler.member_references
    assert {"Request", "LIMIT", "U", "decorator"} <= set(handler.references)
    assert handler.local_bindings == ("limit", "req", "user")
    assert facts.has_errors is False


def test_python_imports_keep_module_names_and_local_bindings() -> None:
    facts = _facts(AstLanguage.PYTHON, _PYTHON)

    assert [
        (item.module, [(n.kind, n.name, n.alias) for n in item.names], item.line)
        for item in facts.imports
    ] == [
        ("os.path", [(ImportKind.MODULE, None, "os")], 2),
        ("numpy", [(ImportKind.MODULE, None, "np")], 3),
        (
            ".models",
            [(ImportKind.NAMED, "User", "U"), (ImportKind.NAMED, "Role", "Role")],
            4,
        ),
        (".", [(ImportKind.NAMED, "helpers", "helpers")], 5),
        ("pkg.sub", [(ImportKind.WILDCARD, None, None)], 6),
    ]


_PYTHON_LABELS = b"""from .store import save

def through_receiver(repository):
    return repository.save()

def by_keyword():
    return f(save=1)

def bare():
    return save()

def matched(point):
    match point:
        case Point(save=1):
            return 1
        case Color.save:
            return 2

def imports_locally():
    from .other import save as kept
    import pkg.save
    return kept

class Repository:
    @property
    def save(self):
        return 1
"""


def test_python_receiver_attribute_and_keyword_names_are_not_name_reads() -> None:
    facts = _facts(AstLanguage.PYTHON, _PYTHON_LABELS)

    receiver = _symbol(facts, "through_receiver")
    assert "save" not in receiver.references
    assert ("repository", "save") in receiver.member_references
    keyword = _symbol(facts, "by_keyword")
    assert "save" not in keyword.references
    assert "f" in keyword.references
    assert "save" in _symbol(facts, "bare").references


def test_python_pattern_import_and_method_names_are_not_name_reads() -> None:
    facts = _facts(AstLanguage.PYTHON, _PYTHON_LABELS)

    assert "Point" in _symbol(facts, "matched").references
    assert "kept" in _symbol(facts, "imports_locally").references
    assert "property" in _symbol(facts, "Repository").references
    for name in ("matched", "imports_locally", "Repository", "save"):
        assert "save" not in _symbol(facts, name).references, name


def test_typescript_declarations_exports_and_import_forms() -> None:
    facts = _facts(AstLanguage.TYPESCRIPT, _TYPESCRIPT)

    assert [(item.kind, item.name, item.declaration_kind) for item in facts.symbols] == [
        (SymbolKind.FUNCTION, "handler", "binding"),
        (SymbolKind.CLASS, "Foo", None),
        (SymbolKind.METHOD, "bar", None),
        (SymbolKind.TYPE, "I", "interface"),
        (SymbolKind.TYPE, "U", "type"),
        (SymbolKind.FUNCTION, "lazy", "binding"),
        (SymbolKind.VARIABLE, "cjs", "const"),
        (SymbolKind.FUNCTION, "plain", None),
        (SymbolKind.FUNCTION, "amb", None),
    ]
    assert _lines(_symbol(facts, "handler")) == ((5, 7), (5, 5), [(4, 4)])
    assert _lines(_symbol(facts, "bar")) == ((10, 10), (10, 10), [(9, 9)])
    assert dict(facts.exports) == {
        "handler": 0,
        "default": 1,
        "I": 3,
        "U": 4,
        "renamed": 7,
        "amb": 8,
    }
    assert ("ns", "Type") in _symbol(facts, "bar").member_references
    assert [(item.module, item.form) for item in facts.imports] == [
        ("./mod", ImportForm.STATIC),
        ("../x", ImportForm.STATIC),
        ("./side", ImportForm.STATIC),
        ("./re", ImportForm.REEXPORT),
        ("./lazy", ImportForm.DYNAMIC),
        ("./cjs", ImportForm.COMMONJS),
    ]
    assert [(n.kind, n.name, n.alias) for n in facts.imports[0].names] == [
        (ImportKind.DEFAULT, "default", "def"),
        (ImportKind.NAMED, "a", "b"),
        (ImportKind.NAMED, "c", "c"),
    ]
    assert facts.imports[1].names[0].kind is ImportKind.NAMESPACE
    assert facts.imports[2].names[0].kind is ImportKind.SIDE_EFFECT


def test_javascript_jsx_and_an_anonymous_default_export() -> None:
    source = b"""import util from "./util.js";
export default function () { return util.go(); }
export function Named(props) { return <div/>; }
const helper = function (a) { return a; };
module.exports = { helper };
"""
    facts = _facts(AstLanguage.JAVASCRIPT, source)

    assert [(item.kind, item.name) for item in facts.symbols] == [
        (SymbolKind.FUNCTION, None),
        (SymbolKind.FUNCTION, "Named"),
        (SymbolKind.FUNCTION, "helper"),
    ]
    assert dict(facts.exports) == {"default": 0, "Named": 1}
    assert facts.has_errors is False


def test_tsx_is_parsed_with_its_own_grammar() -> None:
    facts = _facts(AstLanguage.TSX, b"export const C = (): JSX.Element => <div/>;\n")

    assert [(item.kind, item.name) for item in facts.symbols] == [(SymbolKind.FUNCTION, "C")]
    assert facts.has_errors is False


def test_javascript_signatures_end_where_the_body_starts() -> None:
    source = b"""// Adds two numbers.
export function add(
  a,
  b
) {
  return a + b;
}

/** A counter. */
export class Counter {
  // Increments by a step.
  increment(
    step
  ) {
    this.value += step;
  }
}
"""
    facts = _facts(AstLanguage.JAVASCRIPT, source)

    assert facts.has_errors is False
    assert _lines(_symbol(facts, "add")) == ((2, 7), (2, 5), [(1, 1)])
    assert _lines(_symbol(facts, "Counter")) == ((10, 17), (10, 10), [(9, 9)])
    assert _lines(_symbol(facts, "increment")) == ((12, 16), (12, 14), [(11, 11)])


def test_tsx_component_signature_keeps_its_typed_props() -> None:
    source = b"""type Props = { label: string };

// Renders a button.
export function Button({
  label,
}: Props): JSX.Element {
  return <button>{label}</button>;
}
"""
    facts = _facts(AstLanguage.TSX, source)

    assert facts.has_errors is False
    assert _lines(_symbol(facts, "Button")) == ((4, 8), (4, 6), [(3, 3)])


def test_go_declarations_package_and_imports() -> None:
    facts = _facts(AstLanguage.GO, _GO)

    assert [
        (item.kind, item.name, item.declaration_kind, item.exported) for item in facts.symbols
    ] == [
        (SymbolKind.METHOD, "Run", "Server", True),
        (SymbolKind.TYPE, "Server", "struct", True),
        (SymbolKind.TYPE, "Doer", "interface", True),
        (SymbolKind.TYPE, "ID", "alias", True),
        (SymbolKind.VARIABLE, "Max", "const", True),
        (SymbolKind.VARIABLE, "min", "const", False),
        (SymbolKind.VARIABLE, "count", "var", False),
    ]
    assert facts.package_name == "srv"
    assert _lines(_symbol(facts, "Run")) == ((14, 17), (14, 14), [(12, 13)])
    assert _lines(_symbol(facts, "Server")) == ((21, 21), (21, 21), [(20, 20)])
    assert ("al", "Do") in _symbol(facts, "Run").member_references
    assert _symbol(facts, "Run").local_bindings == ("ctx", "s", "x")
    assert [(item.module, item.names[0].kind, item.names[0].alias) for item in facts.imports] == [
        ("fmt", ImportKind.MODULE, None),
        ("example.com/m/pkg/util", ImportKind.MODULE, "al"),
        ("embed", ImportKind.SIDE_EFFECT, None),
        ("math", ImportKind.WILDCARD, None),
    ]


def test_go_build_constraints_and_cgo_are_flagged() -> None:
    plain = b"// Package a.\npackage a\n\nfunc F() {}\n"

    assert _facts(AstLanguage.GO, plain).build_constrained is False
    assert _facts(AstLanguage.GO, _GO).build_constrained is True
    assert _facts(AstLanguage.GO, b"// +build linux\n\npackage a\n").build_constrained is True
    assert _facts(AstLanguage.GO, b'package a\n\nimport "C"\n').build_constrained is True


def test_syntax_error_marks_only_the_overlapping_symbol_incomplete() -> None:
    facts = _facts(AstLanguage.PYTHON, b"def ok():\n    return 1\n\ndef broken(:\n    pass\n")

    assert facts.has_errors is True
    assert _symbol(facts, "ok").complete is True
    assert _symbol(facts, "broken").complete is False


@pytest.mark.parametrize(
    ("language", "source", "comments"),
    [
        # A comment marker inside a string is no comment; columns count UTF-8 bytes.
        (AstLanguage.PYTHON, b'a = "#x"  # t\n# \xc3\xa9\n', [(1, 10, 1, 13), (2, 0, 2, 4)]),
        (
            AstLanguage.JAVASCRIPT,
            b'const s = "//x"; // t\n/* a\n b */ f(`//${s}`);\n',
            [(1, 17, 1, 21), (2, 0, 3, 5)],
        ),
        # The HTML-like comments of old scripts: `<!--` anywhere, `-->` at a line start.
        (
            AstLanguage.JAVASCRIPT,
            b"<!-- a\nf(); <!-- b\n--> c\n",
            [(1, 0, 1, 6), (2, 5, 2, 11), (3, 0, 3, 5)],
        ),
        (AstLanguage.TYPESCRIPT, b"let n: number = 1; // t\n", [(1, 19, 1, 23)]),
        (AstLanguage.TYPESCRIPT, b"<!-- a\nlet n = 1;\n", [(1, 0, 1, 6)]),
        (AstLanguage.TSX, b"const e = <div>{/* c */}</div>;\n", [(1, 16, 1, 23)]),
        (
            AstLanguage.GO,
            b'package p\n\n// doc\nvar s = "//x" // t\n',
            [(3, 0, 3, 6), (4, 14, 4, 18)],
        ),
    ],
)
def test_comments_are_located_by_line_and_byte_column(
    language: AstLanguage, source: bytes, comments: list[tuple[int, int, int, int]]
) -> None:
    spans = _facts(language, source).comments

    assert [(c.start_line, c.start_column, c.end_line, c.end_column) for c in spans] == comments


_PY_DOCSTRINGS = (
    b'"""Module."""\n'
    b"class A:\n"
    b"    'Class.'\n"
    b"    def f(self):\n"
    b'        r"""Function."""\n'
    b'        "second"\n'
    b"        def inner():\n"
    b"            '''Nested.'''\n"
)


@pytest.mark.parametrize(
    ("language", "source", "strings"),
    [
        # Every bare string of the tree: module, class, function, a second one, a nested function.
        (
            AstLanguage.PYTHON,
            _PY_DOCSTRINGS,
            [(1, 0, 1, 13), (3, 4, 3, 12), (5, 8, 5, 24), (6, 8, 6, 16), (8, 12, 8, 25)],
        ),
        # Prefixes are part of the span; an f-string statement is a bare string too.
        (
            AstLanguage.PYTHON,
            b'r"a"\nb"b"\nf"{x}"\nrb"c"\nu"d"\n',
            [(1, 0, 1, 4), (2, 0, 2, 4), (3, 0, 3, 6), (4, 0, 4, 5), (5, 0, 5, 4)],
        ),
        # Each part of a bare concatenation, also one in parentheses, is a span.
        (
            AstLanguage.PYTHON,
            b'"a" "b"\n("c"\n "d")\n("e")\n',
            [(1, 0, 1, 3), (1, 4, 1, 7), (2, 1, 2, 4), (3, 1, 3, 4), (4, 1, 4, 4)],
        ),
        # Under any depth of parentheses, concatenated parts too.
        (
            AstLanguage.PYTHON,
            b'(("a"))\n((("b" "c")))\n( ("d")  # t\n)\n',
            [(1, 2, 1, 5), (2, 3, 2, 6), (2, 7, 2, 10), (3, 3, 3, 6)],
        ),
        (
            AstLanguage.TYPESCRIPT,
            b'(("a"));\n(((`b`)));\n',
            [(1, 2, 1, 5), (2, 3, 2, 6)],
        ),
        (
            AstLanguage.JAVASCRIPT,
            b'((("use strict")));\n',
            [(1, 3, 1, 15)],
        ),
        # A bare string holds bare strings: a directive in a function in a template substitution.
        (
            AstLanguage.JAVASCRIPT,
            b'`a ${ (() => { "use strict"; return 1; })() } b`;\n',
            [(1, 0, 1, 48), (1, 15, 1, 27)],
        ),
        # A multi-line string ends on its last line; columns count UTF-8 bytes.
        (AstLanguage.PYTHON, b'x = 1; """\xc3\xa9\n  doc"""  # t\n', [(1, 7, 2, 8)]),
        # Not bare: an import, an assignment, a dict key and value, an argument, an f-string in
        # code, a decorator argument, a default value, a return value, an annotated value.
        (
            AstLanguage.PYTHON,
            b"import os\n"
            b"from m import n\n"
            b'x = "a"\n'
            b'y = {"k": "v"}\n'
            b'print("arg", f"{x}")\n'
            b'@d("deco")\n'
            b'def f(a="default"):\n'
            b'    return "r"\n'
            b'z: str = "t"\n'
            b'w = ("p" "q")\n',
            [],
        ),
        (AstLanguage.TYPESCRIPT, b'"use strict";\n', [(1, 0, 1, 12)]),
        (
            AstLanguage.TYPESCRIPT,
            b"'a';\nfunction f() {\n  `tpl ${x}`;\n  (\"p\");\n}\n",
            [(1, 0, 1, 3), (3, 2, 3, 12), (4, 3, 4, 6)],
        ),
        (AstLanguage.TSX, b"'use strict';\nconst e = <div>{'x'}</div>;\n", [(1, 0, 1, 12)]),
        (
            AstLanguage.JAVASCRIPT,
            b"'use strict';\nclass A {\n  m() {\n    `multi\nline`;\n  }\n}\n",
            [(1, 0, 1, 12), (4, 4, 5, 5)],
        ),
        (
            AstLanguage.JAVASCRIPT,
            b'import a, {"b" as c} from "m";\nconst o = {"k": "v"};\nf("x", `y`);\n'
            b'const s = `t`;\nexport {c as "d"};\n',
            [],
        ),
        (
            AstLanguage.TYPESCRIPT,
            b'import {"b" as c} from "m";\nconst o = {"k": "v"};\nf("x", `y`);\nlet s = `t`;\n',
            [],
        ),
        # Go has no bare string expression.
        (AstLanguage.GO, b'package p\n\n// doc\nvar s = "x"\n', []),
    ],
)
def test_bare_string_statements_are_located_by_line_and_byte_column(
    language: AstLanguage, source: bytes, strings: list[tuple[int, int, int, int]]
) -> None:
    spans = _facts(language, source).strings

    assert [(s.start_line, s.start_column, s.end_line, s.end_column) for s in spans] == strings


@pytest.mark.parametrize(
    ("language", "source"),
    [
        # Expression statements that are not bare strings stay as they are, by design: the
        # statement does something with the string, and the string is code.
        (AstLanguage.PYTHON, b'"""bait""".strip()\n'),
        (AstLanguage.PYTHON, b'"""bait""" % ()\n'),
        (AstLanguage.PYTHON, b'"a" + "b"\n'),
        (AstLanguage.PYTHON, b'"a", "b"\n'),
        (AstLanguage.PYTHON, b'("a", "b")\n'),
        (AstLanguage.PYTHON, b'"""bait""" if x else ""\n'),
        (AstLanguage.TYPESCRIPT, b'"bait".trim();\n'),
        (AstLanguage.TYPESCRIPT, b'"a" + "b";\n'),
        (AstLanguage.TYPESCRIPT, b'"a", "b";\n'),
        (AstLanguage.TYPESCRIPT, b'("a", "b");\n'),
        (AstLanguage.JAVASCRIPT, b'x ? "bait" : "";\n'),
        (AstLanguage.JAVASCRIPT, b"`bait ${x}`.length;\n"),
    ],
)
def test_expression_statements_that_are_not_bare_strings_collect_none(
    language: AstLanguage, source: bytes
) -> None:
    assert _facts(language, source).strings == ()


def test_facts_survive_the_json_round_trip_with_their_strings() -> None:
    facts = _facts(AstLanguage.PYTHON, _PY_DOCSTRINGS)

    assert len(facts.strings) == 5
    assert facts_from_json(facts_to_json(facts)) == facts


def test_facts_survive_the_json_round_trip() -> None:
    for language, source in (
        (AstLanguage.PYTHON, _PYTHON),
        (AstLanguage.TYPESCRIPT, _TYPESCRIPT),
        (AstLanguage.GO, _GO),
    ):
        facts = _facts(language, source)
        assert facts_from_json(facts_to_json(facts)) == facts
        assert facts.profile_version.startswith("tree-sitter=")


def test_spent_budget_stops_the_walk() -> None:
    with pytest.raises(ParseTimeout):
        extract_facts(AstLanguage.PYTHON, b"def f(): pass\n" * 2000, cpu_seconds=0.0)
