from __future__ import annotations

from collections import defaultdict
import hashlib
from pathlib import Path
import re
from typing import Any

from ...kicad.kicad_sexpr import NodeRange, replace_nodes, top_level_nodes


SYMBOL_NAME_PATTERN = re.compile(
    r'^(\s*\(symbol\s+)"((?:\\.|[^"])*)"',
    re.MULTILINE,
)
LIB_ID_PATTERN = re.compile(r'(\(lib_id\s+")((?:\\.|[^"])*)"')
INSTANCE_PROPERTY_PATTERN = re.compile(
    r'^\s*\(property "(Value|Footprint)" "((?:\\.|[^"])*)"',
    re.MULTILINE,
)
TOKEN_PATTERN = re.compile(r'"(?:\\.|[^"])*"|[()]|[^\s()]+')
VARIANT_SUFFIX_PATTERN = re.compile(r'(?:__v_[0-9a-f]{12})+$')


def _unescape(value: str) -> str:
    return value.replace(r'\"', '"').replace(r"\\", "\\")


def _escape(value: str) -> str:
    return value.replace("\\", r"\\").replace('"', r'\"')


def _item_name(value: str) -> str:
    return value.split(":", 1)[1] if ":" in value else value


def _logical_name(value: str) -> str:
    return VARIANT_SUFFIX_PATTERN.sub("", _item_name(value))


def _definition_name(text: str) -> str:
    match = SYMBOL_NAME_PATTERN.search(text)
    return _unescape(match.group(2)) if match else ""


def _schematic_files(output_dir: Path) -> list[Path]:
    return sorted(
        path
        for path in output_dir.rglob("*.kicad_sch")
        if "_import_source" not in path.relative_to(output_dir).parts
        and not any(
            part.startswith(".") for part in path.relative_to(output_dir).parts
        )
    )


def _normalized_tokens(text: str) -> list[str]:
    current = _item_name(_definition_name(text))
    logical = _logical_name(current)
    tokens = TOKEN_PATTERN.findall(text)
    for index in range(len(tokens) - 2):
        if tokens[index] != "(" or tokens[index + 1] != "symbol":
            continue
        raw = tokens[index + 2]
        if not raw.startswith('"'):
            continue
        name = _unescape(raw[1:-1])
        item = _item_name(name)
        if index == 0:
            tokens[index + 2] = '"NAME"'
        elif item == current or item.startswith(current + "_"):
            suffix = item[len(current) :]
            tokens[index + 2] = f'"NAME{_escape(suffix)}"'
        elif item == logical or item.startswith(logical + "_"):
            suffix = item[len(logical) :]
            tokens[index + 2] = f'"NAME{_escape(suffix)}"'
    return tokens


def _signature(text: str) -> str:
    payload = "\0".join(_normalized_tokens(text)).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _rewrite_definition(
    text: str,
    variant_name: str,
    *,
    embedded: bool,
) -> str:
    current_full = _definition_name(text)
    current = _item_name(current_full)
    logical = _logical_name(current)
    nickname = current_full.split(":", 1)[0] if ":" in current_full else ""
    first = True

    def replace(match: re.Match[str]) -> str:
        nonlocal first
        raw = _unescape(match.group(2))
        item = _item_name(raw)
        if first:
            first = False
            new = f"{nickname}:{variant_name}" if embedded and nickname else variant_name
            return f'{match.group(1)}"{_escape(new)}"'
        if item == current or item.startswith(current + "_"):
            suffix = item[len(current) :]
        elif item == logical or item.startswith(logical + "_"):
            suffix = item[len(logical) :]
        else:
            return match.group(0)
        return f'{match.group(1)}"{_escape(variant_name + suffix)}"'

    return SYMBOL_NAME_PATTERN.sub(replace, text)


def _reindent(text: str, indent: str) -> str:
    lines = text.splitlines(keepends=True)
    if not lines:
        return text
    match = re.match(r"^[ \t]*", lines[0])
    old_indent = match.group(0) if match else ""
    return "".join(
        indent + line[len(old_indent) :] if line.strip() else line
        for line in lines
    )


def _embedded_definitions(
    path: Path,
) -> tuple[list[str], NodeRange | None, list[NodeRange]]:
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    containers = top_level_nodes(lines, "lib_symbols")
    if not containers:
        return lines, None, []
    container = containers[0]
    definitions = top_level_nodes(
        container.text.splitlines(keepends=True),
        "symbol",
    )
    return lines, container, definitions


def _instance_properties(text: str) -> dict[str, str]:
    return {
        match.group(1): _unescape(match.group(2))
        for match in INSTANCE_PROPERTY_PATTERN.finditer(text)
    }


def _candidate_score(instance: str, definition: str) -> int:
    instance_properties = _instance_properties(instance)
    definition_properties = _instance_properties(definition)
    score = 0
    for name in ("Footprint", "Value"):
        wanted = instance_properties.get(name, "")
        candidate = definition_properties.get(name, "")
        if not wanted:
            continue
        if candidate == wanted:
            score += 3
        elif candidate:
            score -= 3
    return score


