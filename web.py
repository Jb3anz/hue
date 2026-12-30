"""Opt-in, online-only web search & local multi-step Deep Research for H.U.E.

Zero extra pip packages, zero CAPTCHA scraping:
- Strictly OFF by default (`enabled = False`).
- Checks internet connectivity before every request.
- Standard search: Google CSE (if GOOGLE_API_KEY + GOOGLE_CSE_ID set) ->
  DuckDuckGo Instant Answer + Wikipedia full-text search.
- Deep Research: local LLM plans 3-4 sub-queries -> searches Wikipedia,
  Hacker News Algolia, StackExchange, arXiv (plus Google CSE if configured) ->
  reads top full articles -> synthesizes a cited report -> saves to notes/
  and indexes it into rag.py automatically.
"""
import html as html_lib
import json
import os
import re
import socket
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

import llm_backend
import ollama
import rag

enabled = False  # Controlled by GUI header toggle ("Web: OFF" / "Web: ON")
_UA = "HUE-Local-Assistant/1.0 (local research client)"
_TIMEOUT = 7.0


def set_enabled(state: bool):
    global enabled
    enabled = bool(state)


def is_online(timeout: float = 1.5) -> bool:
    for host, port in (("1.1.1.1", 443), ("8.8.8.8", 53)):
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            continue
    return False


def _get_text(url: str, timeout: float = _TIMEOUT, max_bytes: int = 250_000) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(max_bytes).decode("utf-8", errors="ignore")


def _get_json(url: str, timeout: float = _TIMEOUT) -> dict | list:
    return json.loads(_get_text(url, timeout=timeout))


def _strip_html(raw: str) -> str:
    s = re.sub(r"(?is)<(script|style|noscript|header|footer|nav).*?>.*?</\1>", " ", raw)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    s = html_lib.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def _google_cse(query: str, limit: int = 5) -> list[dict]:
    key = os.getenv("GOOGLE_API_KEY", "").strip()
    cse = os.getenv("GOOGLE_CSE_ID", "").strip()
    if not (key and cse):
        return []
    params = urllib.parse.urlencode({"key": key, "cx": cse, "q": query, "num": min(10, limit)})
    data = _get_json(f"https://www.googleapis.com/customsearch/v1?{params}")
    results = []
    for item in data.get("items", [])[:limit]:
        results.append({
            "title": str(item.get("title", "")).strip(),
            "snippet": str(item.get("snippet", "")).replace("\n", " ").strip(),
            "url": str(item.get("link", "")).strip(),
            "source": "Google",
        })
    return results


def _ddg_instant(query: str, limit: int = 4) -> list[dict]:
    params = urllib.parse.urlencode({
        "q": query, "format": "json", "no_html": "1", "skip_disambig": "1",
    })
    data = _get_json(f"https://api.duckduckgo.com/?{params}")
    results = []
    abstract = str(data.get("AbstractText") or "").strip()
    if abstract:
        results.append({
            "title": str(data.get("Heading") or query).strip(),
            "snippet": abstract[:420],
            "url": str(data.get("AbstractURL") or "").strip(),
            "source": "DuckDuckGo",
        })
    for topic in data.get("RelatedTopics") or []:
        if len(results) >= limit:
            break
        if isinstance(topic, dict) and topic.get("Text"):
            results.append({
                "title": str(topic.get("Text", ""))[:70].strip(),
                "snippet": str(topic.get("Text", ""))[:320].strip(),
                "url": str(topic.get("FirstURL") or "").strip(),
                "source": "DuckDuckGo",
            })
    return results


def _wikipedia(query: str, limit: int = 3) -> list[dict]:
    params = urllib.parse.urlencode({
        "action": "query", "list": "search", "srsearch": query, "srlimit": limit, "format": "json",
    })
    data = _get_json(f"https://en.wikipedia.org/w/api.php?{params}")
    hits = (data.get("query") or {}).get("search") or []
    results = []
    for h in hits[:limit]:
        title = str(h.get("title") or "").strip()
        if not title:
            continue
        slug = urllib.parse.quote(title.replace(" ", "_"))
        url = f"https://en.wikipedia.org/wiki/{slug}"
        snippet = ""
        try:
            sdata = _get_json(f"https://en.wikipedia.org/api/rest_v1/page/summary/{slug}")
            snippet = str(sdata.get("extract") or "")[:450].strip()
        except Exception:
            snippet = _strip_html(str(h.get("snippet") or ""))[:350]
        if snippet:
            results.append({"title": title, "snippet": snippet, "url": url, "source": "Wikipedia"})
    return results


