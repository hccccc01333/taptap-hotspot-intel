#!/usr/bin/env python3
"""Recheck a frozen V4 candidate with preregistered offline rules (no network/model).

Reads a candidate matrix and its SHA-256 registry from a frozen evaluation
record, re-hashes every bound file, checks the unseen-holdout disjointness, and
writes a learning-layer version record only when ``--out`` is supplied.  This
script never publishes a delivery and never edits the V3 production default.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json  # noqa: E402
from context.strategy_learning import (  # noqa: E402
    DEFAULT_CANDIDATE, DEV_MANIFEST, HOLDOUT_MANIFEST, SCHEMA, load_json, recheck,
)

DEFAULT_RECORD = ('docs_local/evaluations/v4-system-evaluation-20261126/'
                  'system-evaluation.json')
DEFAULT_ANCHOR = ('docs_local/evaluations/v4-system-evaluation-20261126/'
                  'human-review-handoff.json')


def resolve(root: Path, value: str | Path) -> Path:
    path = Path(value)
    return path if path.is_absolute() else root / path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT,
                        help='workspace root holding the relative source paths')
    parser.add_argument('--evaluation-record', type=Path, default=Path(DEFAULT_RECORD))
    parser.add_argument('--candidate', default=DEFAULT_CANDIDATE)
    parser.add_argument('--dev-manifest', type=Path, default=Path(DEV_MANIFEST))
    parser.add_argument('--holdout-manifest', type=Path, default=Path(HOLDOUT_MANIFEST))
    parser.add_argument('--anchor', type=Path, default=Path(DEFAULT_ANCHOR),
                        help='cross-file digest anchor; pass empty string to skip')
    parser.add_argument('--out', type=Path,
                        help='optional output directory; no file is written without it')
    args = parser.parse_args(argv)

    root = Path(args.root)
    record_path = resolve(root, args.evaluation_record)
    record = load_json(record_path)
    anchor = str(args.anchor) if str(args.anchor) else None
    report = recheck(
        record, root,
        candidate=args.candidate,
        dev_manifest=str(args.dev_manifest),
        holdout_manifest=str(args.holdout_manifest),
        anchor=anchor,
        record_path=str(record_path.relative_to(root))
        if record_path.is_relative_to(root) else str(record_path),
    )

    if args.out is not None:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        atomic_write_json(out / 'strategy-recheck.json', report)
        atomic_write_json(out / 'strategy-version.json', report['version_record'])

    print(json.dumps({
        'schema': SCHEMA,
        'candidate': report['candidate'],
        'decision': report['decision'],
        'version_id': report['version_record']['version_id'],
        'failed_gates': report['decision_reasons'],
        'sources_verified': report['source_binding']['verified'],
        'sources_checked': report['source_binding']['checked'],
        'production_default': report['compliance_boundary']['production_default'],
        'publication_performed': report['compliance_boundary']['publication_performed'],
        'production_config_modified': report['compliance_boundary']['production_config_modified'],
    }, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