def _plan_duplicate_definition_resolution(path: Path) -> dict[str, Any]:
    lines, container, definitions = _embedded_definitions(path)
    if container is None:
        return {"path": path, "updated": None, "actions": [], "errors": []}
    grouped: dict[str, list[NodeRange]] = defaultdict(list)
    for node in definitions:
        name = _item_name(_definition_name(node.text))
        if name:
            grouped[name].append(node)
    instance_nodes = top_level_nodes(lines, "symbol")
    removals: list[tuple[NodeRange, str]] = []
    actions: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for name, nodes in grouped.items():
        if len(nodes) < 2:
            continue
        signatures = [_signature(node.text) for node in nodes]
        matching_instances = []
        for instance in instance_nodes:
            match = LIB_ID_PATTERN.search(instance.text)
            if match and _item_name(_unescape(match.group(2))) == name:
                matching_instances.append(instance.text)

        if len(set(signatures)) == 1:
            keep_signature = signatures[0]
            reason = "identical_definition"
        elif not matching_instances:
            keep_signature = signatures[0]
            reason = "unused_definition_first_imported"
        else:
            chosen: list[str] = []
            for instance in matching_instances:
                scores = [
                    _candidate_score(instance, node.text) for node in nodes
                ]
                best = max(scores)
                best_indexes = [
                    index for index, score in enumerate(scores) if score == best
                ]
                best_signatures = {signatures[index] for index in best_indexes}
                if len(best_signatures) != 1:
                    errors.append(
                        {
                            "file": path.name,
                            "symbol": name,
                            "reason": "ambiguous_duplicate_definition_usage",
                            "candidate_signatures": signatures,
                            "scores": scores,
                        }
                    )
                    break
                chosen.append(next(iter(best_signatures)))
            if errors:
                continue
            if len(set(chosen)) != 1:
                errors.append(
                    {
                        "file": path.name,
                        "symbol": name,
                        "reason": "multiple_duplicate_definitions_are_used",
                        "used_signatures": sorted(set(chosen)),
                    }
                )
                continue
            keep_signature = chosen[0]
            reason = "instance_property_match"

        kept = False
        removed = 0
        for node, signature in zip(nodes, signatures, strict=True):
            if signature == keep_signature and not kept:
                kept = True
                continue
            removals.append((node, ""))
            removed += 1
        actions.append(
            {
                "file": path.name,
                "symbol": name,
                "reason": reason,
                "kept_signature": keep_signature,
                "removed_definitions": removed,
            }
        )

    updated: str | None = None
    if removals and not errors:
        container_lines = container.text.splitlines(keepends=True)
        new_container = "".join(replace_nodes(container_lines, removals))
        updated = "".join(replace_nodes(lines, [(container, new_container)]))
    return {"path": path, "updated": updated, "actions": actions, "errors": errors}


def _rewrite_instance_lib_ids(
    text: str,
    mapping: dict[str, str],
) -> tuple[str, int]:
    changed = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal changed
        full = _unescape(match.group(2))
        if ":" not in full:
            return match.group(0)
        nickname, item = full.split(":", 1)
        new_item = mapping.get(item)
        if not new_item or new_item == item:
            return match.group(0)
        changed += 1
        return f'{match.group(1)}{_escape(nickname + ":" + new_item)}"'

    return LIB_ID_PATTERN.sub(replace, text), changed


def _write_external_library(
    symbol_library: Path,
    definitions: list[str],
) -> None:
    lines = symbol_library.read_text(encoding="utf-8").splitlines(keepends=True)
    nodes = top_level_nodes(lines, "symbol")
    payload = "".join(_reindent(text, "\t") for text in definitions)
    if nodes:
        replacements: list[tuple[NodeRange, str]] = [(nodes[0], payload)]
        replacements.extend((node, "") for node in nodes[1:])
        updated = "".join(replace_nodes(lines, replacements))
    else:
        insert_at = len(lines) - 1
        lines[insert_at:insert_at] = [payload]
        updated = "".join(lines)
    symbol_library.write_text(updated, encoding="utf-8")