def _wiki_full_intro(title: str, max_chars: int = 2400) -> str:
    params = urllib.parse.urlencode({
        "action": "query", "prop": "extracts", "explaintext": "1", "exintro": "0",
        "titles": title, "format": "json",
    })
    data = _get_json(f"https://en.wikipedia.org/w/api.php?{params}")
    pages = (data.get("query") or {}).get("pages") or {}
    for pg in pages.values():
        ext = str(pg.get("extract") or "").strip()
        if ext:
            return re.sub(r"\s+", " ", ext)[:max_chars]
    return ""


def _hn_algolia(query: str, limit: int = 3) -> list[dict]:
    params = urllib.parse.urlencode({"query": query, "tags": "story", "hitsPerPage": limit})
    data = _get_json(f"https://hn.algolia.com/api/v1/search?{params}")
    results = []
    for h in data.get("hits") or []:
        title = str(h.get("title") or "").strip()
        url = str(h.get("url") or f"https://news.ycombinator.com/item?id={h.get('objectID','')}").strip()
        pts = h.get("points") or 0
        cmts = h.get("num_comments") or 0
        story_txt = _strip_html(str(h.get("story_text") or ""))[:260]
        if title:
            snippet = f"{story_txt} ({pts} pts, {cmts} comments on HN)".strip()
            results.append({"title": title, "snippet": snippet, "url": url, "source": "HackerNews"})
    return results


def _stackexchange(query: str, limit: int = 2) -> list[dict]:
    params = urllib.parse.urlencode({
        "order": "desc", "sort": "relevance", "intitle": query, "site": "stackoverflow",
        "pagesize": limit, "filter": "withbody",
    })
    data = _get_json(f"https://api.stackexchange.com/2.3/search?{params}")
    results = []
    for item in (data.get("items") or [])[:limit]:
        title = html_lib.unescape(str(item.get("title") or "")).strip()
        body = _strip_html(str(item.get("body") or ""))[:320]
        url = str(item.get("link") or "").strip()
        if title and body:
            results.append({"title": title, "snippet": body, "url": url, "source": "StackOverflow"})
    return results


def _arxiv(query: str, limit: int = 2) -> list[dict]:
    params = urllib.parse.urlencode({
        "search_query": f"all:{query}", "start": 0, "max_results": limit,
    })
    raw = _get_text(f"https://export.arxiv.org/api/query?{params}", timeout=9.0)
    root = ET.fromstring(raw)
    ns = {"a": "http://www.w3.org/2005/Atom"}
    results = []
    for entry in root.findall("a:entry", ns)[:limit]:
        title = re.sub(r"\s+", " ", (entry.findtext("a:title", "", ns) or "")).strip()
        summary = re.sub(r"\s+", " ", (entry.findtext("a:summary", "", ns) or "")).strip()[:400]
        url = (entry.findtext("a:id", "", ns) or "").strip()
        if title and summary:
            results.append({"title": title, "snippet": summary, "url": url, "source": "arXiv"})
    return results


def _hn_frontpage(limit: int = 5) -> list[dict]:
    """Fetch real current top tech/world stories from Hacker News front page."""
    data = _get_json(f"https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage={limit}")
    results = []
    for h in data.get("hits") or []:
        title = str(h.get("title") or "").strip()
        url = str(h.get("url") or f"https://news.ycombinator.com/item?id={h.get('objectID','')}").strip()
        pts = h.get("points") or 0
        if title:
            results.append({"title": title, "snippet": f"{pts} points on Hacker News front page", "url": url, "source": "HN Frontpage"})
    return results


def _google_news_rss(query: str = "", limit: int = 5) -> list[dict]:
    """Fetch real current headlines from Google News public RSS (zero API key needed)."""
    if query and not re.search(r"^(?:news|headlines?|top news|latest|trending|world news|today)$", query.strip(), re.I):
        url = "https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    else:
        url = "https://news.google.com/rss?hl=en-US&gl=US&ceid=US:en"
    raw = _get_text(url, timeout=8.0, max_bytes=200_000)
    root = ET.fromstring(raw)
    results = []
    for item in root.findall("./channel/item")[:limit]:
        title = html_lib.unescape((item.findtext("title") or "").strip())
        link = (item.findtext("link") or "").strip()
        pub = (item.findtext("pubDate") or "").strip()[:16]
        if title:
            results.append({"title": title, "snippet": f"Published {pub}" if pub else "Top headline", "url": link, "source": "Google News"})
    return results


