#!/usr/bin/env python3
"""Find and download the open copies of the references of refs.tsv.

For each reference: the addresses given in refs.tsv, then the open-access locations that
OpenAlex and Semantic Scholar know. A file is kept only when it is a PDF whose first pages
carry the title and the first author. No login, no captcha, no browser disguise: what a site
refuses is left for a person, with its official address.

    .mineru-venv/bin/python documents/buy_side_pipeline/fetch_open.py \
        --out /srv/knowledge/documents/classics --report <dir> [--only KEY ...] [--no-lookup]

Resumable: a reference whose PDF exists, or whose status in the report is final, is skipped.
Writes <report>/results.json.
"""

from __future__ import annotations

import argparse
import difflib
import html
import io
import json
import logging
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pypdf

UA = {"User-Agent": "agenticenv-kbase/1.0", "Accept": "application/pdf,text/html,*/*"}
# Copies there are uploaded by third parties, or the site forbids robots.
REFUSED = (
    "researchgate.",
    "academia.edu",
    "scribd.",
    "sci-hub",
    "libgen",
    "typeset.io",
    "ssrn.com",
    "coursehero",
    "studocu",
    "dokumen.pub",
)
logging.getLogger("pypdf").setLevel(logging.CRITICAL)
MAX_BYTES = 60_000_000
_last: dict[str, float] = {}


def norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.replace("ß", "ss"))
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def get(url: str, interval: float = 3.0) -> tuple[bytes, str]:
    host = urllib.parse.urlsplit(url).netloc
    wait = _last.get(host, 0) + interval - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    url = urllib.parse.quote(url, safe=":/?&=%#~+,;@()!$*'[]")
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
            return r.read(MAX_BYTES), r.url
    finally:
        _last[host] = time.monotonic()


def api(url: str) -> Any:
    for pause in (0, 10, 30):
        time.sleep(pause)
        try:
            return json.loads(get(url, 1.5)[0])
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return {}
            if exc.code not in (429, 500, 502, 503):
                raise
    return {}


def same(title: str, other: str) -> bool:
    a, b = norm(title), norm(other or "")
    return bool(b) and (
        difflib.SequenceMatcher(None, a, b).ratio() >= 0.88
        or (len(b.split()) >= 4 and (a.startswith(b) or b.startswith(a)))
    )


def lookup(ref: dict[str, Any]) -> dict[str, Any]:
    """Open locations, authors and official addresses, from the two indexes."""
    found: dict[str, Any] = {"urls": [], "pages": [], "authors": [], "doi": None, "ssrn": None}
    q = urllib.parse.quote(re.sub(r"[^\w\s-]", " ", ref["title"]))
    try:
        works = api(f"https://api.openalex.org/works?filter=title.search:{q}&per-page=10")
        for w in works.get("results", []):
            names = [a["author"]["display_name"] for a in w.get("authorships", [])]
            if not same(ref["title"], w.get("title") or "") or norm(ref["author"]) not in norm(
                " ".join(names)
            ):
                continue
            if len(names) > len(found["authors"]):
                found["authors"] = names
            doi = w.get("doi") or ""
            if "ssrn" in doi:
                found["ssrn"] = found["ssrn"] or doi
            elif doi and "nber" not in doi:
                found["doi"] = found["doi"] or doi
            for loc in w.get("locations", []):
                landing = loc.get("landing_page_url") or ""
                if "ssrn.com" in landing:
                    found["ssrn"] = landing
                if loc.get("pdf_url"):
                    found["urls"].append(loc["pdf_url"])
                elif loc.get("is_oa") and landing:
                    found["pages"].append(landing)
    except Exception as exc:  # noqa: BLE001
        found["openalex_error"] = repr(exc)[:200]
    try:
        s2 = api(
            "https://api.semanticscholar.org/graph/v1/paper/search/match?query="
            f"{q}&fields=title,authors,openAccessPdf,externalIds"
        )
        for p in s2.get("data", []):
            names = [a["name"] for a in p.get("authors", [])]
            if same(ref["title"], p.get("title") or "") and norm(ref["author"]) in norm(
                " ".join(names)
            ):
                found["authors"] = found["authors"] or names
                url = (p.get("openAccessPdf") or {}).get("url")
                if url:
                    found["urls"].append(url)
                ids = p.get("externalIds") or {}
                if ids.get("ArXiv"):
                    found["urls"].insert(0, f"https://arxiv.org/pdf/{ids['ArXiv']}")
                if ids.get("DOI") and not found["doi"]:
                    found["doi"] = f"https://doi.org/{ids['DOI']}"
    except Exception as exc:  # noqa: BLE001
        found["s2_error"] = repr(exc)[:200]
    return found


