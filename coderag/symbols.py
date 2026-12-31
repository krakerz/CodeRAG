"""Definition scanning over a tree-sitter tree: symbols, and the items the chunker splits on.

Method symbols carry the bare method name (no `Class.` prefix): FTS and code_def match on the
name, and the enclosing class is a separate symbol on the same chunk or an adjacent one.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from tree_sitter import Node, Tree

from coderag.langs import BODY_TYPES, METHOD_PARENTS, LangSpec, detect_language, spec_for
from coderag.store import SymbolIn

_IDENT_TYPES = frozenset(
    {
        "identifier",
        "type_identifier",
        "simple_identifier",
        "field_identifier",
        "property_identifier",
        "constant",
        "word",
        "name",
        "namespace_identifier",
    }
)
_FUNCTION_VALUES = frozenset(
    {"arrow_function", "function_expression", "function", "generator_function"}
)
_DECLARATOR_IDS = frozenset(
    {"identifier", "field_identifier", "type_identifier", "destructor_name", "operator_name"}
)
_LEXICAL = frozenset({"lexical_declaration", "variable_declaration"})
# Node types whose symbols don't span the whole item (one per spec/declarator).
_Name = tuple[str, str, "Node | None"]


@dataclass(slots=True)
class Item:
    node: Node  # the definition itself (inside any wrapper)
    kind: str  # chunk kind when chunkable, else the symbol kind
    chunkable: bool
    start_line: int
    end_line: int
    chunk_start: int  # start_line moved up over the doc comments / attributes above it
    names: list[_Name] = field(default_factory=list)


def line_span(node: Node) -> tuple[int, int]:
    """1-based inclusive lines; a node ending at column 0 doesn't include that line."""
    start = node.start_point.row + 1
    end = node.end_point.row + (1 if node.end_point.column > 0 else 0)
    return start, max(end, start)


def _text(node: Node | None) -> str:
    return node.text.decode(errors="replace") if node is not None and node.text else ""


def body_of(node: Node) -> Node | None:
    body = node.child_by_field_name("body") or node.child_by_field_name("initializer")
    if body is not None:
        return body
    return next((c for c in node.children if c.type in BODY_TYPES), None)


def _unwrap(spec: LangSpec, node: Node) -> Node | None:
    for fld in ("declaration", "definition"):
        inner = node.child_by_field_name(fld)
        if inner is not None:
            return inner
    known = spec.defs.keys() | spec.leaves.keys() | spec.wrappers
    return next((c for c in node.named_children if c.type in known), None)


def _declarator_name(node: Node | None) -> str:
    for _ in range(24):
        if node is None:
            return ""
        if node.type in _DECLARATOR_IDS:
            return _text(node)
        if node.type == "qualified_identifier":
            node = node.child_by_field_name("name")
            continue
        inner = node.child_by_field_name("declarator")
        if inner is None:
            return ""
        node = inner
    return ""


def _first_ident(node: Node) -> str:
    inner = node.child_by_field_name("name")
    if inner is not None:
        return _text(inner)
    return next((_text(c) for c in node.children if c.type in _IDENT_TYPES), "")


def _rust_impl_type(node: Node) -> str:
    ty = node.child_by_field_name("type")
    while ty is not None and ty.type in ("generic_type", "scoped_type_identifier"):
        ty = ty.child_by_field_name("type") or ty.child_by_field_name("name")
    return _text(ty)


def _go_specs(node: Node) -> list[Node]:
    out: list[Node] = []
    for child in node.named_children:
        if child.type.endswith("_spec_list"):
            out.extend(child.named_children)
        elif child.type.endswith("_spec") or child.type == "type_alias":
            out.append(child)
    return out


def _go_type_kind(spec_node: Node) -> str:
    ty = spec_node.child_by_field_name("type")
    return {"struct_type": "struct", "interface_type": "interface"}.get(
        ty.type if ty else "", "type"
    )