def top_news(topic: str = "", limit: int = 5) -> str:
    """Return real current headlines (Google News RSS + HN front page)."""
    if not enabled:
        return "Web search is turned OFF."
    if not is_online():
        return "You're offline right now."
    hits = []
    for fn in (lambda: _google_news_rss(topic, limit=limit), lambda: _hn_frontpage(limit=3)):
        try:
            for h in fn():
                if len(hits) < limit:
                    hits.append(h)
        except Exception:
            continue
    if not hits:
        return "Couldn't fetch live headlines right now."
    return "\n".join(f"- {r['title']} [{r['source']}] ({r['url']})" for r in hits[:limit])


def search(query: str, limit: int = 5) -> str:
    """Fast quick search (only when Web toggle is ON and online).

    Prefers Parallel Search MCP (0.71s NotebookCheck/real web quality) when connected,
    falling back to Google CSE / Google News RSS / DDG / Wikipedia / HN.
    """
    if not enabled:
        return "Web search is turned OFF. Flip 'Web: OFF' to ON in the header to allow online lookups."
    q = (query or "").strip()
    if not q:
        return "Empty search query."
    if not is_online():
        return "You're offline right now — web search isn't available."

    # Headline / news queries go straight to live Google News RSS + HN front page
    if re.search(r"\b(?:headline|headlines|news|trending|today'?s|latest|what'?s happening)\b", q, re.I):
        return top_news("" if re.search(r"^(?:latest|top|current|today'?s|world)?\s*(?:headline|headlines|news|trending)s?$", q, re.I) else q, limit=limit)

    # Fast path: Parallel Search MCP (0.71s real web results when not rate-limited;
    # automatically falls through to Google News RSS / DDG / Wiki / HN on HTTP 429!)
    try:
        import mcp_client
        p_alias = next(
            (s["function"]["name"] for s in mcp_client.schemas() if "parallel_search_mcp_web_search" in s["function"]["name"].lower()),
            None,
        )
        if p_alias:
            raw = mcp_client.call_tool(p_alias, {"objective": q, "search_queries": [q]})
            data = json.loads(raw)
            items = (data.get("results") or [])[:limit]
            if items:
                lines = []
                for it in items:
                    title = str(it.get("title") or "").strip()
                    url = str(it.get("url") or "").strip()
                    excerpts = it.get("excerpts") or []
                    snip = str(excerpts[0] if excerpts else it.get("description") or "").replace("\n", " ").strip()[:320]
                    lines.append(f"- {title} [Parallel]: {snip}" + (f" ({url})" if url else ""))
                return "\n".join(lines)
    except Exception:
        pass

    results = []
    try:
        if os.getenv("GOOGLE_API_KEY") and os.getenv("GOOGLE_CSE_ID"):
            results = _google_cse(q, limit=limit)
    except Exception as e:
        return f"Google search error: {e}"

    if not results:
        for fn in (_ddg_instant, _google_news_rss, _wikipedia, _hn_algolia):
            try:
                for h in fn(q, limit=3):
                    if len(results) < limit and h.get("snippet"):
                        results.append(h)
            except Exception:
                continue

    if not results:
        return f"No quick web results found for '{q}'."

    return "\n".join(
        f"- {r['title']} [{r['source']}]: {r['snippet']}" + (f" ({r['url']})" if r.get("url") else "")
        for r in results[:limit]
    )


def _plan_queries(topic: str, model: str, ollama_lock=None) -> list[str]:
    prompt = (
        "Break this research topic into 3 short, distinct search queries (2 to 5 words each) "
        "covering facts, trade-offs, and technical/real-world perspectives. "
        'JSON only: {"queries": ["...", "...", "..."]}'
    )
    try:
        if ollama_lock:
            ollama_lock.acquire()
        try:
            res = llm_backend.chat(
                model=model,
                format="json",
                think=False,
                keep_alive="15m",
                options={"temperature": 0.2, "num_ctx": 2048},
                messages=[{"role": "system", "content": prompt}, {"role": "user", "content": topic}],
            )
        finally:
            if ollama_lock:
                ollama_lock.release()
        qs = json.loads(res["message"]["content"]).get("queries") or []
        cleaned = [str(q).strip() for q in qs if str(q).strip()][:4]
        if cleaned:
            return cleaned
    except Exception:
        pass
    return [topic]


