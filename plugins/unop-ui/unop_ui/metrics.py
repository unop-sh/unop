"""GET /metrics of unop-daemon and unop-hub, in the text format of Prometheus. No client library is necessary."""

import math
from bisect import bisect_left
from collections.abc import Iterable, Mapping
from typing import NamedTuple

TYPE = "text/plain; version=0.0.4; charset=utf-8"
BUCKETS_MS = (100, 500, 1000, 5000, 15_000, 60_000, 300_000, 1_800_000, 7_200_000, 86_400_000)


class Sample(NamedTuple):
    labels: Mapping[str, str]
    value: float
    suffix: str = ""


class Family(NamedTuple):
    name: str
    type: str  # counter, gauge, or histogram
    help: str
    samples: Iterable[Sample]


class Counter:
    """A number for each group of label values. It only grows while the program runs."""

    def __init__(self, *labels: str) -> None:
        self._labels = labels
        self._values: dict[tuple[str, ...], int] = {}

    def add(self, *key: str, count: int = 1) -> None:
        self._values[key] = self._values.get(key, 0) + count

    def samples(self) -> list[Sample]:
        return [Sample(dict(zip(self._labels, key)), value) for key, value in sorted(self._values.items())]


class Histogram:
    """Milliseconds in BUCKETS_MS."""

    def __init__(self, *labels: str) -> None:
        self._labels = labels
        self._values: dict[tuple[str, ...], tuple[list[int], list[float]]] = {}

    def add(self, *key: str, ms: float) -> None:
        counts, total = self._values.setdefault(key, ([0] * (len(BUCKETS_MS) + 1), [0.0]))
        counts[bisect_left(BUCKETS_MS, ms)] += 1
        total[0] += ms

    def samples(self) -> list[Sample]:
        found = []
        for key, (counts, total) in sorted(self._values.items()):
            labels, count = dict(zip(self._labels, key)), 0
            for limit, number in zip((*map(str, BUCKETS_MS), "+Inf"), counts):
                count += number
                found.append(Sample(labels | {"le": limit}, count, "_bucket"))
            found += [Sample(labels, total[0], "_sum"), Sample(labels, count, "_count")]
        return found


def _text(value: str) -> str:
    # A lone surrogate from a node has no UTF-8 form.
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"').encode(errors="replace").decode()


def _number(value: float) -> str:
    return str(int(value)) if math.isfinite(value) and value == int(value) else repr(float(value))


def render(families: Iterable[Family]) -> str:
    lines = []
    for family in families:
        lines += [f"# HELP {family.name} {family.help}", f"# TYPE {family.name} {family.type}"]
        for labels, value, suffix in family.samples:
            names = ",".join(f'{name}="{_text(text)}"' for name, text in labels.items())
            lines.append(f"{family.name}{suffix}{'{' + names + '}' if names else ''} {_number(value)}")
    return "\n".join(lines) + "\n"
