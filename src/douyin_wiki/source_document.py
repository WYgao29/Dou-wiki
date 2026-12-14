"""Merge generated source notes without normalizing the reader's Markdown."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from typing import Any

import yaml

_START = "<!-- douyin-wiki:generated:start "
_END = "<!-- douyin-wiki:generated:end -->"
_REGION = re.compile(
    rf"^{_START}([0-9a-f]{{64}}) -->\r?\n(.*?)^{_END}(?:\r?\n|\Z)", re.M | re.S
)
_HEADER = re.compile(r"\A---(\r?\n)(.*?)^---\r?\n", re.M | re.S)


def _digest(body: str) -> str:
    return hashlib.sha256(body.replace("\r\n", "\n").encode()).hexdigest()


def _split(text: str) -> tuple[str, str, str]:
    match = _HEADER.match(text)
    if not match:
        raise ValueError("无法识别资料页属性")
    return match[1], match[2], text[match.end():]


def _region(body: str) -> re.Match | None:
    if _START not in body and _END not in body:
        return None
    match = _REGION.search(body)
    if not match or body.count(_START) != 1 or body.count(_END) != 1:
        raise ValueError("自动生成区的边界不完整")
    if _digest(match[2]) != match[1]:
        raise ValueError("自动生成区内有手写修改")
    return match


def generated_body(body: str) -> str:
    """Only generated headings describe the entry, even when a note precedes them."""
    match = _REGION.search(body)
    return match[2] if match else body


def visible_body(body: str) -> str:
    return _REGION.sub(r"\2", body, count=1)


def _field(key: str, value: Any, newline: str) -> str:
    return yaml.safe_dump(
        {key: value}, allow_unicode=True, sort_keys=False, default_flow_style=False
    ).replace("\n", newline)


def update_properties(
    text: str, fields: dict[str, Any], *, video_id: str | None = None,
) -> str:
    """Change only the requested top-level YAML fields. Keep other bytes and comments."""
    newline, header, body = _split(text)
    original = yaml.safe_load(header)
    root = yaml.compose(header, Loader=yaml.SafeLoader)
    if not isinstance(original, dict) or not isinstance(root, yaml.MappingNode):
        raise ValueError("资料页属性格式不正确")
    if video_id is not None and str(original.get("video_id")) != video_id:
        raise ValueError("原文件不属于这条作品")
    edits = []
    seen = set()
    for key, node in root.value:
        name = key.value
        if not isinstance(name, str) or name in seen:
            raise ValueError("资料页属性名重复或无法识别")
        seen.add(name)
        if name not in fields or original[name] == fields[name]:
            continue
        start, end = key.start_mark.index, node.end_mark.index
        replacement = _field(name, fields[name], newline)
        old = _field(name, original[name], newline)
        simple_list = (
            isinstance(node, yaml.SequenceNode)
            and node.end_mark.column == 0
            and "#" not in header[start:end]
        )
        if header.startswith(old, start):
            end = start + len(old)
        elif (
            name == "tags" and isinstance(node, yaml.SequenceNode) and node.flow_style
            and node.start_mark.line == node.end_mark.line
            and node.start_mark.index > key.end_mark.index
            and header[node.start_mark.index] == "["
        ):
            # Tag management writes a JSON array, sometimes below the key.
            # Replace just the array, retaining indentation and inline comments.
            start = node.start_mark.index
            replacement = json.dumps(fields[name], ensure_ascii=False)
        elif isinstance(node, yaml.ScalarNode) and node.start_mark.line == node.end_mark.line:
            # A scalar may have an inline comment. Leave the comment in place.
            start = node.start_mark.index
            replacement = replacement.partition(":")[2].rstrip("\r\n")
            if start > key.end_mark.index + 1:
                replacement = replacement.lstrip(" ")
        elif not simple_list:
            raise ValueError(f"无法无损更新属性 {name}")
        edits.append((start, end, replacement))
    for start, end, replacement in reversed(edits):
        header = header[:start] + replacement + header[end:]
    header += "".join(_field(k, v, newline) for k, v in fields.items() if k not in seen)
    if yaml.safe_load(header) != {**original, **fields}:
        raise ValueError("更新会改变其他资料页属性")
    return f"---{newline}{header}---{newline}{body}"


def _legacy_body(body: str, previous: str, replacement: str, *, custom: bool) -> str:
    for old in (previous, previous.replace("\n", "\r\n")):
        if old and body.count(old) == 1:
            prefix, _, suffix = body.partition(old)
            if not prefix or prefix.endswith("\n"):
                return prefix + replacement + suffix
    if custom:
        # An imported note with no ownership metadata is all user text. On the
        # first content change give the new analysis its own region above it.
        if previous == generated_body(replacement):
            return body
        return "\n" + replacement + "\n## 原有正文\n\n" + body
    raise ValueError("旧资料页正文与上次生成的内容不一致")


def merge_source(
    current: str | None, rendered: str, previous: Callable[[], str],
) -> str:
    _, header, body = _split(rendered)
    content = body.removeprefix("\n")
    generated = f"{_START}{_digest(content)} -->\n{content}{_END}\n"
    if not current:
        return f"---\n{header}---\n\n{generated}"
    newline, old_header, old_body = _split(current)
    existing = yaml.safe_load(old_header)
    fields = yaml.safe_load(header)
    if not isinstance(existing, dict) or str(existing.get("video_id")) != fields["video_id"]:
        raise ValueError("原文件不属于这条作品")
    saved = fields["inspirations"]
    prior = existing.get("inspirations") or []
    if not isinstance(prior, list):
        raise ValueError("无法识别资料页灵感列表")
    for index, item in enumerate(prior):
        if (
            index >= len(saved) or not isinstance(item, dict)
            or any(saved[index].get(k) != v for k, v in item.items())
        ):
            raise ValueError("资料页属性中有未同步的灵感")
    region = _region(old_body)
    if region:
        merged = old_body[:region.start()] + generated + old_body[region.end():]
    else:
        _, _, expected = _split(previous())
        custom = "machine_data_path" not in existing and "analysis_version" not in existing
        merged = _legacy_body(
            old_body, expected.removeprefix("\n"), generated, custom=custom,
        )
        if custom and _START not in merged:
            # Do not claim ownership of an older hand-authored page on its next save.
            fields.pop("machine_data_path")
            fields.pop("analysis_version")
    return update_properties(f"---{newline}{old_header}---{newline}{merged}", fields)


def transfer_annotations(target: str, base: str, edited: str) -> str | None:
    """Move only unambiguous outside edits between the two sides of a journal."""
    if edited.startswith(base):
        return target + edited[len(base):]
    try:
        _, _, base_body = _split(base)
        _, _, edited_body = _split(edited)
        _, _, target_body = _split(target)
        before, after, dest = _region(base_body), _region(edited_body), _region(target_body)
    except ValueError:
        return None
    if not before or not after or not dest or before[0] != after[0]:
        return None
    if base.removesuffix(base_body) != edited.removesuffix(edited_body):
        return None
    return (
        target.removesuffix(target_body) + edited_body[:after.start()]
        + dest[0] + edited_body[after.end():]
    )
