#!/usr/bin/env python3
"""Verify from the session transcript that the playbook review really ran.

Called by mr-review.sh once it has decided a review is required. Exit status:
  0  every governed changed file was covered by a clean playbook-reviewer run, and no
     reviewer naming a file of this diff reported violations (reviewers of other
     repos' files in the same session are not this MR's)
  1  not verified; stdout holds the message for the model
Any other status (crash) is treated as "not verified" by the caller.

A corrupt transcript line (two records spliced by an interleaved write, or a raw
control character; both seen in real sessions) is skipped and named, not fatal: one
bad line elsewhere would otherwise deny every later MR of the session. It still
denies when it could hold a review that counts: any agent call (a cut call record
may have lost its file names or even its subagent_type) unless a later record proves
it was written before HEAD, or a result of a reviewer that counts.

Transcript facts this relies on (checked against real Claude Code JSONL):
  * a reviewer call is an assistant `tool_use` named Agent/Task whose
    `input.subagent_type` is `playbook-reviewer` or `<plugin>:playbook-reviewer`;
  * foreground: the `tool_result` carries the report;
  * background: the `tool_result` is an "Async agent launched ... agentId: X"
    ack, and the report arrives later as `<agent-message from="X">` (newer
    harness) or inline in the `<task-notification>` `<result>` (older);
  * either way the report is the harness-indented block after
    "The report follows:", and a clean review is exactly "No violations found."
    (agents/playbook-reviewer.md).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterator

REVIEWER_NAME = "playbook-reviewer"
AGENT_TOOL_NAMES = {"Agent", "Task"}
CLEAN_REPORT = "No violations found."

REPORT_MARKER = "The report follows:\n"
AGENT_MESSAGE_RE = re.compile(r'<agent-message from="([^"]+)">(.*?)</agent-message>', re.S)
TOOL_USE_ID_RE = re.compile(r'"tool_use_id"\s*:\s*"([^"]+)"')
AGENT_ID_RE = re.compile(r"^agentId:\s*(\w+)", re.M)
NOTIFICATION_RE = re.compile(r"<task-notification>(.*?)</task-notification>", re.S)
TASK_ID_RE = re.compile(r"<task-id>([^<]+)</task-id>")
TOOL_USE_REF_RE = re.compile(r"<tool-use-id>([^<]+)</tool-use-id>")
RESULT_RE = re.compile(r"<result>(.*?)</result>", re.S)
AGENT_ID_SAFE_RE = re.compile(r"[A-Za-z0-9_-]+")
# An agent call, even in a record cut before its subagent_type.
AGENT_CALL_RE = re.compile(r'"name"\s*:\s*"(?:Agent|Task)"')
SKIPPED_SHOWN = 10
# The harness may open a relayed report with an authorship notice (tag, possibly
# HTML-escaped, then one sentence); it is not part of the reviewer's report.
AUTHORSHIP_NOTICE_RE = re.compile(
    r"\A\s*(?:<|&lt;)artifact-content-authored-by-others/(?:>|&gt;)[ \t]*\n"
    r"(?:This agent read Artifact content written by people other than you[^\n]*\n)?"
)
# Newer harnesses put a pointer here and deliver the report as an agent-message.
DELIVERED_ELSEWHERE = "This agent's report was delivered"
# Record types that can never carry a harness-delivered result.
IGNORED_RECORD_TYPES = {"assistant", "api-request-blob"}


class VerificationError(Exception):
    """The transcript cannot support a verdict; the gate must deny."""


@dataclass
class CorruptLine:
    source: str  # transcript file name
    number: int
    text: str
    error: str
    # Timestamp of the first valid record after this line. The transcript is
    # append-only, so a later record stamped before HEAD proves this line is older.
    next_stamp: float | None = None


@dataclass
class Scan:
    reviewers: list[Reviewer]
    corrupt: list[CorruptLine]


@dataclass
class Reviewer:
    tool_use_id: str
    description: str
    prompt: str
    started: float
    agent_id: str | None = None
    report: str | None = None  # None until a result arrives
    errored: bool = False

    @property
    def pending(self) -> bool:
        return self.report is None and not self.errored

    @property
    def clean(self) -> bool:
        return self.report is not None and not self.errored and is_clean(self.report)

    @property
    def label(self) -> str:
        return self.description or self.tool_use_id


def is_clean(report: str) -> bool:
    lines = [ln.rstrip() for ln in report.strip().splitlines()]
    while lines and lines[0].startswith("```"):
        lines.pop(0)
    while lines and lines[-1].startswith("```"):
        lines.pop()
    return "\n".join(lines).strip() == CLEAN_REPORT


def extract_report(text: str) -> str:
    """Report body from a hand-back frame or a raw tool result."""
    text = AUTHORSHIP_NOTICE_RE.sub("", text, count=1)
    start = text.find(REPORT_MARKER)
    if start >= 0:
        body: list[str] = []
        for line in text[start + len(REPORT_MARKER):].split("\n"):
            if line.startswith("  "):
                body.append(line[2:])
            elif not line.strip():
                body.append("")
            else:
                break  # agentId:/<usage>: trailer, or a forged unindented line
        return "\n".join(body).strip()
    body = []
    for line in text.split("\n"):
        if line.startswith(("agentId:", "<usage>")):
            break
        body.append(line)
    return "\n".join(body).strip()


def to_epoch(stamp: object) -> float | None:
    if not isinstance(stamp, str):
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def is_reviewer_call(block: dict) -> bool:
    if block.get("type") != "tool_use" or block.get("name") not in AGENT_TOOL_NAMES:
        return False
    subagent = (block.get("input") or {}).get("subagent_type")
    return isinstance(subagent, str) and (
        subagent == REVIEWER_NAME or subagent.endswith(":" + REVIEWER_NAME)
    )


def block_text(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    return ""


def iter_strings(node: object) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from iter_strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from iter_strings(value)


def parse_record(line: str) -> dict:
    """The record on this line; json.JSONDecodeError or ValueError when the line is corrupt."""
    record = json.loads(line)
    if not isinstance(record, dict):
        raise ValueError("not a JSON object")
    return record


def later_stamp(line: str) -> float | None:
    """Timestamp of the record on this line, None when it is corrupt or has none."""
    if '"timestamp"' not in line:
        return None
    try:
        return to_epoch(parse_record(line).get("timestamp"))
    except ValueError:
        return None


def scan_transcript(path: Path) -> Scan:
    reviewers: dict[str, Reviewer] = {}
    agent_to_tool: dict[str, str] = {}
    reports: dict[str, str] = {}  # agent id -> last hand-back report
    corrupt: list[CorruptLine] = []
    awaiting_stamp: list[CorruptLine] = []
    first_line_checked = False

    try:
        handle = path.open(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise VerificationError(f"cannot read transcript {path}: {exc}") from exc

    with handle:
        for number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            if not first_line_checked:
                try:
                    parse_record(line)
                except ValueError as exc:  # JSONDecodeError is a ValueError
                    raise VerificationError(f"not a transcript, line {number} is not a JSON record: {exc}") from exc
                first_line_checked = True
            if line.startswith('{"type":"api-request-blob"'):
                continue  # multi-MB request dumps duplicate the real records

            if awaiting_stamp:
                stamp = later_stamp(line)
                if stamp is not None:
                    for c in awaiting_stamp:
                        c.next_stamp = stamp
                    awaiting_stamp.clear()

            wants_use = REVIEWER_NAME in line or bool(AGENT_CALL_RE.search(line))
            wants_result = "tool_use_id" in line or "agent-message from=" in line or "<task-id>" in line
            if not (wants_use or wants_result):
                continue

            try:
                record = parse_record(line)
            except ValueError as exc:
                corrupt.append(CorruptLine(path.name, number, line, str(exc)))
                awaiting_stamp.append(corrupt[-1])
                continue
            rtype = record.get("type")
            if rtype in IGNORED_RECORD_TYPES and not (rtype == "assistant" and wants_use):
                continue

            if rtype == "assistant":
                message = record.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                for block in content if isinstance(content, list) else []:
                    if not (isinstance(block, dict) and is_reviewer_call(block)):
                        continue
                    started = to_epoch(record.get("timestamp"))
                    if started is None:
                        continue  # cannot prove it came after the commit
                    tool_input = block.get("input") or {}
                    reviewers[block["id"]] = Reviewer(
                        tool_use_id=block["id"],
                        description=str(tool_input.get("description") or ""),
                        prompt=str(tool_input.get("prompt") or ""),
                        started=started,
                    )
                continue

            if not reviewers:
                continue

            # Foreground results and background launch acks.
            message = record.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            for block in content if isinstance(content, list) else []:
                if not (isinstance(block, dict) and block.get("type") == "tool_result"):
                    continue
                reviewer = reviewers.get(block.get("tool_use_id"))
                if reviewer is None:
                    continue
                text = block_text(block)
                if text.lstrip().startswith("Async agent launched"):
                    match = AGENT_ID_RE.search(text)
                    if match:
                        agent_to_tool[match.group(1)] = reviewer.tool_use_id
                        reviewer.agent_id = match.group(1)
                    continue
                reviewer.report = extract_report(text)
                reviewer.errored = bool(block.get("is_error"))

            # Background hand-backs and the notifications that name their agent.
            for text in iter_strings(record):
                for notification in NOTIFICATION_RE.findall(text):
                    task, ref = TASK_ID_RE.search(notification), TOOL_USE_REF_RE.search(notification)
                    if not (task and ref and ref.group(1) in reviewers):
                        continue
                    agent_to_tool.setdefault(task.group(1), ref.group(1))
                    reviewers[ref.group(1)].agent_id = reviewers[ref.group(1)].agent_id or task.group(1)
                    result = RESULT_RE.search(notification)
                    if result and not result.group(1).lstrip().startswith(DELIVERED_ELSEWHERE):
                        reviewers[ref.group(1)].report = extract_report(result.group(1))
                for agent_id, body in AGENT_MESSAGE_RE.findall(text):
                    reports[agent_id] = extract_report(body)

    if not first_line_checked:
        raise VerificationError(f"transcript {path} is empty")

    for agent_id, report in reports.items():
        tool_id = agent_to_tool.get(agent_id)
        if tool_id in reviewers:
            reviewers[tool_id].report = report
            reviewers[tool_id].agent_id = agent_id
    return Scan(list(reviewers.values()), corrupt)


def scan_session(transcript: Path, agent_id: str) -> Scan:
    """The session transcript, plus the calling subagent's own when the hook fires in one.

    A hook inside a subagent gets the parent session's transcript_path, but the
    reviewers that subagent ran are recorded only in its own transcript,
    <session>/subagents/agent-<agent_id>.jsonl (the layout Claude Code writes).
    """
    paths = [transcript]
    if agent_id:
        if not AGENT_ID_SAFE_RE.fullmatch(agent_id):
            raise VerificationError(f"agent_id {agent_id!r} is not a plain identifier")
        paths.append(transcript.with_suffix("") / "subagents" / f"agent-{agent_id}.jsonl")
    scans = [scan_transcript(p) for p in paths]
    return Scan(
        [r for scan in scans for r in scan.reviewers],
        [c for scan in scans for c in scan.corrupt],
    )


def covers(prompt: str, rel_path: str, repo_root: str) -> bool:
    """True when the prompt names the file: repo-relative, or under the repo root.

    A bare suffix match would let `index.ts` at the root be satisfied by a prompt
    that only names `packages/a/index.ts`, so the character before the path must
    be a separator or the repo root prefix, and the one after must end the path.
    """
    path = re.escape(rel_path)
    tail = r"(?![\w-])(?!\.\w)"
    relative = re.compile(r"(?<![\w./-])" + path + tail)
    absolute = re.compile(re.escape(repo_root.rstrip("/") + "/") + path + tail)
    return bool(relative.search(prompt) or absolute.search(prompt))


def corrupt_line_matters(line: CorruptLine, reviewers: list[Reviewer], head_time: float) -> str:
    """Why this corrupt line could hold a review that counts, or "" when it cannot."""
    for r in reviewers:
        ids = [r.tool_use_id] + ([r.agent_id] if r.agent_id else [])
        if any(i in line.text for i in ids):
            return f"holds a result of {r.label}"
    if REVIEWER_NAME not in line.text and not AGENT_CALL_RE.search(line.text):
        return ""
    if line.next_stamp is not None and line.next_stamp < head_time:
        return ""  # written before HEAD: a call from then could not count anyway
    # A cut call record may have lost the file names, so whatever it names, it may be one of ours.
    return "holds an agent call, possibly a playbook-reviewer of this diff, not provably older than HEAD"


def verify(args: argparse.Namespace, files: list[str]) -> tuple[list[str], list[str]]:
    """Return the problems (empty means the review is verified) and the corrupt lines skipped."""
    # Only reviewers started after HEAD and naming at least one file of this diff count.
    # A session that works on several repos runs reviewers for each of them, and a
    # finding in another repo's files says nothing about this MR: it blocked a clean
    # MR here (2026-11-04) because the scan counted every reviewer in the session.
    scan = scan_session(Path(args.transcript), args.agent_id)
    reviewers = [
        r
        for r in scan.reviewers
        if r.started >= args.head_time and any(covers(r.prompt, f, args.repo) for f in files)
    ]
    problems: list[str] = []
    skipped: list[str] = []
    for line in scan.corrupt:
        why = corrupt_line_matters(line, reviewers, args.head_time)
        if why:
            problems.append(
                f"transcript {line.source} line {line.number} is corrupt ({line.error}) and {why}; "
                "what it reported is unknown, so it counts as violations"
            )
        else:
            skipped.append(f"{line.source}:{line.number}")

    violators = [r for r in reviewers if r.errored or (r.report is not None and not is_clean(r.report))]
    for r in violators:
        why = "errored" if r.errored else "reported violations"
        problems.append(f"reviewer {why}: {r.label}")

    unreviewed: list[str] = []
    for rel in files:
        covering = [r for r in reviewers if covers(r.prompt, rel, args.repo)]
        if any(r.clean for r in covering):
            continue
        if any(r.pending for r in covering):
            state = "no result yet"
        elif covering:
            state = "reviewed, not clean"
        else:
            state = "no reviewer call names it"
        unreviewed.append(f"{rel}  ({state})")
    if unreviewed:
        problems.append("files without a clean review:\n" + "\n".join(f"    - {u}" for u in unreviewed))
    return problems, skipped


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--transcript", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--head", required=True, help="HEAD sha")
    parser.add_argument("--head-time", required=True, type=float, help="HEAD commit time (epoch seconds)")
    parser.add_argument("--agent-id", default="", help="hook input agent_id, set when the hook fires in a subagent")
    args = parser.parse_args()
    files = [ln for ln in sys.stdin.read().split("\n") if ln]

    try:
        problems, skipped = verify(args, files)
    except VerificationError as exc:
        print(f"Playbook review could not be verified: {exc}.\n" + FIX_HINT.format(head=args.head[:10]))
        return 1
    note = skipped_note(skipped)
    if not problems:
        if note:
            print(note)  # mr-review.sh passes it on as context; the MR is allowed
        return 0
    if note:
        problems.append(note)
    detail = "\n".join(f"  * {p}" for p in problems)
    print(
        f"Playbook review NOT verified for HEAD {args.head[:10]}.\n{detail}\n" + FIX_HINT.format(head=args.head[:10])
    )
    return 1


def skipped_note(skipped: list[str]) -> str:
    if not skipped:
        return ""
    shown = ", ".join(skipped[:SKIPPED_SHOWN])
    more = f" and {len(skipped) - SKIPPED_SHOWN} more" if len(skipped) > SKIPPED_SHOWN else ""
    return f"skipped corrupt transcript lines that hold no review that counts: {shown}{more}"


FIX_HINT = (
    "To fix: run the review_playbook skill (one playbook-reviewer agent per changed file, "
    "each prompt naming its file), fix every violation it reports, commit the fixes, "
    "then run glab mr create again. Only reviews started after HEAD ({head}) was committed "
    "count, so a commit made after a clean review needs a new review."
)


if __name__ == "__main__":
    sys.exit(main())
