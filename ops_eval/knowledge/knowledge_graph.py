# -*- coding: utf-8 -*-
"""Deterministic in-memory knowledge graph.

Links records, rules and historical cases through their shared explicit entity
ids (record_id / rule_id / case_id / event_id / source_url / kb).  No graph
database, no distributed infrastructure, no fuzzy or model-based inference.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any

from ops_eval.schemas import BusinessRule, KnowledgeRecord

from .case_library import HistoricalCase
from .utils import entity_tokens


@dataclass(frozen=True)
class GraphNode:
    node_id: str
    kind: str
    tokens: frozenset[str]
    payload: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            'node_id': self.node_id,
            'kind': self.kind,
            'tokens': sorted(self.tokens),
            'payload': dict(self.payload),
        }


class KnowledgeGraph:
    def __init__(self) -> None:
        self._nodes: dict[str, GraphNode] = {}
        self._edges: set[tuple[str, str]] = set()

    # ------------------------------------------------------------------ build
    def _add(self, kind: str, obj: Any) -> str:
        data = obj.as_dict()
        id_field = {'record': 'record_id', 'rule': 'rule_id', 'case': 'case_id'}[kind]
        node_id = f'{kind}:{data[id_field]}'
        self._nodes[node_id] = GraphNode(
            node_id=node_id,
            kind=kind,
            tokens=entity_tokens(obj),
            payload=data,
        )
        # New/updated node invalidates previously computed edges.
        self._edges.clear()
        return node_id

    def add_record(self, record: KnowledgeRecord) -> str:
        return self._add('record', record)

    def add_rule(self, rule: BusinessRule) -> str:
        return self._add('rule', rule)

    def add_case(self, case: HistoricalCase) -> str:
        return self._add('case', case)

    def link_by_entities(self) -> tuple[tuple[str, str], ...]:
        """Connect nodes that share at least one explicit entity token."""
        by_token: dict[str, list[str]] = {}
        for node in self._nodes.values():
            for token in node.tokens:
                by_token.setdefault(token, []).append(node.node_id)
        for node_ids in by_token.values():
            ordered = sorted(set(node_ids))
            for i, left in enumerate(ordered):
                for right in ordered[i + 1:]:
                    self._edges.add((left, right))
        return self.edges()

    # ----------------------------------------------------------------- query
    @property
    def nodes(self) -> dict[str, GraphNode]:
        return dict(self._nodes)

    def edges(self) -> tuple[tuple[str, str], ...]:
        return tuple(sorted(self._edges))

    def neighbors(self, node_id: str, *, kind: str | None = None) -> list[str]:
        found: set[str] = set()
        for left, right in self._edges:
            if left == node_id:
                found.add(right)
            elif right == node_id:
                found.add(left)
        if kind:
            found = {n for n in found if self._nodes[n].kind == kind}
        return sorted(found)

    def related(self, entity_token: str) -> list[str]:
        """All nodes carrying a given entity token, deterministically ordered."""
        return sorted(
            node.node_id for node in self._nodes.values()
            if entity_token in node.tokens
        )

    def path(self, start: str, end: str) -> list[str] | None:
        """Shortest undirected path; ties broken by lexical node id."""
        if start not in self._nodes or end not in self._nodes:
            return None
        if start == end:
            return [start]
        adjacency: dict[str, list[str]] = {node_id: [] for node_id in self._nodes}
        for left, right in self._edges:
            adjacency[left].append(right)
            adjacency[right].append(left)
        visited = {start}
        queue: deque[list[str]] = deque([[start]])
        while queue:
            current_path = queue.popleft()
            for neighbor in sorted(adjacency[current_path[-1]]):
                if neighbor in visited:
                    continue
                candidate = current_path + [neighbor]
                if neighbor == end:
                    return candidate
                visited.add(neighbor)
                queue.append(candidate)
        return None

    def entities(self) -> list[str]:
        tokens: set[str] = set()
        for node in self._nodes.values():
            tokens.update(node.tokens)
        return sorted(tokens)

    def to_dict(self) -> dict[str, Any]:
        return {
            'nodes': [self._nodes[n].as_dict() for n in sorted(self._nodes)],
            'edges': [{'from': a, 'to': b} for a, b in self.edges()],
        }
