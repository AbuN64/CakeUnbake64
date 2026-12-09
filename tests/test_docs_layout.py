"""The layout key `docs` names the folder of the published maps and the README image; a tree with no key keeps docs."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from unbake import config, present, progress


def _use(root: Path, text: str) -> None:
    (root / "config.toml").write_text(text, encoding="utf-8")
    config.use_layout(config.layout_at(root))


@pytest.fixture(autouse=True)
def packaged_layout() -> Iterator[None]:
    yield
    config.use_layout(config.load_resource("repo.toml")["layout"])


def test_docs_key_names_the_folder_of_the_maps_and_the_overview(tmp_path: Path) -> None:
    _use(tmp_path, '[layout]\ndocs = "Docs"\n')
    assert config.docs() == "Docs"
    assert progress.map_path("us") == "Docs/map-us.json"
    assert present.overview_path("us") == "Docs/overview-us.svg"


def test_a_tree_with_no_key_gives_the_paths_it_always_gave(tmp_path: Path) -> None:
    _use(tmp_path, '[layout]\nasm_root = "Asm"\n')
    assert progress.map_path("us") == "docs/map-us.json"
    assert present.overview_path("us") == "docs/overview-us.svg"


def test_the_packaged_default_of_the_docs_key_is_docs() -> None:
    assert config.load_resource("repo.toml")["layout"]["docs"] == "docs"
    assert config.docs() == "docs"


def test_docs_key_must_be_one_folder_name(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text('[layout]\ndocs = "a/b"\n', encoding="utf-8")
    with pytest.raises(Exception):  # noqa: B017  the schema refuses a nested spelling
        config.layout_at(tmp_path)
