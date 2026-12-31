"""Language detection and the per-language node-type tables for chunking and symbols."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

import tree_sitter_language_pack as tslp

# Pack gaps and wrong guesses (.txt is "vimdoc" in the pack).
_EXT_OVERRIDES = {
    ".txt": "text",
    ".jsonc": "json",
    ".hh": "cpp",
    ".zsh": "bash",
    ".bashrc": "bash",
    ".zshrc": "bash",
    ".profile": "bash",
}
_NAME_OVERRIDES = {
    "CMakeLists.txt": "cmake",
    "PKGBUILD": "bash",
    ".bashrc": "bash",
    ".zshrc": "bash",
    ".profile": "bash",
}
_ALIASES = {"zsh": "bash"}

# Languages handled without tree-sitter (line-based splitting).
TEXT_LANGS = frozenset({"markdown", "toml", "yaml", "json"})


def detect_language(path: str, text: str | None = None) -> str | None:
    """Language name by filename, extension, then the shebang of `text` (extensionless files)."""
    name = os.path.basename(path)
    if name in _NAME_OVERRIDES:
        return _NAME_OVERRIDES[name]
    ext = os.path.splitext(name)[1].lower()
    if ext in _EXT_OVERRIDES:
        return _EXT_OVERRIDES[ext]
    lang = tslp.detect_language(path)
    if lang is None and text and text.startswith("#!"):
        lang = tslp.detect_language_from_content(text)
    return _ALIASES.get(lang, lang) if lang else None


@dataclass(frozen=True, slots=True)
class LangSpec:
    grammar: str
    # node type -> chunk kind; these get their own chunk (or are descended into when oversized)
    defs: dict[str, str]
    # node type -> symbol kind; become symbols but stay inside the surrounding chunk
    leaves: dict[str, str] = field(default_factory=dict)
    # nodes that only wrap a definition (export, decorators, templates)
    wrappers: frozenset[str] = frozenset()
    # containers always descended into, never chunked whole (namespaces)
    transparent: frozenset[str] = frozenset()
    # def types that only count when they have a body (C `struct x;` is not a definition)
    needs_body: frozenset[str] = frozenset()
    # signature node type -> body node type that follows it as a sibling (Dart)
    extend: dict[str, str] = field(default_factory=dict)
    # nodes replaced by their children before scanning (they only group siblings)
    flatten: frozenset[str] = frozenset()
    # extra node types attached to the following definition (comments always are)
    lead: frozenset[str] = frozenset()


# Containers whose function members are methods.
METHOD_PARENTS = frozenset({"class", "struct", "impl", "trait", "interface", "enum", "component"})

# Names for a body node when the grammar has no `body`/`initializer` field.
BODY_TYPES = frozenset({"class_body", "enum_class_body"})

_JS_DEFS = {
    "function_declaration": "function",
    "generator_function_declaration": "function",
    "class_declaration": "class",
    "method_definition": "method",
}
_JS_LEAVES = {"lexical_declaration": "const", "variable_declaration": "variable"}
_TS_DEFS = {
    **_JS_DEFS,
    "abstract_class_declaration": "class",
    "interface_declaration": "interface",
    "enum_declaration": "enum",
}
_TS_LEAVES = {**_JS_LEAVES, "type_alias_declaration": "type"}
_TS_WRAPPERS = frozenset({"export_statement", "ambient_declaration"})

SPECS: dict[str, LangSpec] = {
    "rust": LangSpec(
        "rust",
        defs={
            "function_item": "function",
            "function_signature_item": "function",
            "struct_item": "struct",
            "union_item": "struct",
            "enum_item": "enum",
            "trait_item": "trait",
            "impl_item": "impl",
            "mod_item": "module",
        },
        leaves={
            "const_item": "const",
            "static_item": "const",
            "type_item": "type",
            "macro_definition": "macro",
        },
        lead=frozenset({"attribute_item"}),
    ),
    "python": LangSpec(
        "python",
        defs={"function_definition": "function", "class_definition": "class"},
        leaves={
            "assignment": "const",
            "expression_statement": "const",
            "type_alias_statement": "type",
        },
        wrappers=frozenset({"decorated_definition"}),
    ),
    "typescript": LangSpec("typescript", _TS_DEFS, _TS_LEAVES, _TS_WRAPPERS),
    "tsx": LangSpec("tsx", _TS_DEFS, _TS_LEAVES, _TS_WRAPPERS),
    "javascript": LangSpec("javascript", _JS_DEFS, _JS_LEAVES, frozenset({"export_statement"})),
    "csharp": LangSpec(
        "csharp",
        defs={
            "class_declaration": "class",
            "record_declaration": "class",
            "struct_declaration": "struct",
            "record_struct_declaration": "struct",
            "interface_declaration": "interface",
            "enum_declaration": "enum",
            "namespace_declaration": "module",
            "method_declaration": "method",
            "constructor_declaration": "method",
            "destructor_declaration": "method",
        },
        leaves={"property_declaration": "property", "delegate_declaration": "type"},
        transparent=frozenset({"namespace_declaration"}),
        flatten=frozenset({"file_scoped_namespace_declaration"}),
    ),
    "dart": LangSpec(
        "dart",
        defs={
            "class_definition": "class",
            "enum_declaration": "enum",
            "mixin_declaration": "trait",
            "extension_declaration": "impl",
            "function_signature": "function",
            "method_signature": "function",
        },
        leaves={"static_final_declaration_list": "const"},
        extend={"function_signature": "function_body", "method_signature": "function_body"},
        flatten=frozenset({"function_declaration", "method_declaration"}),
    ),
    "kotlin": LangSpec(
        "kotlin",
        defs={
            "class_declaration": "class",
            "object_declaration": "class",
            "companion_object": "class",
            "function_declaration": "function",
        },
        leaves={"property_declaration": "variable", "type_alias": "type"},
    ),
    "go": LangSpec(
        "go",
        defs={
            "function_declaration": "function",
            "method_declaration": "method",
            "type_declaration": "struct",
        },
        leaves={"const_declaration": "const", "var_declaration": "variable"},
    ),
    "bash": LangSpec(
        "bash",
        defs={"function_definition": "function"},
        leaves={"variable_assignment": "variable"},
    ),
    "lua": LangSpec(
        "lua",
        defs={"function_declaration": "function"},
        wrappers=frozenset({"local_declaration"}),
    ),
    "qmljs": LangSpec(
        "qmljs",
        defs={
            "ui_object_definition": "class",
            "function_declaration": "function",
        },
        leaves={"ui_binding": "id", "ui_property": "property", "ui_signal": "signal"},
    ),
    "c": LangSpec(
        "c",
        defs={
            "function_definition": "function",
            "struct_specifier": "struct",
            "union_specifier": "struct",
            "enum_specifier": "enum",
        },
        leaves={
            "type_definition": "type",
            "preproc_def": "macro",
            "preproc_function_def": "macro",
        },
        needs_body=frozenset({"struct_specifier", "union_specifier", "enum_specifier"}),
    ),
    "cpp": LangSpec(
        "cpp",
        defs={
            "function_definition": "function",
            "struct_specifier": "struct",
            "union_specifier": "struct",
            "enum_specifier": "enum",
            "class_specifier": "class",
            "namespace_definition": "module",
        },
        leaves={
            "type_definition": "type",
            "alias_declaration": "type",
            "preproc_def": "macro",
            "preproc_function_def": "macro",
        },
        wrappers=frozenset({"template_declaration"}),
        transparent=frozenset({"namespace_definition"}),
        needs_body=frozenset(
            {"struct_specifier", "union_specifier", "enum_specifier", "class_specifier"}
        ),
    ),
}


def spec_for(lang: str | None) -> LangSpec | None:
    return SPECS.get(lang) if lang else None
