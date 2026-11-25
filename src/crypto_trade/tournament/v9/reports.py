"""Automatic offline reports and joint downside diagnostics, with no strategy selection logic."""

from __future__ import annotations

import html
import json
from pathlib import Path

import pandas as pd


def write_report(report, destination):
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    body = html.escape(json.dumps(report, indent=2, allow_nan=False))
    destination.write_text(
        '<!doctype html><meta charset="utf-8"><title>V9 evaluation</title>'
        "<style>body{max-width:1000px;margin:2rem auto;font:15px system-ui}"
        "pre{white-space:pre-wrap;background:#f3f5f7;padding:1rem}</style>"
        "<h1>V9 evaluation</h1><pre>" + body + "</pre>"
    )
    destination.chmod(0o600)
    return destination


def joint_downside(streams):
    frame = pd.DataFrame(streams).dropna()
    pairs = []
    for i, left in enumerate(frame):
        for right in frame.columns[i + 1 :]:
            a, b = frame[left], frame[right]
            threshold = a.quantile(0.05)
            stress = a <= threshold
            correlation = a.corr(b)
            pairs.append(
                dict(
                    left=left,
                    right=right,
                    correlation=None if pd.isna(correlation) else float(correlation),
                    joint_negative_fraction=float(((a < 0) & (b < 0)).mean()),
                    right_mean_in_left_tail=float(b[stress].mean()) if stress.any() else None,
                    diagnostic_only=True,
                )
            )
    return dict(days=len(frame), pairs=pairs)
