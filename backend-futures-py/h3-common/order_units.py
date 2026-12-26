"""Resolve each account once, after its monitor loads backend-futures-py/.env."""
from dataclasses import dataclass
from functools import cache
import os


def _unit(name, *, minimum=1, default='1'):
    raw = os.getenv(name, default).strip()
    if not raw.isascii() or not raw.isdecimal() or int(raw) < minimum:
        raise ValueError(f'{name} 必須是整數且至少為 {minimum}')
    return int(raw)


@dataclass(frozen=True)
class Units:
    h2: int
    h3: int
    l500: int = 0

    def signal_sources(self, h3_path, h2_path):
        return [(path, route) for path, route, size in (
            (h3_path, 'h', self.h3), (h2_path, 'h2', self.h2)) if size]


def _fixed_units(account, *, h2_default):
    return Units(_unit(f'{account}_H2_UNIT', minimum=0, default=h2_default),
                 _unit(f'{account}_H3_UNIT', minimum=0))


@cache
def api_key_units():
    return _fixed_units('API_KEY', h2_default='1')


@cache
def api_key2_units():
    return _fixed_units('API_KEY2', h2_default='0')


@cache
def api_key3_units():
    return Units(_unit('API_KEY3_H2_UNIT'), _unit('API_KEY3_H3_UNIT'),
                 _unit('API_KEY3_L500_UNIT', minimum=0, default='0'))
