from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from unbake import mapfill, report

MAP = """\
.linked_data
                0x80001000       0x8 load address 0x00000004
 .data.first    0x80001000       0x2 first.o
 *fill*         0x80001002       0x3
 .data.second   0x80001005       0x1 second.o
 .data.third    0x80001007       0x1 third.o
.bss            0x80001008       0x8
 *fill*         0x80001008       0x8
"""
IMAGE = b"\0" * 4 + b"AB\0\x7f\0C\0D" + b"\0" * 8


def test_zero_fill_requires_a_loadable_map_record():
    assert mapfill.zero_spans(MAP.splitlines(), IMAGE) == [(6, 7), (8, 9)]


def test_zero_bytes_inside_a_data_object_are_never_fill():
    objects = """\
.linked_data
                0x80001000       0x8 load address 0x00000004
 .data.zeros    0x80001000       0x4 zeros.o
 *fill*         0x80001004       0x4
"""
    image = b"\0" * 4 + b"\0\0\0\0" + b"\0\0\0\0"
    assert mapfill.zero_spans(objects.splitlines(), image) == [(8, 12)]


def credit(start, size, *, exact):
    member = report.Symbol("data", "", "c" if exact else "unowned", start)
    return report.Credit("", member, None, "", "test", 0, size, 0, exact, 0)


def test_linked_data_bar_keeps_rom_bar(tmp_path: Path):
    config = SimpleNamespace(project=SimpleNamespace(name="fixture", root=tmp_path, version=["test"]))
    tree = SimpleNamespace(digest="fixture")
    build = tmp_path / "build/test"
    build.mkdir(parents=True)
    (build / "fixture.z64").write_bytes(IMAGE)
    rows = (credit(4, 3, exact=True), credit(7, 5, exact=False))
    parts = {"rom_size": len(IMAGE), "spans": {"data": [(4, 12)]}}
    account = {
        "rom_size": len(IMAGE),
        "platform_total": 4,
        "blobs_decoded": 0,
        "blobs_identified": 0,
        "linker_fill_total": 8,
        "unknown_total": 0,
    }
    with (
        patch.object(report, "accounts", return_value={"test": account}),
        patch.object(report, "partitions", return_value={"test": parts}),
        patch.object(report, "credits", return_value=rows),
        patch.object(report.configuration, "root", return_value="build"),
    ):
        before = report._versions(config, tree, {"test": {}})["test"]
        (build / "fixture.map").write_text(MAP)
        after = report._versions(config, tree, {"test": {}})["test"]

    assert report._linked_data_line(before, 10).endswith("3 of 8")
    assert report._linked_data_line(after, 10).endswith("2 of 6, linker fill 2 bytes")
    assert after["data_fill"] - after["data_matched_fill"] == 1
    assert report._rom_line("ROM", after, 10) == report._rom_line("ROM", before, 10)
    assert report._linker_fill(after, True) == report._linker_fill(before, True)
    for key in ("code_total", "code_matched", "functions_total", "functions_matched", "data_total"):
        assert after.get(key) == before.get(key), key  # no code byte or function moves, and data keeps its extent
    assert after["data_matched"] - after["data_matched_fill"] == before["data_matched"] - 1  # only the map fill byte left matched
