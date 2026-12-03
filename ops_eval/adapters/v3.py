# -*- coding: utf-8 -*-
"""Read-only V3 delivery adapter (spec §15).

V3 pilot artifacts use a different envelope (assessments / creatives) from V4.
This adapter normalises both into the frozen ``Artifact`` contract without
modifying the source file.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from ops_eval.schemas import Artifact
from ops_eval.store import content_hash

WORKSPACE = Path(__file__).resolve().parents[2]
DEFAULT_SOURCE = WORKSPACE / '.toolchain' / 'v3-assisted-delivery.json'


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(65536), b''):
            digest.update(chunk)
    return digest.hexdigest()


class V3Adapter:
    def __init__(self, source_path: str | Path | None = None) -> None:
        self.source_path = Path(source_path) if source_path else DEFAULT_SOURCE
        if not self.source_path.is_file():
            raise FileNotFoundError(f'V3 delivery 文件不存在: {self.source_path}')

    def document(self) -> dict[str, Any]:
        with self.source_path.open('r', encoding='utf-8') as handle:
            payload = json.load(handle)
        return payload if isinstance(payload, dict) else {'assessments': payload}

    def records(self) -> list[dict[str, Any]]:
        document = self.document()
        records = document.get('assessments') or document.get('deliveries') or []
        return [dict(item) for item in records if isinstance(item, dict)]

    def source_hash(self) -> str:
        return _sha256_file(self.source_path)

    def fingerprint(self) -> str:
        return content_hash({'path': str(self.source_path.name), 'sha256': self.source_hash()})

    def snapshot(self) -> list[Artifact]:
        artifacts: list[Artifact] = []
        source_sha = self.source_hash()
        for record in self.records():
            event_id = str(record.get('topic_id') or record.get('event_id') or 'v3-unknown')
            model = str(record.get('model') or record.get('generator') or 'v3-unspecified')
            common = {
                'event_id': event_id, 'generator_model': model,
                'source_sha256': source_sha,
                'metadata': {
                    'adapter': 'v3', 'source_path': str(self.source_path.name),
                    'topic_fingerprint': record.get('topic_fingerprint'),
                    'verdict': record.get('verdict'),
                    'evidence_ids': list(record.get('evidence_ids') or []),
                    'rights_status': 'provenance_only_unverified',
                },
            }
            intelligence = {
                'summary': record.get('summary'), 'facts': record.get('facts') or [],
                'inferences': record.get('inferences') or [],
                'unknowns': record.get('unknowns') or [],
                'taptap_fit': record.get('taptap_fit') or {},
            }
            digest = content_hash(intelligence)[:12]
            artifacts.append(Artifact(
                artifact_id=f'v3:{event_id}:intelligence:{digest}',
                content=json.dumps(intelligence, ensure_ascii=False, sort_keys=True, default=str),
                artifact_type='intelligence', **common))
            opportunity = record.get('opportunity')
            if opportunity:
                digest = content_hash(opportunity)[:12]
                artifacts.append(Artifact(
                    artifact_id=f'v3:{event_id}:idea:{digest}',
                    content=json.dumps(opportunity, ensure_ascii=False, sort_keys=True,
                                       default=str),
                    artifact_type='idea', **common))
            for index, creative in enumerate(record.get('creatives') or []):
                digest = content_hash(creative)[:12]
                artifact_meta = dict(common['metadata'])
                for key in ('placement', 'risks', 'measurement', 'rights_status'):
                    if key in creative:
                        artifact_meta[key] = creative[key]
                artifacts.append(Artifact(
                    artifact_id=f'v3:{event_id}:material:{index}:{digest}',
                    event_id=event_id,
                    content=json.dumps(creative, ensure_ascii=False, sort_keys=True,
                                       default=str),
                    artifact_type='material', generator_model=model,
                    source_sha256=source_sha, metadata=artifact_meta))
        return artifacts