def check(body: bytes, ref: dict[str, Any]) -> tuple[str, int]:
    """(verdict, pages). Verdicts: ok, no_text (scan, to look at), wrong, short, broken."""
    try:
        reader = pypdf.PdfReader(io.BytesIO(body))
        pages = len(reader.pages)
        text = norm(" ".join((p.extract_text() or "") for p in reader.pages[:4]))
    except Exception:  # noqa: BLE001
        return "broken", 0
    if pages < 5:
        return "short", pages
    if len(text) < 300:
        return "no_text", pages
    words = [w for w in norm(ref["title"]).split() if len(w) > 2]
    glued = text.replace(" ", "")
    share = sum(w in glued for w in words) / max(1, len(words))
    author = norm(ref["author"]).replace(" ", "") in glued
    return ("ok" if share >= 0.8 and author else "wrong"), pages


def pdf_links(body: bytes, base: str) -> list[str]:
    text = body.decode("utf-8", "replace")
    links = re.findall(r'citation_pdf_url"?\s+content="([^"]+)"', text)
    links += re.findall(r'href="([^"]+?\.pdf(?:\?[^"]*)?)"', text, re.I)[:4]
    return [urllib.parse.urljoin(base, html.unescape(u)) for u in links]


def fetch(ref: dict[str, Any], out: Path, use_lookup: bool) -> dict[str, Any]:
    result: dict[str, Any] = {**ref, "status": "missing", "tried": []}
    queue: list[str] = []
    for seed in ref["seeds"]:
        if seed.startswith("nber:"):
            n = seed[5:]
            result["nber"] = f"https://www.nber.org/papers/w{n}"
            queue.append(f"https://www.nber.org/system/files/working_papers/w{n}/w{n}.pdf")
        else:
            queue.append(seed)
    if use_lookup:
        found = lookup(ref)
        result.update({k: v for k, v in found.items() if k not in ("urls", "pages")})
        queue += found["urls"] + found["pages"]
    seen: set[str] = set()
    while queue and len(seen) < 14:
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        if any(h in url for h in REFUSED):
            result["tried"].append([url, "skipped"])
            continue
        try:
            body, final = get(url)
        except Exception as exc:  # noqa: BLE001
            result["tried"].append([url, str(exc)[:80]])
            continue
        if body[:1024].lstrip()[:4] != b"%PDF":
            extra = [u for u in pdf_links(body, final) if u not in seen]
            queue = extra + queue
            result["tried"].append([url, f"page, {len(extra)} PDF links"])
            continue
        verdict, pages = check(body, ref)
        result["tried"].append([url, f"{verdict}, {pages} pages"])
        if verdict == "ok" or (verdict == "no_text" and result["status"] == "missing"):
            (out / f"{ref['key']}.pdf").write_bytes(body)
            result.update(
                status="fetched" if verdict == "ok" else "to_check",
                url=url,
                pages=pages,
                size=len(body),
            )
            if verdict == "ok":
                break
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--only", nargs="*")
    parser.add_argument("--no-lookup", action="store_true")
    args = parser.parse_args()
    args.report.mkdir(parents=True, exist_ok=True)
    report = args.report / "results.json"
    done: dict[str, Any] = json.loads(report.read_text()) if report.exists() else {}
    for line in (Path(__file__).parent / "refs.tsv").read_text().splitlines():
        if line.startswith("#") or not line.strip():
            continue
        lot, key, author, year, topic, title, seeds = line.split("|")
        if args.only and key not in args.only:
            continue
        if not args.only and key in done and done[key]["status"] != "missing":
            continue
        if (args.out / f"{key}.pdf").exists() and key not in done:
            done[key] = {"key": key, "lot": lot, "title": title, "status": "already_there"}
            continue
        ref = {
            "key": key,
            "lot": lot,
            "author": author,
            "year": int(year),
            "topic": topic,
            "title": title,
            "seeds": seeds.split(),
        }
        done[key] = fetch(ref, args.out, not args.no_lookup)
        report.write_text(json.dumps(done, indent=1, ensure_ascii=False))
        print(done[key]["status"], key, done[key].get("url", ""), flush=True)


if __name__ == "__main__":
    main()
