from __future__ import annotations

from codeintel.hovertext import hover_to_signature_and_doc


def test_none_hover() -> None:
    assert hover_to_signature_and_doc(None) == (None, None)


def test_fenced_signature_and_doc() -> None:
    hover = {
        "contents": {"kind": "markdown", "value": "```cpp\nint foo(int x)\n```\nDoes a thing."}
    }
    signature, doc = hover_to_signature_and_doc(hover)
    assert signature == "int foo(int x)"
    assert doc == "Does a thing."


def test_fenced_signature_only() -> None:
    hover = {"contents": {"value": "```cpp\nint foo()\n```"}}
    signature, doc = hover_to_signature_and_doc(hover)
    assert signature == "int foo()"
    assert doc is None


def test_plain_string_contents() -> None:
    signature, doc = hover_to_signature_and_doc({"contents": "just some text"})
    assert signature is None
    assert doc == "just some text"


def test_list_of_marked_strings() -> None:
    hover = {"contents": ["```cpp\nint foo()\n```", "extra note"]}
    signature, doc = hover_to_signature_and_doc(hover)
    assert signature == "int foo()"
    assert doc == "extra note"


# What clangd 22 sends for `merge_timelines` in quant-modeling's core/timegrid.hpp when the
# client accepts markdown: the declaration is the *last* fenced block.
_CLANGD22_MARKDOWN = (
    "### function `merge_timelines`\n\n---\n"
    "\u2192 `TimeLine (aka std::vector<double>)`\n\nParameters:\n\n"
    "- `const TimeLine & a (aka const std::vector<double> &)`\n"
    "- `const TimeLine & b (aka const std::vector<double> &)`\n\n"
    "Union of two timelines, sorted and de-duplicated (within TIMELINE_EPS).\n\n---\n"
    "```cpp\n// In namespace quantModeling\n"
    "TimeLine merge_timelines(const TimeLine &a, const TimeLine &b)\n```"
)


def test_clangd22_markdown_hover_signature_is_the_last_block() -> None:
    signature, doc = hover_to_signature_and_doc(
        {"contents": {"kind": "markdown", "value": _CLANGD22_MARKDOWN}}
    )
    assert signature == "TimeLine merge_timelines(const TimeLine &a, const TimeLine &b)"
    assert doc is not None
    assert doc.startswith("\u2192 `TimeLine")
    assert "Union of two timelines" in doc
    assert "###" not in doc and "---" not in doc and "```" not in doc


def test_scope_comments_are_dropped_but_a_multiline_signature_is_kept() -> None:
    value = "```cpp\n// In PricingRegistry\npublic: PricingResult price(\n    int x) const\n```"
    signature, _ = hover_to_signature_and_doc({"contents": {"value": value}})
    assert signature == "public: PricingResult price(\n    int x) const"
