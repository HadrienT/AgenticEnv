from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from cppdev.schemas import (
    Diagnostic,
    DiagnosticsReport,
    DiagnosticsSummary,
    RelatedLocation,
    Severity,
)

# gcc and clang share this line shape: "<file>:<line>:<col>: <severity>: <message>"
_DIAG_RE = re.compile(
    r"^(?P<file>[^\s:][^:]*):(?P<line>\d+):(?P<column>\d+): "
    r"(?P<severity>error|warning|note): (?P<message>.*)$"
)

# nvcc's front end (cudafe++): "<file>(<line>): <severity>[ #<code>]: <message>", no column.
# The message may go on over indented lines, then come the source line and a caret.
_NVCC_RE = re.compile(
    r"^(?P<file>[^\s(][^(]*)\((?P<line>\d+)\): "
    r"(?P<severity>error|warning|catastrophic error|internal error|note|remark)"
    r"(?: #(?P<code>[\w-]+))?: (?P<message>.*)$"
)

# The CUDA toolchain's own tools, and nvcc's driver: "ptxas error   : <message>".
_TOOL_RE = re.compile(
    r"^(?P<tool>nvcc|ptxas|nvlink|fatbinary|cicc|cudafe\+\+)\s+"
    r"(?P<severity>error|warning|fatal)\s*: (?P<message>.*)$"
)

# The linker, through gcc or nvcc: "<object or source>:(.text+0x1c): undefined reference to
# `f()'", or "/usr/bin/ld: cannot find -lfoo: No such file or directory".
_LD_PREFIX = r"(?:\S*/)?ld(?:\.\w+)?: "
_LD_RE = re.compile(
    rf"^(?:(?:{_LD_PREFIX})?(?P<where>\S.*?): (?P<undefined>undefined reference to .*)"
    rf"|{_LD_PREFIX}(?P<message>cannot find .*))$"
)

_NINJA_FAILED_RE = re.compile(r"^FAILED: (?P<step>.+?)\s*$")

# Lines that are part of a template-instantiation trace, in either gcc or clang phrasing.
# These are folded: counted, never shown, never turned into a `related` entry.
_TRACE_RE = re.compile(
    r"(in instantiation of|instantiated from|required from|requested here"
    r"|in substitution of|required by substitution)",
    re.IGNORECASE,
)

# nvcc's trace, after the caret: "detected during:" then one `instantiation of "..." at
# line <n> of <file>` per level, the outermost last (all on one line for a single level);
# `of <file>` is left out when the caller is in the diagnostic's own file.
_NVCC_INSTANTIATION_RE = re.compile(
    r'instantiation of (?P<what>".*?")(?: at line (?P<line>\d+)(?: of (?P<file>.+?))?)?\s*$'
)

_MAX_MESSAGE_LEN = 300
_MAX_UNPARSED_LINES = 40

_Key = tuple[str | None, int | None, int | None, str]


def _relativize(file: str, workspace_root: Path) -> str:
    path = Path(file)
    if not path.is_absolute():
        return file
    try:
        return str(path.relative_to(workspace_root))
    except ValueError:
        return file  # e.g. a system header: not under the workspace, not a host leak


def _condense(message: str) -> str:
    message = " ".join(message.split())
    if len(message) > _MAX_MESSAGE_LEN:
        return message[: _MAX_MESSAGE_LEN - 1] + "…"
    return message


@dataclass
class _Collector:
    workspace_root: Path
    errors: dict[_Key, Diagnostic] = field(default_factory=dict)
    warnings: dict[_Key, Diagnostic] = field(default_factory=dict)
    order: list[tuple[Severity, _Key]] = field(default_factory=list)
    failed_steps: list[str] = field(default_factory=list)
    pending_trace_count: int = 0
    last: Diagnostic | None = None

    def add(
        self,
        severity: Severity,
        *,
        file: str | None,
        line: int | None,
        column: int | None,
        message: str,
        code: str | None = None,
        tool: str | None = None,
    ) -> Diagnostic:
        rel_file = _relativize(file, self.workspace_root) if file is not None else None
        message = _condense(message)
        key: _Key = (rel_file, line, column, message)
        bucket = self.errors if severity == "error" else self.warnings
        diagnostic = bucket.get(key)
        if diagnostic is not None:
            diagnostic.occurrences += 1
        else:
            diagnostic = Diagnostic(
                severity=severity,
                file=rel_file,
                line=line,
                column=column,
                code=code,
                tool=tool,
                message=message,
                template_trace_omitted=self.pending_trace_count,
            )
            bucket[key] = diagnostic
            self.order.append((severity, key))
        self.pending_trace_count = 0
        self.last = diagnostic
        return diagnostic

    def trace_line(self) -> None:
        if self.last is not None:
            self.last.template_trace_omitted += 1
        else:
            self.pending_trace_count += 1

    def note(self, *, file: str, line: int, message: str) -> None:
        if self.last is not None:
            self.last.related.append(
                RelatedLocation(
                    file=_relativize(file, self.workspace_root),
                    line=line,
                    note=_condense(message),
                )
            )


def _is_header(line: str) -> bool:
    return any(regex.match(line) is not None for regex in (_DIAG_RE, _NVCC_RE, _TOOL_RE, _LD_RE))


def _is_nvcc_trace(line: str) -> bool:
    return "detected during" in line or _NVCC_INSTANTIATION_RE.search(line) is not None