def deep_research(topic: str, model: str, ollama_lock=None, on_progress=None) -> dict:
    """Multi-step local Deep Research report with citations saved to notes/ + RAG."""
    def _note(msg: str):
        if on_progress:
            try:
                on_progress(msg)
            except Exception:
                pass

    if not enabled:
        raise RuntimeError("Web search is OFF. Click 'Web: OFF' -> 'Web: ON' in the header first.")
    topic = (topic or "").strip()
    if not topic:
        raise RuntimeError("Enter a topic in the chat box first.")
    if not is_online():
        raise RuntimeError("You're offline right now — Deep Research needs an internet connection.")

    _note(f"Planning research queries for: {topic}")
    queries = _plan_queries(topic, model, ollama_lock=ollama_lock)
    if topic not in queries:
        queries = [topic] + queries[:3]
    _note("Searching angles: " + " | ".join(queries))

    seen_urls = set()
    sources = []
    use_google = bool(os.getenv("GOOGLE_API_KEY") and os.getenv("GOOGLE_CSE_ID"))
    wants_tech = bool(re.search(r"\b(code|python|blender|gpu|rtx|error|bug|api|shader|linux|windows|ai|llm|model)\b", topic, re.I))

    for q in queries:
        fetchers = ([_google_cse] if use_google else []) + [_wikipedia, _hn_algolia]
        if wants_tech:
            fetchers.extend([_stackexchange, _arxiv])
        for fn in fetchers:
            try:
                hits = fn(q, limit=2)
                for h in hits:
                    u = (h.get("url") or h.get("title") or "").strip()
                    if u and u not in seen_urls and h.get("snippet"):
                        seen_urls.add(u)
                        sources.append(h)
            except Exception:
                continue

    if not sources:
        raise RuntimeError(f"Couldn't gather any online sources for '{topic}'.")

    # Deep-read top 2 Wikipedia articles for richer grounded facts
    sources = sources[:10]
    _note(f"Reading top {min(2, len(sources))} full articles across {len(sources)} sources...")
    read_count = 0
    for s in sources:
        if read_count >= 2:
            break
        if s.get("source") == "Wikipedia":
            try:
                full = _wiki_full_intro(s["title"], max_chars=2200)
                if full:
                    s["snippet"] = full
                    read_count += 1
            except Exception:
                pass

    # Build numbered source digest
    digest = "\n\n".join(
        f"[{i+1}] {s['title']} ({s['source']}) - {s.get('url','')}\n{s['snippet']}"
        for i, s in enumerate(sources)
    )[:7500]

    _note("Synthesizing cited research brief...")
    sys_prompt = (
        "You are a sharp research analyst writing a concise, honest, evidence-backed brief using ONLY the numbered sources provided. "
        "Cite sources inline as [1], [2], etc. Include:\n"
        "- Short direct answer / bottom line\n"
        "- Key findings (3-5 crisp points)\n"
        "- Trade-offs, disagreements, or open gaps (call out what the sources do NOT prove)\n"
        "- Keep it clear, plain, zero fluff, zero invented facts."
    )
    num_ctx = 8192 if llm_backend.is_llamacpp(model) else (4096 if "4b" in model else 3072)
    if ollama_lock:
        ollama_lock.acquire()
    try:
        res = llm_backend.chat(
            model=model,
            think=False,
            keep_alive="15m",
            options={"temperature": 0.35, "num_ctx": num_ctx},
            messages=[
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": f"Topic: {topic}\n\nSources:\n{digest}"},
            ],
        )
    finally:
        if ollama_lock:
            ollama_lock.release()

    report_body = res["message"]["content"].strip()
    refs = "\n".join(
        f"[{i+1}] {s['title']} ({s['source']}) — {s.get('url','')}"
        for i, s in enumerate(sources)
    )
    full_md = f"# Deep Research: {topic}\n\n{report_body}\n\n## Sources\n{refs}\n"

    # Save to notes/ and index in RAG automatically
    os.makedirs(rag.NOTES_DIR, exist_ok=True)
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", topic.lower()).strip("_")[:40] or "topic"
    note_name = f"research_{slug}.md"
    note_path = os.path.join(rag.NOTES_DIR, note_name)
    with open(note_path, "w", encoding="utf-8") as f:
        f.write(full_md)
    rag.index_file(note_path)

    # Extract concise spoken summary (first 2 sentences)
    plain = re.sub(r"[#*_`]+", "", report_body)
    plain = re.sub(r"\[\d+\]", "", plain).strip()
    sents = re.split(r"(?<=[.!?])\s+", plain)
    tldr = " ".join(sents[:2])[:260]

    return {
        "report": full_md,
        "tldr": tldr,
        "sources": len(sources),
        "queries": queries,
        "file": note_name,
        "path": note_path,
    }


def status_label() -> str:
    if os.getenv("GOOGLE_API_KEY") and os.getenv("GOOGLE_CSE_ID"):
        return "Google CSE + Wiki + HN + arXiv"
    return "Wiki + HN + SO + arXiv + DDG"
