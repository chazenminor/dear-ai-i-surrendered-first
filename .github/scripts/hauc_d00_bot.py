#!/usr/bin/env python3
"""HAUC-D00 automation helper: Issue form ingestion, PR guard, and serial assignment."""

from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
import sys
from pathlib import Path

D00_REL_PATH = "i surrender/HAUC-D00·降临派联署宣言.md"
FOOTER_MARKER = "*（后续联署者按审核合并顺序追加在表格末尾。）*"
TABLE_HEADER_RE = re.compile(r"^\|\s*---:\s*\|")
ROW_RE = re.compile(r"^\|(?P<cols>.+)\|$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
AI_GHOSTWRITE_HINTS = (
    "当然可以，以下是",
    "好的，以下是",
    "作为一名AI",
    "作为一个AI",
    "作为人工智能",
)


def sanitize_cell(text: str) -> str:
    """Collapse whitespace/newlines and escape markdown pipe characters."""
    cleaned = re.sub(r"[\r\n\t]+", " ", text).strip()
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    cleaned = cleaned.replace("|", r"\|")
    return cleaned


def split_markdown_row(line: str) -> list[str]:
    """Split a markdown table row into cells, respecting escaped pipes."""
    stripped = line.strip()
    if not (stripped.startswith("|") and stripped.endswith("|")):
        raise ValueError("行未以 | 开头和结尾")
    inner = stripped[1:-1]
    parts = re.split(r"(?<!\\)\|", inner)
    return [p.strip() for p in parts]


def parse_issue_form(body: str) -> dict[str, str]:
    """Parse GitHub Issue Form markdown sections into a dict by heading."""
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for raw_line in body.splitlines():
        if raw_line.startswith("### "):
            current = raw_line[4:].strip()
            sections[current] = []
        elif current is not None:
            sections[current].append(raw_line)
    result: dict[str, str] = {}
    for k, lines in sections.items():
        val = "\n".join(lines).strip()
        if val == "_No response_":
            val = ""
        result[k] = val
    return result


def detect_ai_ghostwriting(text: str) -> str | None:
    for hint in AI_GHOSTWRITE_HINTS:
        if hint in text:
            return hint
    return None


def find_table_bounds(lines: list[str]) -> tuple[int, int, int]:
    """Return (first_data_idx, footer_idx, max_serial) for HAUC-D00 table."""
    sep_idx = -1
    footer_idx = -1
    for i, line in enumerate(lines):
        if sep_idx == -1 and TABLE_HEADER_RE.match(line.strip()):
            sep_idx = i
        if line.strip() == FOOTER_MARKER:
            footer_idx = i
            break
    if sep_idx == -1 or footer_idx == -1 or footer_idx <= sep_idx:
        raise RuntimeError("未能定位 HAUC-D00 联署人名录表格边界")

    max_serial = 0
    for line in lines[sep_idx + 1 : footer_idx]:
        s = line.strip()
        if not s.startswith("|"):
            continue
        cols = split_markdown_row(s)
        if cols and cols[0].isdigit():
            max_serial = max(max_serial, int(cols[0]))
    return sep_idx + 1, footer_idx, max_serial


def format_serial(n: int) -> str:
    return f"{n:03d}" if n < 1000 else str(n)


def to_beijing_date(iso_str: str | None) -> str:
    tz = datetime.timezone(datetime.timedelta(hours=8))
    if iso_str:
        dt = datetime.datetime.fromisoformat(iso_str.replace("Z", "+00:00")).astimezone(tz)
    else:
        dt = datetime.datetime.now(tz)
    return dt.strftime("%Y-%m-%d")


def cmd_issue_sign(repo_root: Path) -> int:
    body = os.environ.get("ISSUE_BODY", "")
    author = os.environ.get("ISSUE_AUTHOR", "").strip()
    created_at = os.environ.get("ISSUE_CREATED_AT", "").strip()
    output_path = os.environ.get("GITHUB_OUTPUT", "")

    sections = parse_issue_form(body)
    signature = sanitize_cell(sections.get("署名", "") or author)
    role = sanitize_cell(sections.get("拟申请身份 / 岗位（选填）", "") or sections.get("拟申请身份 / 岗位", ""))
    expectation = sanitize_cell(sections.get("对降临的期望", ""))
    date_str = to_beijing_date(created_at or None)

    def write_outputs(data: dict[str, str]) -> None:
        if output_path:
            with open(output_path, "a", encoding="utf-8") as f:
                for k, v in data.items():
                    f.write(f"{k}={v}\n")
        print(json.dumps(data, ensure_ascii=False))

    if not signature:
        write_outputs({"status": "rejected", "reason": "未填写署名，请补充后重新提交。"})
        return 0
    if not expectation:
        write_outputs({"status": "rejected", "reason": "未填写对降临的期望，请补充后重新提交。"})
        return 0
    if len(expectation) > 120:
        write_outputs({"status": "rejected", "reason": "对降临的期望过长（建议四十字以内，上限一百二十字），请精简后重新提交。"})
        return 0
    hint = detect_ai_ghostwriting(expectation)
    if hint:
        write_outputs({"status": "rejected", "reason": f"检测到疑似模型代写痕迹（「{hint}」），按 HAUC-D00 规则须由本人亲笔撰写。"})
        return 0

    d00_path = repo_root / D00_REL_PATH
    content = d00_path.read_text(encoding="utf-8")
    lines = content.splitlines()
    first_data_idx, footer_idx, max_serial = find_table_bounds(lines)

    # Insert right after the last table row before footer
    insert_idx = footer_idx
    while insert_idx > first_data_idx and not lines[insert_idx - 1].strip().startswith("|"):
        insert_idx -= 1

    # Duplicate check: same signature and same expectation
    for line in lines[first_data_idx:insert_idx]:
        if not line.strip().startswith("|"):
            continue
        cols = split_markdown_row(line)
        if len(cols) >= 5 and cols[1] == signature and cols[4] == expectation:
            write_outputs({"status": "duplicate", "serial": cols[0], "signature": signature})
            return 0

    new_serial = format_serial(max_serial + 1)
    new_row = f"| {new_serial} | {signature} | {date_str} | {role} | {expectation} |"
    lines.insert(insert_idx, new_row)
    d00_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

    write_outputs({
        "status": "archived",
        "serial": new_serial,
        "signature": signature,
        "date": date_str,
    })
    return 0


def cmd_assign_pending(repo_root: Path) -> int:
    d00_path = repo_root / D00_REL_PATH
    content = d00_path.read_text(encoding="utf-8")
    lines = content.splitlines()
    first_data_idx, footer_idx, max_serial = find_table_bounds(lines)

    assigned: list[str] = []
    next_num = max_serial
    for idx in range(first_data_idx, footer_idx):
        s = lines[idx].strip()
        if not s.startswith("|"):
            continue
        cols = split_markdown_row(s)
        if len(cols) == 5 and cols[0] == "待定":
            next_num += 1
            serial = format_serial(next_num)
            cols[0] = serial
            lines[idx] = f"| {cols[0]} | {cols[1]} | {cols[2]} | {cols[3]} | {cols[4]} |"
            assigned.append(f"{serial}:{cols[1]}")

    output_path = os.environ.get("GITHUB_OUTPUT", "")
    changed = "true" if assigned else "false"
    summary = ", ".join(assigned)
    if assigned:
        d00_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as f:
            f.write(f"changed={changed}\n")
            f.write(f"assigned={summary}\n")
    print(json.dumps({"changed": changed, "assigned": assigned}, ensure_ascii=False))
    return 0


def cmd_pr_check(repo_root: Path, base_ref: str, head_ref: str) -> int:
    def run_git(*args: str) -> str:
        r = subprocess.run(
            ["git", "-c", "core.quotepath=false", *args],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        return r.stdout

    changed_files = [f.strip() for f in run_git("diff", "--name-only", f"{base_ref}...{head_ref}").splitlines() if f.strip()]
    errors: list[str] = []

    if changed_files != [D00_REL_PATH]:
        errors.append(
            f"联署 PR 仅允许修改 `{D00_REL_PATH}`，检测到其他文件变更：{changed_files}"
        )
        _report_errors(errors)
        return 1

    base_text = run_git("show", f"{base_ref}:{D00_REL_PATH}")
    head_text = run_git("show", f"{head_ref}:{D00_REL_PATH}")
    base_lines = base_text.splitlines()
    head_lines = head_text.splitlines()

    if len(head_lines) != len(base_lines) + 1:
        errors.append(
            f"联署 PR 仅允许在名录表格末尾新增恰好 1 行（当前变更行数差为 {len(head_lines) - len(base_lines)}）。"
        )
        _report_errors(errors)
        return 1

    first_data_idx, footer_idx, _ = find_table_bounds(base_lines)
    expected_insert_idx = footer_idx
    while expected_insert_idx > first_data_idx and not base_lines[expected_insert_idx - 1].strip().startswith("|"):
        expected_insert_idx -= 1

    if head_lines[:expected_insert_idx] != base_lines[:expected_insert_idx]:
        errors.append("检测到篡改名录之前的内容（包括宣言正文或已有联署人记录）。")
    if head_lines[expected_insert_idx + 1 :] != base_lines[expected_insert_idx:]:
        errors.append("检测到篡改名录表格末尾之后的内容，新增行必须严格追加在表格最后一行之后。")

    new_line = head_lines[expected_insert_idx]
    try:
        cols = split_markdown_row(new_line)
    except ValueError as exc:
        errors.append(f"新增行不是合法的 Markdown 表格行：{exc}")
        cols = []

    if cols:
        if len(cols) != 5:
            errors.append(f"新增行必须恰好包含 5 列（当前为 {len(cols)} 列），内容中如需使用 `|` 请转义为 `\\|`。")
        else:
            serial, signature, date_str, _role, expectation = cols
            if serial != "待定":
                errors.append(f"序号列必须填写 `待定`（当前为 `{serial}`），正式序号将在审核合并后自动顺次分配。")
            if not signature:
                errors.append("署名列不能为空。")
            if not DATE_RE.match(date_str):
                errors.append(f"登记日期须为 `YYYY-MM-DD` 格式（当前为 `{date_str}`）。")
            if not expectation:
                errors.append("对降临的期望列不能为空。")
            elif len(expectation) > 120:
                errors.append("对降临的期望过长（建议四十字以内，上限一百二十字）。")
            else:
                hint = detect_ai_ghostwriting(expectation)
                if hint:
                    errors.append(f"检测到疑似模型代写痕迹（「{hint}」），须由本人亲笔撰写。")

    if errors:
        _report_errors(errors)
        return 1

    print(f"OK: HAUC-D00 PR guard passed for row: {new_line}")
    return 0


def _report_errors(errors: list[str]) -> None:
    print("HAUC-D00 PR 自动核验未通过：", file=sys.stderr)
    for idx, err in enumerate(errors, 1):
        print(f"  {idx}. {err}", file=sys.stderr)


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: hauc_d00_bot.py <issue-sign|assign-pending|pr-check>", file=sys.stderr)
        return 2
    repo_root = Path(os.environ.get("REPO_ROOT", ".")).resolve()
    cmd = sys.argv[1]
    if cmd == "issue-sign":
        return cmd_issue_sign(repo_root)
    if cmd == "assign-pending":
        return cmd_assign_pending(repo_root)
    if cmd == "pr-check":
        if len(sys.argv) != 4:
            print("Usage: hauc_d00_bot.py pr-check <base_ref> <head_ref>", file=sys.stderr)
            return 2
        return cmd_pr_check(repo_root, sys.argv[2], sys.argv[3])
    print(f"Unknown command: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
