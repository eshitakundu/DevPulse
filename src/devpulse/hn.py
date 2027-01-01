"""Retrieve developer discussion about a tool from Hacker News (Algolia API, no key).

A title naming the tool is not enough: "go viral" names Go. Retrieval is two-step:
find discussed stories whose title has the tool as a whole word, then read their
comments and keep the threads where people name the tool and talk about software.
"""
from __future__ import annotations

import asyncio
import html
import re

import httpx

from .models import Comment

API = "https://hn.algolia.com/api/v1/search"
TAG = re.compile(r"<[^>]+>")
SOFTWARE = re.compile(
    r"\b(programming|programmers?|compilers?|codebases?|monorepos?|librar(?:y|ies)|frameworks?|refactor\w*"
    r"|runtimes?|npm|apis?|typescript|javascript|python|java|golang|syntax|github|debug\w*|unit tests?"
    r"|linters?|backend|frontend|sdk|repos?|source code|type system|garbage collect\w*"
    r"|dependenc(?:y|ies)|database|sql|docker|kubernetes|ide|plugins?|config)\b", re.I)
CANDIDATES = 10       # threads to read per search
MIN_THREAD = 10       # story comments; smaller threads make the shares below noise
# Measured on 19 tool names: off-topic threads mostly score under 0.06 on software talk,
# real ones mostly over 0.15.
MIN_SHARE = 0.10


def clean(raw: str) -> str:
    text = TAG.sub(" ", raw.replace("<p>", "\n"))
    return re.sub(r"[ \t]+", " ", html.unescape(text)).strip()


def names_tool(title: str, tool: str) -> bool:
    return re.search(rf"(?<![\w.]){re.escape(tool)}(?![\w+#])", title, re.I) is not None


def relevance(texts: list[str], tool: str) -> float:
    """How much a thread is about the tool as software; 0 means it isn't."""
    if not texts:
        return 0
    # The title already has the full name; comments shorten it ("Copilot", "Rails").
    named = sum(any(names_tool(t, word) for word in tool.split()) for t in texts) / len(texts)
    software = sum(bool(SOFTWARE.search(t)) for t in texts) / len(texts)
    return named * software if min(named, software) >= MIN_SHARE else 0


class HackerNews:
    def __init__(self, client: httpx.AsyncClient | None = None):
        self.client = client or httpx.AsyncClient(timeout=20)

    async def _search(self, **params) -> list[dict]:
        response = await self.client.get(API, params=params)
        response.raise_for_status()
        try:
            hits = response.json()["hits"]
        except (ValueError, KeyError, TypeError):
            hits = None
        if not isinstance(hits, list) or not all(isinstance(hit, dict) and "objectID" in hit for hit in hits):
            raise httpx.DecodingError("unexpected reply from Hacker News")
        return hits

    async def _candidates(self, query: str, tool: str) -> list[dict]:
        found = await self._search(query=query, tags="story", hitsPerPage=100,
                                   restrictSearchableAttributes="title", typoTolerance="false")
        relevant = [s for s in found if names_tool(s.get("title") or "", tool)
                    and (s.get("num_comments") or 0) >= MIN_THREAD]
        return sorted(relevant, key=lambda s: s["num_comments"], reverse=True)[:CANDIDATES]

    async def _thread(self, story: dict) -> list[tuple[dict, str, str]]:
        hits = await self._search(tags=f"comment,story_{story['objectID']}", hitsPerPage=100)
        texts = [(hit, clean(hit.get("comment_text") or ""), story["title"]) for hit in hits]
        return [item for item in texts if 60 <= len(item[1]) <= 1500]

    async def comments(self, tool: str, stories: int = 3, max_comments: int = 40) -> tuple[list[str], list[Comment]]:
        ranked: dict[str, tuple[float, list]] = {}
        # Names that are also everyday words (Go, C, Spring) need the narrower searches.
        for query in (tool, f"{tool} programming", f"{tool} framework"):
            new = [s for s in await self._candidates(query, tool) if s["objectID"] not in ranked]
            results = await asyncio.gather(*(self._thread(s) for s in new), return_exceptions=True)
            failed = [r for r in results if isinstance(r, BaseException)]
            if failed and len(failed) == len(results):
                raise failed[0]
            for story, thread in zip(new, results):
                if not isinstance(thread, BaseException):
                    ranked[story["objectID"]] = (relevance([text for _, text, _ in thread], tool), thread)
            if sum(score > 0 for score, _ in ranked.values()) >= stories:
                break
        best = sorted(ranked.values(), key=lambda pair: pair[0], reverse=True)
        chosen = [thread for score, thread in best if score > 0][:stories]
        titles = [thread[0][2] for thread in chosen]
        collected = [item for thread in chosen for item in thread]
        # Prefer comments that name the tool, then longer ones (more substance).
        collected.sort(key=lambda item: (not names_tool(item[1], tool), -len(item[1])))
        comments = [
            Comment(ref=f"C{i + 1}", hn_id=hit["objectID"], author=hit.get("author") or "unknown",
                    text=text, story_title=title, created_at=(hit.get("created_at") or "")[:10])
            for i, (hit, text, title) in enumerate(collected[:max_comments])
        ]
        return titles, comments
