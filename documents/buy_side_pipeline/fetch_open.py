#!/usr/bin/env python3
"""Find and download the open copies of the references of refs.tsv.

For each reference: the addresses given in refs.tsv, then the open-access locations that
OpenAlex and Semantic Scholar know. OpenAlex is read by DOI (free; DOIs come from Semantic
Scholar and Crossref): without a key, its title search stops after about 100 queries a day.
A file is kept only when it is a PDF whose first pages carry the title and the first author.
No login, no captcha, no browser disguise: what a site refuses is left for a person, with
its official address.

    .mineru-venv/bin/python documents/buy_side_pipeline/fetch_open.py \
        --out /srv/knowledge/documents/classics --report <dir> [--only KEY ...] [--no-lookup]

Resumable: a reference whose PDF exists, or whose status in the report is final, is skipped.
Writes <report>/results.json.

In refs.tsv, `=URL` is an address whose file a person looked at and accepted (a scan, a
title that differs), and `!URL` one they rejected (another paper, a third party's copy).
"""

from __future__ import annotations

import argparse
import difflib
import html
import io
import json
import logging
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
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
# One request at a time per host, `interval` apart, whatever the number of workers.
_locks: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)


def norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.replace("ß", "ss"))
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def get(url: str, interval: float = 3.0) -> tuple[bytes, str]:
    host = urllib.parse.urlsplit(url).netloc
    url = urllib.parse.quote(url, safe=":/?&=%#~+,;@()!$*'[]")
    with _locks[host]:
        wait = _last.get(host, 0) + interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
                return r.read(MAX_BYTES), r.url
        finally:
            _last[host] = time.monotonic()


def api(url: str, pauses: tuple[int, ...] = (0, 5, 15, 30)) -> Any:
    """Decoded JSON, {} on 404. Raises when the service keeps refusing: a lookup that did
    not happen must not read as "nothing found"."""
    last: urllib.error.HTTPError | None = None
    for pause in pauses:
        time.sleep(pause)
        try:
            return json.loads(get(url, 1.2)[0])
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return {}
            if exc.code not in (429, 500, 502, 503):
                raise
            last = exc
    assert last is not None
    raise last


def same(title: str, other: str) -> bool:
    a, b = norm(title), norm(other or "")
    return bool(b) and (
        difflib.SequenceMatcher(None, a, b).ratio() >= 0.88
        or (len(b.split()) >= 4 and (a.startswith(b) or b.startswith(a)))
    )


def read_openalex(w: dict[str, Any], ref: dict[str, Any], found: dict[str, Any]) -> None:
    names = [a["author"]["display_name"] for a in w.get("authorships", [])]
    if not same(ref["title"], w.get("title") or "") or norm(ref["author"]) not in norm(
        " ".join(names)
    ):
        return
    if len(names) > len(found["authors"]):
        found["authors"] = names
    add_doi(w.get("doi") or "", found)
    for loc in w.get("locations", []):
        landing = loc.get("landing_page_url") or ""
        if "ssrn.com" in landing:
            found["ssrn"] = landing
        if loc.get("pdf_url"):
            found["urls"].append(loc["pdf_url"])
        elif loc.get("is_oa") and landing:
            found["pages"].append(landing)


def add_doi(doi: str, found: dict[str, Any]) -> None:
    doi = doi.lower()
    if "ssrn" in doi:
        found["ssrn"] = found["ssrn"] or doi
    elif doi and "nber" not in doi and "10.3386/" not in doi:
        found["doi"] = found["doi"] or doi


