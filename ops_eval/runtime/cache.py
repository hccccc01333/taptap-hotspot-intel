# -*- coding: utf-8 -*-
"""Deterministic TTL/LRU cache for repeated model calls.

Keys are content hashes of (model, prompt, options); no credentials or raw
prompts are persisted.  Expiry uses an injected clock for reproducible tests.
"""
from __future__ import annotations

import time
from collections import OrderedDict
from typing import Any, Callable, Mapping

from ops_eval.store import content_hash

SCHEMA = 'opseval-cache-v0.1'


class TTLCache:
    def __init__(self, *, ttl_seconds: float = 300.0, max_entries: int = 128,
                 now_fn: Callable[[], float] | None = None) -> None:
        if ttl_seconds < 0 or max_entries < 1:
            raise ValueError('ttl_seconds 必须 >=0 且 max_entries >=1')
        self.ttl_seconds = float(ttl_seconds)
        self.max_entries = int(max_entries)
        self.now_fn = now_fn or time.time
        self._items: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self.hits = 0
        self.misses = 0

    def key(self, prompt: str, *, model: str = 'beam-free',
            options: Mapping[str, Any] | None = None) -> str:
        return content_hash({'prompt': prompt, 'model': model, 'options': dict(options or {})})

    def get(self, prompt: str, *, model: str = 'beam-free',
            options: Mapping[str, Any] | None = None) -> Any | None:
        key = self.key(prompt, model=model, options=options)
        if key not in self._items:
            self.misses += 1
            return None
        stored_at, value = self._items[key]
        if self.now_fn() - stored_at > self.ttl_seconds:
            self._items.pop(key, None)
            self.misses += 1
            return None
        self._items.move_to_end(key)
        self.hits += 1
        return value

    def put(self, prompt: str, value: Any, *, model: str = 'beam-free',
            options: Mapping[str, Any] | None = None) -> str:
        key = self.key(prompt, model=model, options=options)
        self._items[key] = (self.now_fn(), value)
        self._items.move_to_end(key)
        while len(self._items) > self.max_entries:
            self._items.popitem(last=False)
        return key

    def stats(self) -> dict[str, Any]:
        return {'schema': SCHEMA, 'hits': self.hits, 'misses': self.misses,
                'size': len(self._items), 'ttl_seconds': self.ttl_seconds,
                'max_entries': self.max_entries}
