"""Overlay packaging: the preview follows the current clips, not old parts."""

from __future__ import annotations

from pathlib import Path

import pytest

from content_factory.services.generator import overlay_archive


def _fake_media(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace ffmpeg with plain text copies of the source."""

    def run(args: list[str]) -> None:
        source = Path(args[args.index("-i") + 1])
        target = Path(args[-1])
        if "concat" in args:
            names = [
                line.removeprefix("file '").removesuffix("'")
                for line in source.read_text(encoding="utf-8").splitlines()
            ]
            content = "|".join((source.parent / name).read_text(encoding="utf-8") for name in names)
        else:
            content = source.read_text(encoding="utf-8")
        target.write_text(content, encoding="utf-8")

    monkeypatch.setattr(overlay_archive.media, "run", run)


def test_preview_is_rebuilt_from_the_current_clips(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_media(monkeypatch)
    first = tmp_path / "a.mp4"
    second = tmp_path / "b.mp4"
    first.write_text("alpha", encoding="utf-8")
    second.write_text("beta", encoding="utf-8")
    directory = tmp_path / "package"
    directory.mkdir()

    overlay_archive._write_preview((first, second), directory)
    assert (directory / "preview.mp4").read_text(encoding="utf-8") == "alpha|beta"

    first.write_text("alpha2", encoding="utf-8")
    overlay_archive._write_preview((first, second), directory)
    assert (directory / "preview.mp4").read_text(encoding="utf-8") == "alpha2|beta"

    overlay_archive._write_preview((second,), directory)

    assert (directory / "preview.mp4").read_text(encoding="utf-8") == "beta"
    parts = sorted(path.name for path in (directory / "preview_parts").iterdir())
    assert parts == ["list.txt", "part_001.mp4"]