def lookup(ref: dict[str, Any]) -> dict[str, Any]:
    """Open locations, authors and official addresses, from the three indexes."""
    found: dict[str, Any] = {"urls": [], "pages": [], "authors": [], "doi": None, "ssrn": None}
    dois: list[str] = []
    q = urllib.parse.quote(re.sub(r"[^\w\s-]", " ", ref["title"]))
    try:
        s2 = api(
            "https://api.semanticscholar.org/graph/v1/paper/search/match?query="
            f"{q}&fields=title,authors,openAccessPdf,externalIds",
            (0, 4),  # often refuses without a key, and the other two cover most of it
        )
        for p in s2.get("data", []):
            names = [a["name"] for a in p.get("authors", [])]
            if same(ref["title"], p.get("title") or "") and norm(ref["author"]) in norm(
                " ".join(names)
            ):
                found["authors"] = names
                url = (p.get("openAccessPdf") or {}).get("url")
                if url:
                    found["urls"].append(url)
                ids = p.get("externalIds") or {}
                if ids.get("ArXiv"):
                    found["urls"].insert(0, f"https://arxiv.org/pdf/{ids['ArXiv']}")
                if ids.get("DOI"):
                    dois.append(ids["DOI"].lower())
    except Exception as exc:  # noqa: BLE001
        found["s2_error"] = repr(exc)[:200]
    try:
        works = api(
            f"https://api.crossref.org/works?query.bibliographic={q}"
            f"&query.author={urllib.parse.quote(ref['author'])}&rows=8&select=title,DOI,author"
        )
        for item in works.get("message", {}).get("items", []):
            names = [
                f"{a.get('given', '')} {a.get('family', '')}".strip()
                for a in item.get("author", [])
            ]
            if same(ref["title"], " ".join(item.get("title") or [])) and norm(
                ref["author"]
            ) in norm(" ".join(names)):
                found["authors"] = found["authors"] or names
                dois.append(item["DOI"].lower())
    except Exception as exc:  # noqa: BLE001
        found["crossref_error"] = repr(exc)[:200]
    dois = list(dict.fromkeys(dois))[:5]
    for doi in dois:
        add_doi(f"https://doi.org/{doi}", found)
    try:
        for doi in dois:
            work = api(f"https://api.openalex.org/works/doi:{urllib.parse.quote(doi)}")
            read_openalex(work, ref, found)
        if not dois:
            works = api(f"https://api.openalex.org/works?filter=title.search:{q}&per-page=10")
            for w in works.get("results", []):
                read_openalex(w, ref, found)
    except Exception as exc:  # noqa: BLE001
        found["openalex_error"] = repr(exc)[:200]
    return found


def check(body: bytes, ref: dict[str, Any]) -> tuple[str, int]:
    """(verdict, pages). Verdicts: ok, no_text (scan without a usable text layer, to look
    at), wrong, short, broken."""
    try:
        reader = pypdf.PdfReader(io.BytesIO(body))
        pages = len(reader.pages)
        text = norm(" ".join((p.extract_text() or "") for p in reader.pages[:4]))
    except Exception:  # noqa: BLE001
        return "broken", 0
    if pages < 5:
        return "short", pages
    common = sum(w in {"the", "of", "and", "in", "to", "a", "is"} for w in text.split())
    if len(text) < 300 or common < 0.1 * len(text.split()):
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
    rejected = {s[1:] for s in ref["seeds"] if s.startswith("!")}
    checked = {s[1:] for s in ref["seeds"] if s.startswith("=")}
    for seed in (s.lstrip("=") for s in ref["seeds"] if not s.startswith("!")):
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
    seen = set(rejected)
    while queue and len(seen) < 14 + len(rejected):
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
        if url in checked and pages:
            verdict = "ok"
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
    parser.add_argument("--workers", type=int, default=6, help="references in parallel")
    args = parser.parse_args()
    args.report.mkdir(parents=True, exist_ok=True)
    report = args.report / "results.json"
    done: dict[str, Any] = json.loads(report.read_text()) if report.exists() else {}
    refs: list[dict[str, Any]] = []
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
        refs.append(
            {
                "key": key,
                "lot": lot,
                "author": author,
                "year": int(year),
                "topic": topic,
                "title": title,
                "seeds": seeds.split(),
            }
        )
    with ThreadPoolExecutor(args.workers) as pool:
        jobs = {pool.submit(fetch, ref, args.out, not args.no_lookup): ref for ref in refs}
        for job in as_completed(jobs):
            key = jobs[job]["key"]
            done[key] = job.result()
            report.write_text(json.dumps(done, indent=1, ensure_ascii=False))
            print(done[key]["status"], key, done[key].get("url", ""), flush=True)
    report.write_text(json.dumps(done, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