def repair_schematic_symbol_coherence(
    output_dir: Path,
    symbol_library: Path,
) -> dict[str, Any]:
    files = _schematic_files(output_dir)
    records: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    duplicate_resolution_actions: list[dict[str, Any]] = []

    resolution_plans = [
        _plan_duplicate_definition_resolution(path) for path in files
    ]
    for plan in resolution_plans:
        errors.extend(plan["errors"])
        duplicate_resolution_actions.extend(plan["actions"])
    if not errors:
        for plan in resolution_plans:
            if plan["updated"] is not None:
                plan["path"].write_text(plan["updated"], encoding="utf-8")

    for path in files:
        _, _, definitions = _embedded_definitions(path)
        seen: set[str] = set()
        for node in definitions:
            current_full = _definition_name(node.text)
            current = _item_name(current_full)
            if not current:
                continue
            if current in seen:
                errors.append(
                    {
                        "file": path.name,
                        "symbol": current,
                        "reason": "duplicate_embedded_definition_name",
                    }
                )
                continue
            seen.add(current)
            records.append(
                {
                    "path": path,
                    "current": current,
                    "logical": _logical_name(current),
                    "signature": _signature(node.text),
                    "text": node.text,
                }
            )

    grouped: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for record in records:
        grouped[record["logical"]][record["signature"]].append(record)

    variants: list[dict[str, Any]] = []
    for logical, signatures in sorted(grouped.items()):
        split = len(signatures) > 1
        for signature, items in sorted(signatures.items()):
            variant = f"{logical}__v_{signature[:12]}" if split else logical
            for item in items:
                item["variant"] = variant
            variants.append(
                {
                    "logical_name": logical,
                    "variant_name": variant,
                    "signature": signature,
                    "source_names": sorted({item["current"] for item in items}),
                    "files": sorted({item["path"].name for item in items}),
                }
            )

    files_modified: list[str] = []
    instance_ids_rewritten = 0
    if not errors:
        by_path: dict[Path, list[dict[str, Any]]] = defaultdict(list)
        for record in records:
            by_path[record["path"]].append(record)

        for path, path_records in by_path.items():
            lines, container, definitions = _embedded_definitions(path)
            if container is None:
                continue
            record_by_current = {item["current"]: item for item in path_records}
            replacements: list[tuple[NodeRange, str]] = []
            mapping: dict[str, str] = {}
            for node in definitions:
                current = _item_name(_definition_name(node.text))
                record = record_by_current.get(current)
                if record is None:
                    continue
                mapping[current] = record["variant"]
                replacements.append(
                    (
                        node,
                        _rewrite_definition(
                            node.text,
                            record["variant"],
                            embedded=True,
                        ),
                    )
                )
            container_lines = container.text.splitlines(keepends=True)
            new_container = "".join(replace_nodes(container_lines, replacements))
            updated = "".join(replace_nodes(lines, [(container, new_container)]))
            updated, changed_ids = _rewrite_instance_lib_ids(updated, mapping)
            instance_ids_rewritten += changed_ids
            original = path.read_text(encoding="utf-8")
            if updated != original:
                path.write_text(updated, encoding="utf-8")
                files_modified.append(path.name)

    external_definitions: dict[str, tuple[str, str]] = {}
    if not errors:
        for path in files:
            _, _, definitions = _embedded_definitions(path)
            for node in definitions:
                full_name = _definition_name(node.text)
                item = _item_name(full_name)
                signature = _signature(node.text)
                external = _rewrite_definition(node.text, item, embedded=False)
                previous = external_definitions.get(item)
                if previous and previous[0] != signature:
                    errors.append(
                        {
                            "symbol": item,
                            "reason": "variant_signature_collision",
                            "signatures": [previous[0], signature],
                        }
                    )
                else:
                    external_definitions[item] = (signature, external)

    if not errors:
        _write_external_library(
            symbol_library,
            [
                external_definitions[name][1]
                for name in sorted(external_definitions, key=str.casefold)
            ],
        )

    verification_errors: list[dict[str, str]] = []
    external_signatures: dict[str, str] = {}
    if not errors:
        library_lines = symbol_library.read_text(encoding="utf-8").splitlines(
            keepends=True
        )
        for node in top_level_nodes(library_lines, "symbol"):
            name = _item_name(_definition_name(node.text))
            external_signatures[name] = _signature(node.text)
        for name, (signature, _) in external_definitions.items():
            actual = external_signatures.get(name, "")
            if actual != signature:
                verification_errors.append(
                    {
                        "symbol": name,
                        "expected": signature,
                        "actual": actual,
                    }
                )
    errors.extend(verification_errors)

    return {
        "schema": "jlc2kicad-schematic-symbol-coherence/v1",
        "status": "error" if errors else "success",
        "counts": {
            "schematic_files": len(files),
            "embedded_definitions": len(records),
            "logical_names": len(grouped),
            "variant_definitions": len(variants),
            "split_logical_names": sum(
                len(signatures) > 1 for signatures in grouped.values()
            ),
            "instance_lib_ids_rewritten": instance_ids_rewritten,
            "files_modified": len(files_modified),
            "external_definitions": len(external_signatures),
            "verification_mismatches": len(verification_errors),
            "duplicate_definition_names_resolved": len(
                duplicate_resolution_actions
            ),
            "duplicate_definitions_removed": sum(
                item["removed_definitions"]
                for item in duplicate_resolution_actions
            ),
        },
        "variants": variants,
        "files_modified": files_modified,
        "duplicate_definition_resolutions": duplicate_resolution_actions,
        "errors": errors,
    }
