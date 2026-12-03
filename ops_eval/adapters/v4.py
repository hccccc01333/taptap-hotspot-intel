# -*- coding: utf-8 -*-
"""Read-only V4 delivery adapter (spec §15).

Reads ``data/v4/deliveries/index.json`` (or the public export under
``spatial/public/v4-deliveries``) and turns each delivery into frozen
``Artifact`` snapshots.  Production files are never modified; every source
file hash is available for replay.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from ops_eval.schemas import Artifact
from ops_eval.store import content_hash

WORKSPACE = Path(__file__).resolve().parents[2]
DATA_INDEX = WORKSPACE / 'data' / 'v4' / 'deliveries' / 'index.json'
PUBLIC_INDEX = WORKSPACE / 'spatial' / 'public' / 'v4-deliveries' / 'index.json'
SECTIONS = {
    'intelligence': 'intelligence',
    'material': 'material',
    'idea': 'growth_creative',
}


def discover_index(root: str | Path | None = None) -> Path:
    """Prefer the production index; fall back to the public export."""
    if root is not None:
        base = Path(root)
        candidates = [base / 'data' / 'v4' / 'deliveries' / 'index.json',
                      base / 'spatial' / 'public' / 'v4-deliveries' / 'index.json',
                      base / 'index.json']
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        raise FileNotFoundError(f'未找到 V4 delivery index: {base}')
    if DATA_INDEX.is_file():
        return DATA_INDEX
    if PUBLIC_INDEX.is_file():
        return PUBLIC_INDEX
    raise FileNotFoundError('未找到 V4 delivery index（data 或 spatial/public）')


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(65536), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_inside(base: Path, relative: str) -> Path:
    if '..' in Path(relative).parts:
        raise ValueError(f'拒绝越界读取 delivery 文件: {relative!r}')
    candidate = (base / relative).resolve()
    if base.resolve() not in candidate.parents and candidate != base.resolve():
        raise ValueError(f'拒绝越界读取 delivery 文件: {relative!r}')
    if not candidate.is_file():
        raise FileNotFoundError(f'delivery 文件不存在: {candidate}')
    return candidate


class V4Adapter:
    """Read-only snapshot builder for V4 deliveries."""

    def __init__(self, index_path: str | Path | None = None) -> None:
        self.index_path = Path(index_path) if index_path else discover_index()
        if not self.index_path.is_file():
            raise FileNotFoundError(f'V4 index 不存在: {self.index_path}')
        self.base_dir = self.index_path.resolve().parent

    def index(self) -> dict[str, Any]:
        with self.index_path.open('r', encoding='utf-8') as handle:
            return json.load(handle)

    def delivery(self, relative: str) -> dict[str, Any]:
        path = _resolve_inside(self.base_dir, relative)
        with path.open('r', encoding='utf-8') as handle:
            return json.load(handle)

    def entries(self) -> list[dict[str, Any]]:
        index = self.index()
        return [dict(entry) for entry in index.get('deliveries') or []]

    def source_hashes(self) -> dict[str, str]:
        """Hash every source file (proof the adapter never changes them)."""
        hashes = {str(self.index_path.relative_to(self.base_dir)): _sha256_file(self.index_path)}
        for entry in self.entries():
            for field in ('delivery', 'preview'):
                relative = entry.get(field)
                if not relative:
                    continue
                try:
                    path = _resolve_inside(self.base_dir, str(relative))
                except (ValueError, FileNotFoundError):
                    continue
                hashes[str(relative)] = _sha256_file(path)
        return hashes

    def fingerprint(self) -> str:
        return content_hash({'index': str(self.index_path.name),
                             'hashes': self.source_hashes()})

    def snapshot(self, *, include_full_pack: bool = True) -> list[Artifact]:
        artifacts: list[Artifact] = []
        for entry in self.entries():
            relative = str(entry.get('delivery') or '')
            if not relative:
                continue
            delivery = self.delivery(relative)
            source_sha = _sha256_file(_resolve_inside(self.base_dir, relative))
            event = delivery.get('event') or {}
            event_id = str(entry.get('event_id') or event.get('event_id') or '')
            generator = str((delivery.get('creative_generation') or {}).get('model') or
                            (delivery.get('growth_creative') or {}).get('model') or '')
            metadata = {
                'status': delivery.get('status') or entry.get('status'),
                'review_status': entry.get('review_status'),
                'review_risks': list(entry.get('review_risks') or []),
                'published_at': entry.get('published_at') or event.get('published_at'),
                'source_path': str(Path(relative).as_posix()),
                'source_url': event.get('url') or (delivery.get('evidence') or {}).get('source_url'),
                'checks': delivery.get('checks') or {},
                'evidence': delivery.get('evidence') or {},
                'adapter': 'v4',
                'index_fingerprint': content_hash(entry),
            }
            for artifact_type, section_key in SECTIONS.items():
                section = delivery.get(section_key)
                if not section:
                    continue
                content = json.dumps(section, ensure_ascii=False, sort_keys=True, default=str)
                digest = content_hash({'event_id': event_id, 'type': artifact_type,
                                       'content': content, 'source': source_sha})[:12]
                artifacts.append(Artifact(
                    artifact_id=f'v4:{event_id}:{artifact_type}:{digest}',
                    event_id=event_id, content=content, artifact_type=artifact_type,
                    generator_model=generator,
                    source_sha256=source_sha, metadata=dict(metadata)))
            if include_full_pack:
                summary = {'title': event.get('title') or entry.get('title'),
                           'status': metadata['status'],
                           'review_risks': metadata['review_risks'],
                           'checks': metadata['checks']}
                content = json.dumps(summary, ensure_ascii=False, sort_keys=True, default=str)
                digest = content_hash({'event_id': event_id, 'content': content,
                                       'source': source_sha})[:12]
                artifacts.append(Artifact(
                    artifact_id=f'v4:{event_id}:full_pack:{digest}', event_id=event_id,
                    content=content, artifact_type='full_pack', generator_model=generator,
                    source_sha256=source_sha, metadata=dict(metadata)))
        return artifacts
