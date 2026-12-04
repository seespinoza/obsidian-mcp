"""Simple full-text search over the vault.

Keeps an in-memory cache of note text keyed by mtime/size, refreshed on every search,
so results always reflect what Obsidian Sync has written (no file watcher needed).
Fine for vaults up to several thousand notes.
"""

from __future__ import annotations

import re
import threading
from pathlib import Path, PurePosixPath

from .vault import Vault

_SNIPPET_RADIUS = 90


class SearchIndex:
    def __init__(self, vault: Vault):
        self.vault = vault
        self._cache: dict[str, tuple[float, int, str]] = {}
        self._lock = threading.Lock()

    def _refresh(self, folder: str | None) -> list[tuple[str, str, float]]:
        seen: list[tuple[str, str, float]] = []
        with self._lock:
            for rel, full, st in self.vault.iter_notes(folder):
                cached = self._cache.get(rel)
                if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
                    text = cached[2]
                else:
                    try:
                        text = Path(full).read_text(encoding="utf-8", errors="replace")
                    except FileNotFoundError:
                        continue
                    self._cache[rel] = (st.st_mtime, st.st_size, text)
                seen.append((rel, text, st.st_mtime))
            if not folder:  # full scan: forget deleted notes
                live = {rel for rel, _, _ in seen}
                for rel in list(self._cache):
                    if rel not in live:
                        del self._cache[rel]
        return seen

    def search(self, query: str, folder: str | None = None, limit: int = 20) -> list[dict]:
        terms = [t for t in re.split(r"\s+", query.lower().strip()) if t]
        if not terms:
            return []
        results = []
        for rel, text, mtime in self._refresh(folder):
            title = PurePosixPath(rel).stem.lower()
            haystack = text.lower()
            path_l = rel.lower()
            if not all(t in haystack or t in path_l for t in terms):
                continue
            score = sum(haystack.count(t) for t in terms)
            score += sum(10 for t in terms if t in title)
            results.append((score, mtime, rel, text, haystack))
        results.sort(key=lambda r: (r[0], r[1]), reverse=True)
        out = []
        for score, mtime, rel, text, haystack in results[: max(1, limit)]:
            info = self.vault.note_info(rel, _Stat(mtime, len(text)))
            out.append({**info.as_dict(), "score": score, "snippet": _snippet(text, haystack, terms)})
        return out


class _Stat:
    def __init__(self, mtime: float, size: int):
        self.st_mtime = mtime
        self.st_size = size


def _snippet(text: str, haystack: str, terms: list[str]) -> str:
    pos = min((p for t in terms if (p := haystack.find(t)) >= 0), default=0)
    start = max(0, pos - _SNIPPET_RADIUS)
    end = min(len(text), pos + _SNIPPET_RADIUS)
    snippet = " ".join(text[start:end].split())
    return ("…" if start > 0 else "") + snippet + ("…" if end < len(text) else "")
