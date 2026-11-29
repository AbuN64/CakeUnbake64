"""Zero bytes backed by explicit GNU linker map fill records."""

import re
from collections.abc import Iterable

from unbake import blobs

_SECTION = re.compile(r"^\.\S+(?:\s+(.*))?$")
_LOAD = re.compile(r"\s*(0x[\da-f]+)\s+(0x[\da-f]+)\s+load address (0x[\da-f]+)\s*", re.I)
_FILL = re.compile(r"^\s+\*fill\*\s+(0x[\da-f]+)\s+(0x[\da-f]+)(?:\s|$)", re.I)
_ZERO = re.compile(rb"\x00+")


def records(lines: Iterable[str]) -> Iterable[tuple[int, int, int]]:
    """Yield ROM start, end and map line for fill inside loadable output sections."""
    load = None
    wrapped = False
    for number, line in enumerate(lines, 1):
        if section := _SECTION.fullmatch(line.rstrip("\n")):
            load = _LOAD.fullmatch(section[1] or "")
            wrapped = section[1] is None
            continue
        if wrapped:
            load = _LOAD.fullmatch(line)
            wrapped = False
        if load and (fill := _FILL.match(line)):
            vma, size, lma = (int(value, 16) for value in load.groups())
            start, count = (int(value, 16) for value in fill.groups())
            if count and vma <= start < start + count <= vma + size:
                yield start - vma + lma, start - vma + lma + count, number


def zero_spans(lines: Iterable[str], image: bytes) -> blobs.Spans:
    return blobs.merge(
        (match.start(), match.end())
        for start, end, _ in records(lines)
        for match in _ZERO.finditer(image, start, end)
    )


def data_fill(fill: blobs.Spans, data: blobs.Spans, exact: blobs.Spans) -> tuple[int, int]:
    """Return all proven fill in linked data and the portion credited as exact."""
    linked = blobs.subtract(fill, blobs.subtract(fill, data))
    return blobs.length(linked), blobs.length(linked) - blobs.length(blobs.subtract(linked, exact))