def _names(node: Node, kind: str, in_container: bool) -> list[_Name]:
    t = node.type
    if t in ("type_declaration", "const_declaration", "var_declaration"):
        out: list[_Name] = []
        for sp in _go_specs(node):
            sk = _go_type_kind(sp) if t == "type_declaration" else kind
            out += [(_text(n), sk, sp) for n in sp.children_by_field_name("name")]
        return out
    if t in _LEXICAL:
        sk = "const" if node.children and node.children[0].type == "const" else "variable"
        out = []
        for decl in node.named_children:
            name = decl.child_by_field_name("name")
            if decl.type != "variable_declarator" or name is None or name.type != "identifier":
                continue
            value = decl.child_by_field_name("value")
            is_fn = value is not None and value.type in _FUNCTION_VALUES
            out.append((_text(name), "function" if is_fn else sk, decl))
        return out
    if t in ("expression_statement", "assignment"):  # Python module constant: NAME = ...
        assign = node if t == "assignment" else (node.children[0] if node.children else None)
        left = (
            assign.child_by_field_name("left") if assign and assign.type == "assignment" else None
        )
        if left is not None and left.type == "identifier" and _text(left).isupper():
            return [(_text(left), "const", None)]
        return []
    if t == "impl_item":
        name = _rust_impl_type(node)
        return [(name, "impl", None)] if name else []
    if t in ("function_definition", "type_definition") and node.child_by_field_name("declarator"):
        name = _declarator_name(node.child_by_field_name("declarator"))
        return [(name, kind, None)] if name else []
    if t == "function_declaration" and node.child_by_field_name("name") is not None:
        name_node = node.child_by_field_name("name")
        if name_node.type == "dot_index_expression":  # Lua: M.run
            name_node = name_node.child_by_field_name("field")
        elif name_node.type == "method_index_expression":  # Lua: M:run
            name_node = name_node.child_by_field_name("method")
            kind = "method"
        name = _text(name_node)
        return [(name, kind, None)] if name else []
    if t == "method_signature":  # Dart: the real signature is a child
        sig = next((c for c in node.children if "signature" in c.type), None)
        name = _first_ident(sig) if sig is not None else ""
        return [(name, kind, None)] if name else []
    if t == "static_final_declaration_list":
        return [
            (_text(d.children[0]), "const", d)
            for d in node.named_children
            if d.type == "static_final_declaration" and d.children
        ]
    if t == "property_declaration" and node.child_by_field_name("name") is None:  # Kotlin
        var = next((c for c in node.children if c.type == "variable_declaration"), None)
        name = _first_ident(var) if var is not None else ""
        if not name:
            return []
        if in_container:
            return [(name, "property", None)]
        const = any(c.type == "modifiers" and "const" in _text(c) for c in node.children)
        return [(name, "const" if const else "variable", None)]
    if t == "ui_binding":  # QML: only `id: foo` is a symbol
        if _text(node.child_by_field_name("name")) != "id":
            return []
        return [(_text(node.child_by_field_name("value")).strip(), "id", None)]
    if t == "ui_object_definition":
        name = _text(node.child_by_field_name("type_name"))
        return [(name, "component", None)] if name else []
    name = _first_ident(node)
    return [(name, kind, None)] if name else []


def _refine_kind(node: Node, kind: str) -> str:
    if node.type == "class_declaration":  # Kotlin interface / enum class
        if any(c.type == "interface" for c in node.children):
            return "interface"
        if any(c.type == "modifiers" and "enum" in _text(c) for c in node.children):
            return "enum"
    if node.type == "type_declaration":  # Go: chunk kind by the first spec
        specs = _go_specs(node)
        kind = _go_type_kind(specs[0]) if specs else "struct"
        return kind if kind != "type" else "module"
    return kind


def classify(spec: LangSpec, node: Node, parent_kind: str | None) -> Item | None:
    inner = node
    while inner.type in spec.wrappers:
        found = _unwrap(spec, inner)
        if found is None:
            return None
        inner = found
    t = inner.type
    in_container = parent_kind in METHOD_PARENTS
    start, end = line_span(node)
    if t in spec.defs:
        if t in spec.needs_body and body_of(inner) is None:
            return None
        kind = _refine_kind(inner, spec.defs[t])
        if kind == "function" and in_container:
            kind = "method"
        return Item(inner, kind, True, start, end, start, _names(inner, kind, in_container))
    if t in spec.leaves:
        names = _names(inner, spec.leaves[t], in_container)
        if not names:
            return None
        # `const f = () => {...}`: a function in all but syntax, worth its own chunk
        if t in _LEXICAL and any(k == "function" for _, k, _ in names):
            return Item(inner, "function", True, start, end, start, names)
        return Item(inner, spec.leaves[t], False, start, end, start, names)
    return None


def _is_lead(spec: LangSpec, node: Node) -> bool:
    return "comment" in node.type or node.type in spec.lead


def scan(spec: LangSpec, nodes: Sequence[Node], parent_kind: str | None) -> list[Item]:
    items: list[Item] = []
    lead: list[Node] = []
    seq: list[Node] = []
    for node in nodes:
        seq.extend(node.named_children if node.type in spec.flatten else [node])
    i = 0
    while i < len(seq):
        node = seq[i]
        i += 1
        item = classify(spec, node, parent_kind)
        if item is None:
            if _is_lead(spec, node):
                lead.append(node)
            else:
                lead.clear()
            continue
        follow = spec.extend.get(item.node.type)
        if follow and i < len(seq) and seq[i].type == follow:
            item.end_line = max(item.end_line, line_span(seq[i])[1])
            i += 1
        start = item.start_line
        for c in reversed(lead):
            c_start, c_end = line_span(c)
            if c_end < start - 1:
                break
            start = min(start, c_start)
        lead.clear()
        item.chunk_start = start
        items.append(item)
    return items


def members(spec: LangSpec, item: Item) -> list[Item]:
    """Definitions inside a container's body (empty for functions and body-less nodes)."""
    if not item.chunkable or item.kind in ("function", "method"):
        return []
    body = body_of(item.node)
    return scan(spec, body.named_children, item.kind) if body is not None else []


def _walk(spec: LangSpec, items: list[Item], out: list[SymbolIn]) -> None:
    for item in items:
        for name, kind, node in item.names:
            start, end = line_span(node) if node is not None else (item.start_line, item.end_line)
            out.append(SymbolIn(name, kind, start, end))
        _walk(spec, members(spec, item), out)


def extract_symbols(path: str, tree: Tree, lang: str | None = None) -> list[SymbolIn]:
    spec = spec_for(lang or detect_language(path))
    if spec is None:
        return []
    out: list[SymbolIn] = []
    _walk(spec, scan(spec, tree.root_node.named_children, None), out)
    return out
