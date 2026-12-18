"""Resolve each account once, after its monitor loads backend-futures-py/.env."""
from dataclasses import dataclass
from functools import cache
import os


def _unit(name):
    raw = os.getenv(name, '1').strip()
    if not raw.isascii() or not raw.isdecimal() or int(raw) < 1:
        raise ValueError(f'{name} 必須是正整數')
    return int(raw)


@dataclass(frozen=True)
class Units:
    h2: int
    h3: int


@cache
def api_key_units():
    return Units(_unit('API_KEY_H2_UNIT'), _unit('API_KEY_H3_UNIT'))


@cache
def api_key2_unit():
    return _unit('API_KEY2_H3_UNIT')


@cache
def api_key3_units():
    return Units(_unit('API_KEY3_H2_UNIT'), _unit('API_KEY3_H3_UNIT'))
