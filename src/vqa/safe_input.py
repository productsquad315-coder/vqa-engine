"""Bounded, strict loading of JSON/YAML files the tool did not write.

Every input boundary (OpenAPI specs, qa.yaml, resources.yaml, cases, data,
commitments) goes through :func:`load_document`, which either returns plain
Python data or raises :class:`SafeInputError` with ONE sentence naming the
problem and, where it helps, the line. It never returns half-read data and
never recurses without bound.

Rules, all documented here because they change how a file is read:

* Size: a file larger than ``Limits.max_bytes`` is refused before it is read.
* Encoding: UTF-8 (with or without BOM), UTF-16 and UTF-32 with a BOM (what
  Windows PowerShell ``>`` writes) are accepted; anything else is refused with
  the offending byte offset instead of being guessed.
* Depth: containers nested deeper than ``Limits.max_depth`` are refused. This
  is checked on the text first because libyaml itself overflows the C stack on
  a few thousand levels.
* Aliases: YAML anchors/aliases are expanded logically before the document is
  accepted; a document whose expansion exceeds ``Limits.max_nodes`` (the
  "billion laughs" shape) is refused, as is an alias that refers to its own
  ancestor.
* Duplicate keys in one mapping are refused instead of silently keeping the
  last one.
* Scalars follow the YAML 1.2 core schema, which is what OpenAPI requires:
  only ``true``/``false`` are booleans (``yes``, ``no``, ``on``, ``off``, ``y``,
  ``n`` are text), numbers are decimal / ``0o`` / ``0x`` only (no sexagesimal
  ``12:30``, no octal ``017``), and dates are text.  With
  ``reject_leading_zero_numbers`` an unquoted ``007`` / ``01234`` is refused
  because both readings (the integer 7, or text) silently lose information.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import yaml
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

try:  # libyaml: ~10x faster on multi-megabyte specs
    from yaml.cyaml import CParser as _Parser
except ImportError:  # pragma: no cover - pure-python fallback
    _Parser = None


class SafeInputError(ValueError):
    """The file is unusable; the message is one clear sentence."""


@dataclass(frozen=True)
class Limits:
    max_bytes: int
    max_depth: int
    max_nodes: int


# Real specs reach tens of MB (Stripe ~7 MB, cloud providers more). 64 MiB and
# two million expanded nodes leave generous headroom while keeping a hostile
# file to seconds, not minutes.
SPEC_LIMITS = Limits(max_bytes=64 * 1024 * 1024, max_depth=100, max_nodes=2_000_000)
# Hand-written config. 50,000-line case files are ~2 MB.
CONFIG_LIMITS = Limits(max_bytes=16 * 1024 * 1024, max_depth=60, max_nodes=1_000_000)

_INT_TAG = "tag:yaml.org,2002:int"
_MERGE_TAG = "tag:yaml.org,2002:merge"


def _build_loader() -> type:
    from yaml.constructor import SafeConstructor
    from yaml.resolver import Resolver

    base = (_Parser, SafeConstructor, Resolver) if _Parser else (yaml.reader.Reader, yaml.scanner.Scanner, yaml.parser.Parser, yaml.composer.Composer, SafeConstructor, Resolver)

    class Yaml12Loader(*base):  # type: ignore[misc]
        yaml_implicit_resolvers: dict = {}

        def __init__(self, stream: str) -> None:
            if _Parser:
                _Parser.__init__(self, stream)
            else:  # pragma: no cover
                yaml.reader.Reader.__init__(self, stream)
                yaml.scanner.Scanner.__init__(self)
                yaml.parser.Parser.__init__(self)
                yaml.composer.Composer.__init__(self)
            SafeConstructor.__init__(self)
            Resolver.__init__(self)

    add = Yaml12Loader.add_implicit_resolver
    add("tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF"))
    add("tag:yaml.org,2002:int", re.compile(r"^(?:[-+]?[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+)$"), list("-+0123456789"))
    add(
        "tag:yaml.org,2002:float",
        re.compile(r"^(?:[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$"),
        list("-+0123456789."),
    )
    add("tag:yaml.org,2002:merge", re.compile(r"^(?:<<)$"), ["<"])
    add("tag:yaml.org,2002:null", re.compile(r"^(?:~|null|Null|NULL|)$"), ["~", "n", "N", ""])

    def construct_int(loader: Any, node: ScalarNode) -> int:
        text = loader.construct_scalar(node)
        sign = -1 if text.startswith("-") else 1
        body = text.lstrip("+-")
        if body.startswith("0o"):
            return sign * int(body[2:], 8)
        if body.startswith("0x"):
            return sign * int(body[2:], 16)
        return sign * int(body)

    Yaml12Loader.add_constructor(_INT_TAG, construct_int)
    return Yaml12Loader


_LOADER = _build_loader()
_BRACKET = re.compile(r'"(?:[^"\\]|\\.)*"|[\[\]{}]', re.DOTALL)
_LEADING_ZERO = re.compile(r"^[-+]?0[0-9]+$")


def _decode(raw: bytes, label: str) -> str:
    try:
        if raw.startswith(b"\xef\xbb\xbf"):
            return raw.decode("utf-8-sig")
        if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
            return raw.decode("utf-32")
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            return raw.decode("utf-16")
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SafeInputError(
            f"{label} is not valid UTF-8 text ({exc.reason} at byte {exc.start}); re-save the file as UTF-8"
        ) from exc


def read_text(path: Path, limits: Limits, label: Optional[str] = None) -> str:
    label = label or str(path)
    try:
        if path.is_dir():
            raise SafeInputError(f"{label} is a folder, not a file")
        size = path.stat().st_size
        if size > limits.max_bytes:
            raise SafeInputError(
                f"{label} is {size / 1048576:.1f} MiB, over the {limits.max_bytes // 1048576} MiB limit; split it or remove generated content"
            )
        raw = path.read_bytes()
    except OSError as exc:
        raise SafeInputError(f"{label} could not be read: {exc.strerror or exc}") from exc
    if len(raw) > limits.max_bytes:  # grew between stat and read
        raise SafeInputError(f"{label} is over the {limits.max_bytes // 1048576} MiB limit")
    return _decode(raw, label)


def _precheck_text(text: str, limits: Limits, label: str) -> None:
    head = text.lstrip()[:1]
    if head in ("{", "["):
        depth = peak = 0
        for match in _BRACKET.finditer(text):
            token = match.group()
            if token == "[" or token == "{":
                depth += 1
                if depth > peak:
                    peak = depth
                    if peak > limits.max_depth:
                        raise SafeInputError(f"{label} is nested more than {limits.max_depth} levels deep; flatten it or use $ref")
            elif token in ("]", "}"):
                depth -= 1
    elif re.search(r"^ {%d,}\S" % (8 * limits.max_depth + 1), text, re.MULTILINE):
        raise SafeInputError(f"{label} is indented more than {8 * limits.max_depth} columns, so it nests too deeply")


def _line(node: Any) -> str:
    mark = getattr(node, "start_mark", None)
    return f"line {mark.line + 1}" if mark is not None else "an unknown line"


def _inspect(root: Any, limits: Limits, label: str, reject_leading_zero_numbers: bool) -> None:
    """Iterative walk of the composed node graph (aliases are shared nodes):
    depth, logical expanded size, alias cycles, duplicate keys."""
    size: dict[int, int] = {}
    open_: set[int] = set()
    stack: list[list[Any]] = []

    def enter(node: Any) -> int:
        """Size of a finished node, or 0 after pushing it as a new frame."""
        if isinstance(node, ScalarNode):
            if reject_leading_zero_numbers and node.tag == _INT_TAG and not node.style and _LEADING_ZERO.match(node.value):
                raise SafeInputError(
                    f"{label}, {_line(node)}: unquoted {node.value} has leading zeros; "
                    f"write '{node.value}' in quotes if it is text, or {node.value.lstrip('+-0') or '0'} if it is a number"
                )
            return 1
        key = id(node)
        if key in size:
            return size[key]
        if key in open_:
            raise SafeInputError(f"{label}, {_line(node)}: a YAML alias refers to its own parent (circular structure)")
        if len(stack) >= limits.max_depth:
            raise SafeInputError(f"{label}, {_line(node)}: nested more than {limits.max_depth} levels deep; flatten it or use $ref")
        if isinstance(node, MappingNode):
            seen: dict[str, int] = {}
            children = []
            for k, v in node.value:
                if isinstance(k, ScalarNode) and k.tag != _MERGE_TAG:
                    if k.value in seen:
                        raise SafeInputError(
                            f"{label}, {_line(k)}: duplicate key {k.value!r} (first defined on line {seen[k.value]}); "
                            "keep one definition, a later one would silently replace the earlier"
                        )
                    seen[k.value] = k.start_mark.line + 1
                children.append(k)
                children.append(v)
        elif isinstance(node, SequenceNode):
            children = list(node.value)
        else:  # pragma: no cover - unknown node kind
            return 1
        open_.add(key)
        stack.append([node, children, 0, 1])
        return 0

    first = enter(root)
    if first:
        return
    while stack:
        frame = stack[-1]
        node, children, index, total = frame
        if index < len(children):
            frame[2] = index + 1
            child = children[index]
            got = enter(child)
            if got:
                frame[3] = total + got
                if frame[3] > limits.max_nodes:
                    raise SafeInputError(
                        f"{label} expands to more than {limits.max_nodes:,} values once YAML aliases are applied; "
                        "remove the repeated anchors/aliases"
                    )
        else:
            stack.pop()
            open_.discard(id(node))
            size[id(node)] = total
            if stack:
                parent = stack[-1]
                parent[3] += total
                if parent[3] > limits.max_nodes:
                    raise SafeInputError(
                        f"{label} expands to more than {limits.max_nodes:,} values once YAML aliases are applied; "
                        "remove the repeated anchors/aliases"
                    )


def parse_document(
    text: str,
    label: str,
    limits: Limits = CONFIG_LIMITS,
    *,
    json_normalize: bool = False,
    reject_leading_zero_numbers: bool = False,
) -> Any:
    """Parse JSON/YAML text under the rules in the module docstring.

    ``json_normalize`` round-trips through JSON so mapping keys become strings
    (``200:`` -> ``"200"``), the shape OpenAPI tooling expects."""
    _precheck_text(text, limits, label)
    try:
        loader = _LOADER(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f", line {mark.line + 1} column {mark.column + 1}" if mark is not None else ""
        problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
        raise SafeInputError(f"{label} is not valid YAML{where}: {problem}") from exc
    try:
        node = loader.get_single_node()
        if node is None:
            return None
        _inspect(node, limits, label, reject_leading_zero_numbers)
        data = loader.construct_document(node)
    except SafeInputError:
        raise
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f", line {mark.line + 1} column {mark.column + 1}" if mark is not None else ""
        problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
        raise SafeInputError(f"{label} is not valid YAML{where}: {problem}") from exc
    except RecursionError as exc:
        raise SafeInputError(f"{label} is nested too deeply to read") from exc
    except ValueError as exc:  # e.g. an integer with thousands of digits
        raise SafeInputError(f"{label} contains a value that cannot be read: {str(exc).splitlines()[0][:120]}") from exc
    finally:
        loader.dispose()
    if json_normalize:
        try:
            data = json.loads(json.dumps(data))
        except (TypeError, ValueError, RecursionError) as exc:
            raise SafeInputError(f"{label} has a key or value JSON cannot represent: {str(exc)[:120]}") from exc
    return data


def load_document(
    path: Path,
    limits: Limits = CONFIG_LIMITS,
    *,
    label: Optional[str] = None,
    json_normalize: bool = False,
    reject_leading_zero_numbers: bool = False,
) -> Any:
    label = label or str(path)
    return parse_document(
        read_text(path, limits, label), label, limits,
        json_normalize=json_normalize, reject_leading_zero_numbers=reject_leading_zero_numbers,
    )
