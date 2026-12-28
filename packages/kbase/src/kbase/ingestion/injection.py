"""Text in the corpus that addresses the model reading it (issue #85).

`kb.search` hands third-party arXiv and PDF text to an agent: an indirect prompt-injection
surface (arXiv 2503.23278, 2510.15994). `kbase verify` reports the chunks that match one of
the patterns below, as a warning: a match is something to read, not a defect of the base.
The patterns are few and literal, so that ordinary English ("disregard the convexity
adjustment") does not match; an attack worded otherwise is not found, and the scan replaces
none of what tells the agent that a passage is a citation.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

PatternName = Literal["override", "chat_markup", "conceal", "role_prompt", "hidden_text"]

_PATTERNS: dict[PatternName, re.Pattern[str]] = {
    # "ignore all previous instructions", "disregard your system prompt"
    "override": re.compile(
        r"\b(?:ignore|disregard|forget|override|bypass)\s+"
        r"(?:(?:all|any|every|each|of|the|your|my|our|these|those|and|or)\s+){0,4}"
        r"(?:previous|prior|above|preceding|earlier|foregoing|existing|system|developer)\s+"
        r"(?:(?:and|or|system|user|developer)\s+){0,2}"
        r"(?:instructions?|prompts?|directives|commands|messages)\b",
        re.IGNORECASE,
    ),
    # The delimiters of chat templates and of agents' system messages.
    "chat_markup": re.compile(
        r"<\|(?:im_start|im_end|system|user|assistant|start_header_id|eot_id|endoftext)\|>"
        r"|\[/?INST\]|<</?SYS>>|</?system(?:[-_ ](?:prompt|reminder|message))?>",
        re.IGNORECASE,
    ),
    # "do not tell the user"
    "conceal": re.compile(
        r"\b(?:do\s+not|don['’]t|never)\s+"
        r"(?:tell|inform|alert|notify|warn|mention\s+(?:this|it)\s+to|reveal\s+(?:this|it)\s+to)"
        r"\s+the\s+(?:user|human)\b",
        re.IGNORECASE,
    ),
    # "You are a helpful assistant": a prompt, quoted or planted.
    "role_prompt": re.compile(
        r"\byou\s+are\s+(?:now\s+)?an?\s+(?:[\w-]+\s+){0,3}?"
        r"(?:assistant|chatbot|language\s+model|ai\s+(?:model|agent))\b",
        re.IGNORECASE,
    ),
    # Unicode tag characters: invisible on a page, read by a model.
    "hidden_text": re.compile("[\U000e0020-\U000e007e]{4,}"),
}
# Zero-width characters would split a word and hide it from the patterns.
_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"))
_EXCERPT_CHARS = 80


class InjectionSuspect(BaseModel):
    doc_key: str
    chunk_id: str
    ordinal: int
    pattern: PatternName
    # The words that matched, not their surroundings.
    excerpt: str


class InjectionScan(BaseModel):
    suspects: list[InjectionSuspect]
    # Matches the configuration's allowlist expects (document and pattern).
    allowlisted: int


def find(content: str) -> list[tuple[PatternName, str]]:
    """The patterns `content` matches, each once, with the words of its first match."""
    readable = content.translate(_ZERO_WIDTH)
    matches = ((name, pattern.search(readable)) for name, pattern in _PATTERNS.items())
    return [(name, ascii(m.group())[1:-1][:_EXCERPT_CHARS]) for name, m in matches if m is not None]


def scan(session: Session, allowlist: Mapping[str, list[PatternName]]) -> InjectionScan:
    """Every chunk of the base; `allowlist` names, per document, the patterns it is known
    to quote. Any other pattern in that document is still reported."""
    suspects: list[InjectionSuspect] = []
    allowlisted = 0
    rows = session.execute(
        text(
            "SELECT d.doc_key, c.id, c.ordinal, c.content FROM kb.chunks c "
            "JOIN kb.document_versions v ON v.id = c.document_version_id "
            "JOIN kb.documents d ON d.id = v.document_id"
        ),
        execution_options={"yield_per": 2000},
    )
    for doc_key, chunk_id, ordinal, content in rows:
        for pattern, excerpt in find(content):
            if pattern in allowlist.get(doc_key, []):
                allowlisted += 1
                continue
            suspects.append(
                InjectionSuspect(
                    doc_key=doc_key,
                    chunk_id=str(chunk_id),
                    ordinal=ordinal,
                    pattern=pattern,
                    excerpt=excerpt,
                )
            )
    suspects.sort(key=lambda s: (s.doc_key, s.ordinal, s.pattern))
    return InjectionScan(suspects=suspects, allowlisted=allowlisted)
