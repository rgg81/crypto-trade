from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import numpy as np
import pandas as pd
BAR_FIELDS = ('open', 'high', 'low', 'close', 'volume', 'quote_volume', 'trades', 'taker_buy_volume', 'taker_buy_quote_volume')

class TrainingData:

    def __init__(self, root=None):
        self.root = Path(root or os.environ['T14_TRAINING_DATA'])
        manifest = json.loads((self.root / 'manifest.json').read_text())
        if manifest.get('kind') != 'mount' or not manifest.get('cut'):
            raise ValueError('research requires a clipped training mount')
        for name, entry in manifest['files'].items():
            path = self.root / name
            if path.is_symlink() or not path.resolve().is_relative_to(self.root.resolve()):
                raise ValueError('training mount path escapes its root')
            if hashlib.sha256(path.read_bytes()).hexdigest() != entry['sha256']:
                raise ValueError('training mount digest mismatch')
        self.manifest = manifest
        self.symbols = tuple(json.loads((self.root / 'symbols.json').read_text()))
        values = np.load(self.root / 'hours.npy', allow_pickle=False)
        self.hours = pd.to_datetime(values, unit='us', utc=True).as_unit('us')
        if len(self.hours) and self.hours[-1] >= pd.Timestamp(manifest['cut']):
            raise ValueError('training data crosses its access boundary')

    def panel(self, field, *, frequency='1h'):
        if field not in BAR_FIELDS:
            raise ValueError('unknown bar field')
        values = np.load(self.root / 'bars' / (field + '.npy'), allow_pickle=False)
        frame = pd.DataFrame(values, index=self.hours, columns=self.symbols)
        if frequency != '1h':
            aggregation = {'open': 'first', 'high': 'max', 'low': 'min'}.get(field, 'last')
            if 'volume' in field or field == 'trades':
                aggregation = 'sum'
            frame = frame.resample(frequency, label='right', closed='left').agg(aggregation)
        return frame

    def open_interest(self, field):
        raise ValueError('open interest is not available in this edition: the upstream source retains only 30 days of history, so no observation exists for any week of this calendar')

    def notices(self):
        return pd.read_parquet(self.root / 'notices.parquet')

    def funding(self):
        return pd.read_parquet(self.root / 'funding.parquet')

    def membership(self):
        return pd.read_parquet(self.root / 'membership.parquet')

    def coverage(self):
        return dict(start=str(self.hours[0]) if len(self.hours) else None, end_exclusive=self.manifest['cut'], symbols=len(self.symbols), hours=len(self.hours))

    def summary(self):
        close = self.panel('close')
        returns = np.log(close.where(close > 0.0)).diff()
        rolling = returns.rolling(672).std(ddof=1) * np.sqrt(24.0 * 365.0)
        sampled = rolling.iloc[::168].to_numpy(dtype=float).ravel()
        values = sampled[np.isfinite(sampled)]
        block: dict[str, float | int] = {'points': int(values.size)}
        if values.size:
            block.update(p10=float(np.quantile(values, 0.1)), median=float(np.quantile(values, 0.5)), p90=float(np.quantile(values, 0.9)))
        return dict(**self.coverage(), annualized_volatility=block)
