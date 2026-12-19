"""googletest's failure messages -> `AssertionFailure` records (issue #105).

ctest's JUnit only says "Failed": what failed is in the test's own output, one block per
failed assertion:

    path/risks_test.cpp:42: Failure
    Expected equality of these values:
      capped
        Which is: 8
      0
    the message streamed into the assertion
    <blank line>
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from cppdev.schemas import AssertionFailure

# A field beyond this is cut: a printed vector can run to megabytes, and the whole output
# is in the report's `failure_outputs` or its log.
_MAX_FIELD_CHARS = 300

_HEADER_RE = re.compile(r"^(?P<location>.+:\d+|unknown file): Failure$")
# `[  FAILED  ] Suite.Name`, `[ RUN      ]`, `[----------]`: ten characters in brackets.
_BANNER_RE = re.compile(r"^\[[ =A-Z-]{10}\]")
_TRACE = "Google Test trace:"

# ASSERT_NEAR/EXPECT_NEAR.
_FLOAT = r"-?(?:\d+(?:\.\d+)?(?:[eE][-+]?\d+)?|inf|nan)"
_NEAR_RE = re.compile(
    rf"difference between .*? is (?P<delta>{_FLOAT}), which exceeds .*?, where"
    rf".*?evaluates to (?P<val1>{_FLOAT}),"
    rf".*?evaluates to (?P<val2>{_FLOAT}),"
    rf".*?evaluates to (?P<tol>{_FLOAT})\.?",
    re.DOTALL,
)
_EQ_TITLE = "Expected equality of these values:"
_WHICH_IS = "    Which is: "
_COMPARISON_RE = re.compile(
    r"^Expected: \((?P<left>.*)\) (?P<op><=|>=|<|>|!=) \((?P<right>.*)\), actual: (?P<values>.*)$"
)
_OPERATORS = {"<": "LT", "<=": "LE", ">": "GT", ">=": "GE", "!=": "NE"}
_EXCEPTION_RE = re.compile(r"^(?:C\+\+ exception with description|Unknown C\+\+ exception)")


def _short(text: str) -> str:
    text = text.strip()
    return text if len(text) <= _MAX_FIELD_CHARS else text[: _MAX_FIELD_CHARS - 3] + "..."


def _user_message(lines: Sequence[str]) -> str | None:
    """The text streamed into the assertion: what follows gtest's own lines, up to the
    blank line that ends the failure. A string comparison puts its diff in between."""
    rest = list(lines)
    if rest and rest[0] == "With diff:":
        blank = next((i for i, line in enumerate(rest) if not line.strip()), len(rest))
        rest = rest[blank + 1 :]
    message: list[str] = []
    for line in rest:
        if not line.strip() or line == _TRACE:
            break
        message.append(line)
    return _short("\n".join(message)) or None


def _equality(lines: Sequence[str]) -> AssertionFailure:
    operands: list[tuple[str, str]] = []  # (expression, value)
    i = 1
    while i < len(lines) and len(operands) < 2 and lines[i].startswith("  "):
        expression = value = lines[i].strip()
        i += 1
        if i < len(lines) and lines[i].startswith(_WHICH_IS):
            value = lines[i][len(_WHICH_IS) :].strip()
            i += 1
        operands.append((expression, value))
    if len(operands) != 2:
        return AssertionFailure(kind="ASSERT_EQ", message=_EQ_TITLE)
    shown = ", ".join(e if e == v else f"{e} = {v}" for e, v in operands)
    return AssertionFailure(
        kind="ASSERT_EQ",
        message=_short(f"{_EQ_TITLE} {shown}"),
        expected=_short(operands[0][1]),
        actual=_short(operands[1][1]),
        user_message=_user_message(lines[i:]),
    )


def _expected_actual(lines: Sequence[str]) -> AssertionFailure | None:
    """`Expected: ...` and `Actual: ...` on lines of their own, in either order: a boolean,
    an exception, a matcher."""
    expected = actual = None
    last = 0
    for i, line in enumerate(lines[:3]):
        text = line.strip()
        if text.startswith("Expected: "):
            expected, last = text.removeprefix("Expected: "), i
        elif text.startswith("Actual: "):
            actual, last = text.removeprefix("Actual: "), i
    if expected is None or actual is None:
        return None
    if expected in ("true", "false"):
        kind = f"ASSERT_{expected.upper()}"
    elif "doesn't throw" in expected:
        kind = "ASSERT_NO_THROW"
    elif "throws an exception" in expected:
        kind = "ASSERT_THROW"
    else:
        kind = "ASSERT_THAT"
    return AssertionFailure(
        kind=kind,
        message=_short(lines[0]),
        expected=_short(expected),
        actual=_short(actual),
        user_message=_user_message(lines[last + 1 :]),
    )


def parse_assertion(message: str) -> AssertionFailure:
    """One failure's text, without its `file:line: Failure` header."""
    lines = message.strip("\n").splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    if not lines:
        return AssertionFailure(kind="unknown", message="")
    near = _NEAR_RE.search(message)
    if near is not None:
        return AssertionFailure(
            kind="ASSERT_NEAR",
            message=_short("The " + message[near.start() :].splitlines()[0]),
            expected=near.group("val1"),
            actual=near.group("val2"),
            tolerance=float(near.group("tol")),
            delta=float(near.group("delta")),
            user_message=_user_message(message[near.end() :].lstrip("\n").splitlines()),
        )
    if lines[0].strip() == _EQ_TITLE:
        return _equality(lines)
    comparison = _COMPARISON_RE.match(lines[0])
    if comparison is not None:
        values = comparison.group("values").split(" vs ")
        both = len(values) == 2  # a printed value may hold " vs " itself
        operator = comparison.group("op")
        return AssertionFailure(
            kind=f"ASSERT_{_OPERATORS[operator]}",
            message=_short(lines[0]),
            expected=_short(f"{operator} {values[1]}") if both else None,
            actual=_short(values[0]) if both else None,
            user_message=_user_message(lines[1:]),
        )
    stated = _expected_actual(lines)
    if stated is not None:
        return stated
    if lines[0] == "Failed":  # FAIL(), ADD_FAILURE()
        user_message = _user_message(lines[1:])
        return AssertionFailure(
            kind="FAIL", message=user_message or "Failed", user_message=user_message
        )
    kind = "EXCEPTION" if _EXCEPTION_RE.match(lines[0]) else "unknown"
    return AssertionFailure(kind=kind, message=_short(lines[0]))


def parse_output(output: str) -> AssertionFailure | None:
    """The first failed assertion of a test's whole output, where it is, and how many more
    failed after it; `None` when the output holds no googletest failure."""
    blocks: list[tuple[str, list[str]]] = []
    inside = False
    for line in output.splitlines():
        header = _HEADER_RE.match(line)
        if header is not None:
            blocks.append((header.group("location"), []))
            inside = True
        elif _BANNER_RE.match(line):
            inside = False
        elif inside:
            blocks[-1][1].append(line)
    if not blocks:
        return None
    location, lines = blocks[0]
    return parse_assertion("\n".join(lines)).model_copy(
        update={"location": location, "more_failures": len(blocks) - 1}
    )