def _consume_nvcc(lines: list[str], start: int, collector: _Collector, match: re.Match[str]) -> int:
    """One nvcc diagnostic: its header at `start`, then every line up to a blank line or
    the next diagnostic. Returns the index of the first line it did not consume."""
    end = start + 1
    while end < len(lines) and lines[end].strip() and not _is_header(lines[end]):
        end += 1
    block = lines[start + 1 : end]
    caret = next((i for i, line in enumerate(block) if line.strip() == "^"), None)
    if caret is not None:
        # The line just above the caret quotes the source; above it, the message goes on
        # (e.g. "argument types are: (int, int, int)"); below it, the instantiation trace.
        continuation, trace = block[: max(caret - 1, 0)], block[caret + 1 :]
    else:
        first_trace = next((i for i, ln in enumerate(block) if _is_nvcc_trace(ln)), len(block))
        continuation, trace = block[:first_trace], block[first_trace:]

    severity_word = match.group("severity")
    message = " ".join([match.group("message"), *(ln.strip() for ln in continuation)])
    file, line_no = match.group("file"), int(match.group("line"))

    if severity_word in ("note", "remark"):
        collector.note(file=file, line=line_no, message=message)
        return end

    diagnostic = collector.add(
        "warning" if severity_word == "warning" else "error",
        file=file,
        line=line_no,
        column=None,
        message=message,
        code=match.group("code"),
    )
    levels = [m for ln in trace if (m := _NVCC_INSTANTIATION_RE.search(ln)) is not None]
    if levels:
        outermost = levels[-1]
        # The outermost instantiation is in the caller's own code: for an error inside a
        # header template, the one line that says where it came from. "at line <n>" with no
        # "of <file>" is in the diagnostic's own file.
        if outermost.group("line") is not None:
            diagnostic.related.append(
                RelatedLocation(
                    file=_relativize(outermost.group("file") or file, collector.workspace_root),
                    line=int(outermost.group("line")),
                    note=_condense(f"instantiated from here: {outermost.group('what')}"),
                )
            )
        diagnostic.template_trace_omitted += len(levels) - 1
    return end


def parse_compiler_output(
    raw: str,
    *,
    workspace_root: Path,
    max_warnings: int = 20,
) -> DiagnosticsReport:
    """Parses concatenated compiler, linker and Ninja output into condensed, deduplicated
    diagnostics: gcc and clang, nvcc's front end, ptxas/nvlink/nvcc's driver, and the
    linker's undefined references.

    Template-instantiation chains are folded to a counter; notes that don't reference an
    instantiation trace (e.g. "candidate declared here") become `related` locations instead.
    For nvcc, the outermost instantiation (the caller's line) is kept as a related location.
    """
    collector = _Collector(workspace_root=workspace_root)
    lines = raw.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        nvcc = _NVCC_RE.match(line)
        if nvcc is not None:
            i = _consume_nvcc(lines, i, collector, nvcc)
            continue
        i += 1
        _parse_line(line, collector)

    ordered_errors = [collector.errors[key] for sev, key in collector.order if sev == "error"]
    ordered_warnings = [collector.warnings[key] for sev, key in collector.order if sev == "warning"]

    truncated = max(0, len(ordered_warnings) - max_warnings)
    kept_warnings = ordered_warnings[:max_warnings]

    summary = DiagnosticsSummary(
        errors=len(ordered_errors),
        warnings=len(ordered_warnings),
        first_error_file=ordered_errors[0].file if ordered_errors else None,
        first_error_line=ordered_errors[0].line if ordered_errors else None,
    )
    return DiagnosticsReport(
        summary=summary,
        errors=ordered_errors,
        warnings=kept_warnings,
        truncated_diagnostics=truncated,
        failed_steps=collector.failed_steps,
    )


def _parse_line(line: str, collector: _Collector) -> None:
    """Every line shape but nvcc's, which spans several lines."""
    root = collector.workspace_root
    failed = _NINJA_FAILED_RE.match(line)
    if failed is not None:
        collector.failed_steps.append(_condense(failed.group("step").replace(f"{root}/", "")))
        return

    tool = _TOOL_RE.match(line)
    if tool is not None:
        collector.add(
            "warning" if tool.group("severity") == "warning" else "error",
            file=None,
            line=None,
            column=None,
            message=tool.group("message"),
            tool=tool.group("tool"),
        )
        return

    linker = _LD_RE.match(line)
    if linker is not None:
        if linker.group("undefined") is not None:
            where = _relativize(linker.group("where"), root)
            message = f"{where}: {linker.group('undefined')}"
        else:
            message = linker.group("message")
        collector.add("error", file=None, line=None, column=None, message=message, tool="ld")
        return

    match = _DIAG_RE.match(line)
    if match is None:
        if _TRACE_RE.search(line):
            collector.trace_line()
        return  # source snippet / caret / "In file included from" noise: dropped

    severity = match.group("severity")
    message = match.group("message")
    if severity == "note":
        if _TRACE_RE.search(message):
            collector.trace_line()
        else:
            collector.note(file=match.group("file"), line=int(match.group("line")), message=message)
        return
    collector.add(
        "error" if severity == "error" else "warning",
        file=match.group("file"),
        line=int(match.group("line")),
        column=int(match.group("column")),
        message=message,
    )


def attach_unparsed_output(
    report: DiagnosticsReport, raw: str, *, failed: bool, workspace_root: Path
) -> DiagnosticsReport:
    """A failed command whose output held no error the parser knows keeps the last lines
    of that output (`unparsed_output`), workspace paths made relative: an unrecognised
    error must never vanish."""
    if failed and report.summary.errors == 0:
        kept = [line.rstrip() for line in raw.splitlines() if line.strip()]
        excerpt = "\n".join(kept[-_MAX_UNPARSED_LINES:])
        report.unparsed_output = excerpt.replace(f"{workspace_root}/", "")
    return report
