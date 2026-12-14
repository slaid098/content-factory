"""_Overlay layout: one card at block1_y, the second at block2_y or gap."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from PIL import ImageFont
from tests.unit.generator.helpers import fixture_profile

from content_factory.exceptions.generator import OverlayError
from content_factory.services.generator import overlay as overlay_module
from content_factory.services.generator.overlay import block_boxes, render_card
from content_factory.services.generator.texts import _Overlay, _TextBlock


def _patch_font(monkeypatch) -> None:
    monkeypatch.setattr(
        overlay_module,
        "_load_font",
        lambda path, size: ImageFont.load_default(size=size),
    )


def test_two_blocks_use_profile_positions(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    _patch_font(monkeypatch)
    card = _Overlay(
        blocks=(
            _TextBlock(lines=("Основной текст",)),
            _TextBlock(lines=("напиши мне",)),
        )
    )

    boxes = block_boxes(profile, card)

    assert len(boxes) == 2
    assert abs(boxes[0].top + boxes[0].height / 2 - profile.style.block1_y * profile.height) <= 1
    assert abs(boxes[1].top + boxes[1].height / 2 - 0.78 * profile.height) <= 1
    assert boxes[1].background == (169, 85, 47, 240)


def test_second_block_falls_back_to_gap(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles", block2_y=False)
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("Первый",)), _TextBlock(lines=("Второй",))))

    boxes = block_boxes(profile, card)

    assert profile.style.block2_y is None
    expected = (profile.style.block1_y + profile.style.gap) * profile.height
    assert abs(boxes[1].top + boxes[1].height / 2 - expected) <= 1


def test_second_block_zero_alpha_is_kept(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    profile = replace(profile, style=replace(profile.style, block2_alpha=0))
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("Первый",)), _TextBlock(lines=("Второй",))))

    boxes = block_boxes(profile, card)

    assert boxes[1].background[3] == 0


def test_single_block_is_rendered_as_transparent_card(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("Одна карточка",)),))

    boxes = block_boxes(profile, card)
    image = render_card(profile, card)

    assert len(boxes) == 1
    assert boxes[0].top > 0
    assert image.size == (profile.width, profile.height)
    assert image.mode == "RGBA"
    assert image.getpixel((0, 0))[3] == 0


def test_missing_font_is_reported(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    card = _Overlay(blocks=(_TextBlock(lines=("Текст",)),))
    broken = replace(profile, font=tmp_path / "missing.ttf")

    with pytest.raises(OverlayError, match="шрифт"):
        render_card(broken, card)


def test_mix_writes_card_and_calls_ffmpeg_with_music(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    _patch_font(monkeypatch)
    commands: list[list[str]] = []
    monkeypatch.setattr(overlay_module.media, "run", lambda command: commands.append(command))
    card = _Overlay(blocks=(_TextBlock(lines=("Текст",)),))
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")
    output = tmp_path / "final" / "video.mp4"
    audio = profile.audio_tracks[0]

    overlay_module.mix(profile, card, source, output, audio)

    assert commands
    assert "-stream_loop" in commands[0]
    assert str(audio) in commands[0]
    assert not (output.parent / "video.card.png").exists()


def test_mix_without_music_keeps_the_video_silent(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    _patch_font(monkeypatch)
    commands: list[list[str]] = []
    monkeypatch.setattr(overlay_module.media, "run", lambda command: commands.append(command))
    card = _Overlay(blocks=(_TextBlock(lines=("Текст",)),))
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")

    overlay_module.mix(profile, card, source, tmp_path / "out.mp4", None)

    assert "-an" in commands[0]
    assert "-stream_loop" not in commands[0]


def test_mix_music_replaces_the_source_audio_with_the_track(
    tmp_path: Path,
    monkeypatch,
) -> None:
    commands: list[list[str]] = []

    def run(command: list[str]) -> None:
        commands.append(command)
        target = Path(command[-1])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"final")

    monkeypatch.setattr(overlay_module.media, "run", run)
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")
    audio = tmp_path / "music.mp3"
    audio.write_bytes(b"music")
    output = tmp_path / "final" / "video.mp4"

    overlay_module.mix_music(source, output, audio)

    assert output.read_bytes() == b"final"
    assert "-stream_loop" in commands[0]
    assert str(audio) in commands[0]
    assert "overlay" not in " ".join(commands[0])


def test_mix_music_without_a_track_keeps_the_final_silent(
    tmp_path: Path,
    monkeypatch,
) -> None:
    commands: list[list[str]] = []
    monkeypatch.setattr(overlay_module.media, "run", lambda command: commands.append(command))
    source = tmp_path / "source.mp4"
    source.write_bytes(b"video")

    overlay_module.mix_music(source, tmp_path / "out.mp4", None)

    assert "-an" in commands[0]
    assert "-stream_loop" not in commands[0]


def test_mix_reports_a_broken_card(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    card = _Overlay(blocks=(_TextBlock(lines=("Текст",)),))

    def broken(profile: object, card: object) -> object:
        raise OSError("no space")

    monkeypatch.setattr(overlay_module, "render_card", broken)

    with pytest.raises(OverlayError, match="не удалось подготовить карточку"):
        overlay_module.mix(
            profile,
            card,
            tmp_path / "source.mp4",
            tmp_path / "out.mp4",
            None,
        )


def test_wrap_joins_the_model_lines_into_one_paragraph() -> None:
    font = ImageFont.load_default(size=30)
    limit = int(font.getlength("one two three")) + 1

    lines = overlay_module._wrap(("one two", "three"), font, limit)

    assert lines == ("one two three",)


def test_wrap_splits_long_lines_by_width() -> None:
    font = ImageFont.load_default(size=30)
    limit = int(font.getlength("one two")) + 1

    lines = overlay_module._wrap(("one two three", "single"), font, limit)

    assert lines == ("one two", "three", "single")


def test_wrap_flushes_the_line_before_an_overlong_word() -> None:
    font = ImageFont.load_default(size=30)
    limit = int(font.getlength("one")) + 1

    lines = overlay_module._wrap(("one xxxxxxxxxx",), font, limit)

    assert lines[0] == "one"
    assert len(lines) > 2


def test_colours_are_parsed_and_validated() -> None:
    assert overlay_module._rgb("#A9552F") == (169, 85, 47)
    assert overlay_module._rgb("000000") == (0, 0, 0)
    assert overlay_module._rgba("#FFFFFF", 300) == (255, 255, 255, 255)
    assert overlay_module._rgba("#FFFFFF", -1) == (255, 255, 255, 0)

    with pytest.raises(OverlayError, match="неверный цвет"):
        overlay_module._rgb("#GGGGGG")


def test_footer_is_drawn_under_the_last_card(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(
        tmp_path / "profiles",
        hug_text=True,
        extra={
            "footer_text": "БОЛЬШЕ — В ТЕЛЕГРАМ-КАНАЛЕ",
            "footer_note": "ССЫЛКА — В ПРОФИЛЕ",
            "footer_font": "arialbd.ttf",
            "footer_size": 0.026,
            "footer_gap": 0.014,
        },
    )
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("Первый",)), _TextBlock(lines=("Второй",))))

    boxes = block_boxes(profile, card)
    frame = render_card(profile, card).getbbox()

    assert frame is not None
    gap = int(profile.style.footer_gap * profile.height)
    last_bottom = boxes[-1].top + boxes[-1].height
    assert frame[3] > last_bottom + gap
    assert frame[3] <= int(profile.height * 0.85)


def test_footer_is_off_without_a_text(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles", hug_text=True)
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("Первый",)),))

    boxes = block_boxes(profile, card)
    frame = render_card(profile, card).getbbox()

    assert profile.style.footer_text is None
    assert frame is not None
    assert frame[3] == boxes[-1].top + boxes[-1].height + 1


def test_footer_lifts_the_stack_above_the_safe_area(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(
        tmp_path / "profiles",
        hug_text=True,
        extra={"footer_text": "БОЛЬШЕ — В ТЕЛЕГРАМ-КАНАЛЕ", "block1_y": 0.9},
    )
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("Первый",)),))

    boxes = block_boxes(profile, card)
    frame = render_card(profile, card).getbbox()

    assert frame is not None
    assert frame[1] < boxes[0].top
    assert frame[3] <= int(profile.height * 0.85)


def test_footer_is_skipped_when_the_stack_has_no_room_to_lift(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(
        tmp_path / "profiles",
        hug_text=True,
        extra={"footer_text": "БОЛЬШЕ — В ТЕЛЕГРАМ-КАНАЛЕ", "block1_y": 0.1},
    )
    _patch_font(monkeypatch)
    card = _Overlay(blocks=tuple(_TextBlock(lines=(f"Пункт {index}",)) for index in range(7)))

    boxes = block_boxes(profile, card)
    frame = render_card(profile, card).getbbox()

    assert frame is not None
    assert frame[3] == boxes[-1].top + boxes[-1].height + 1


def test_footer_divides_its_lines_with_the_accent_colour(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(
        tmp_path / "profiles",
        hug_text=True,
        extra={
            "footer_text": "БОЛЬШЕ — В ТЕЛЕГРАМ-КАНАЛЕ",
            "footer_note": "ССЫЛКА — В ПРОФИЛЕ",
            "footer_accent": "#B3122E",
        },
    )
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("Первый",)),))

    image = render_card(profile, card)

    accent = [
        (x, y)
        for y in range(profile.height)
        for x in range(profile.width)
        if image.getpixel((x, y)) == (179, 18, 46, 255)
    ]
    assert accent
    assert len({y for _, y in accent}) == 2


def test_blocks_without_text_are_skipped(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("   ",)),))

    assert block_boxes(profile, card) == ()


def test_hug_text_card_is_as_wide_as_the_text(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    profile = replace(profile, style=replace(profile.style, hug_text=True))
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("Коротко", "Подлиннее строка")),))

    boxes = block_boxes(profile, card)

    font = ImageFont.load_default(size=boxes[0].font_px)
    pad_x = max(10, int(profile.width * 0.028))
    expected = max(int(font.getlength(line)) for line in boxes[0].lines) + 2 * pad_x
    assert boxes[0].width == expected
    assert boxes[0].left == (profile.width - expected) // 2
    assert boxes[0].left + boxes[0].width <= profile.width


def test_hug_text_wraps_at_profile_text_width(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    profile = replace(profile, style=replace(profile.style, hug_text=True, max_text_width=0.25))
    _patch_font(monkeypatch)
    card = _Overlay(
        blocks=(_TextBlock(lines=("one two three four five six seven eight nine ten",)),)
    )

    boxes = block_boxes(profile, card)

    font = ImageFont.load_default(size=boxes[0].font_px)
    limit = int(profile.width * profile.style.max_text_width)
    assert len(boxes[0].lines) > 1
    assert all(font.getlength(line) <= limit for line in boxes[0].lines)


def test_hug_text_breaks_a_word_wider_than_the_text_limit(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    profile = replace(profile, style=replace(profile.style, hug_text=True, max_text_width=0.2))
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("x" * 20,)),))

    boxes = block_boxes(profile, card)

    assert len(boxes[0].lines) > 1
    assert boxes[0].left >= 0
    assert boxes[0].left + boxes[0].width <= profile.width


def test_hug_font_below_twenty_pixels_is_kept(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles", hug_text=True)
    profile = replace(profile, style=replace(profile.style, font_size=0.038))
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("Текст",)),))

    boxes = block_boxes(profile, card)

    assert boxes[0].font_px == 19


def test_hug_font_floor_is_twelve_pixels(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles", hug_text=True)
    profile = replace(profile, style=replace(profile.style, font_size=0.02))
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("Текст",)),))

    boxes = block_boxes(profile, card)

    assert boxes[0].font_px == 12


def test_full_width_profile_keeps_the_twenty_pixel_floor(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    profile = replace(profile, style=replace(profile.style, font_size=0.038))
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("Текст",)),))

    boxes = block_boxes(profile, card)

    assert boxes[0].font_px == 20


def test_full_width_card_keeps_its_geometry(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("Текст",)),))

    boxes = block_boxes(profile, card)

    box = boxes[0]
    pad_x = int(profile.width * 0.04)
    assert box.left == pad_x
    assert box.width == profile.width - 2 * pad_x
    assert box.font_px == 30
    assert box.height == int(30 * 1.28) + 2 * (30 // 3)


def test_hug_text_blocks_stack_with_profile_gap(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles", hug_text=True)
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("Первый",)), _TextBlock(lines=("Второй",))))

    boxes = block_boxes(profile, card)

    gap = int(profile.style.gap * profile.height)
    assert boxes[1].top == boxes[0].top + boxes[0].height + gap


def test_hug_text_ignores_an_empty_first_block(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles", hug_text=True)
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("   ",)), _TextBlock(lines=("Второй",))))

    boxes = block_boxes(profile, card)

    assert len(boxes) == 1
    assert abs(boxes[0].top + boxes[0].height / 2 - profile.style.block1_y * profile.height) <= 1
    assert boxes[0].background == (255, 241, 220, 215)


def test_hug_text_without_text_draws_nothing(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles", hug_text=True)
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("   ",)),))

    assert block_boxes(profile, card) == ()


def test_hug_text_stack_moves_up_to_fit_the_frame(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles", hug_text=True)
    profile = replace(profile, style=replace(profile.style, block1_y=0.95))
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("Первый",)), _TextBlock(lines=("Второй",))))

    boxes = block_boxes(profile, card)

    gap = int(profile.style.gap * profile.height)
    assert boxes[1].top == boxes[0].top + boxes[0].height + gap
    assert boxes[-1].top + boxes[-1].height == profile.height


def test_hug_text_stack_taller_than_the_frame_is_reported(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles", hug_text=True)
    profile = replace(profile, style=replace(profile.style, max_text_width=0.2))
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=(" ".join(["слово"] * 200),)),))

    with pytest.raises(OverlayError, match="не помещается"):
        block_boxes(profile, card)


def test_block_lines_are_joined_into_one_paragraph(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("Первый абзац", "текст")),))

    boxes = block_boxes(profile, card)

    assert boxes[0].lines == ("Первый абзац текст",)


def test_keep_lines_preserves_the_model_breaks(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles")
    profile = replace(profile, style=replace(profile.style, keep_lines=True))
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("Факт сцены", "Панч читателя")),))

    boxes = block_boxes(profile, card)

    assert boxes[0].lines == ("Факт сцены", "Панч читателя")


def test_keep_lines_shrinks_the_font_instead_of_wrapping(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(
        tmp_path / "profiles",
        hug_text=True,
        max_text_width=0.75,
        extra={"size": 0.06},
    )
    profile = replace(profile, style=replace(profile.style, keep_lines=True))
    _patch_font(monkeypatch)
    fact = "Очень длинная строка факта, которая не помещается"
    punch = "Короткий панч"
    card = _Overlay(blocks=(_TextBlock(lines=(fact, punch)),))

    boxes = block_boxes(profile, card)

    assert boxes[0].lines == (fact, punch)
    assert boxes[0].font_px < int(profile.width * profile.style.font_size)


def test_hug_paragraph_has_no_single_word_lines(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles", hug_text=True, max_text_width=0.6)
    _patch_font(monkeypatch)
    words = ["раз", "два", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять", "десять"]
    card = _Overlay(blocks=(_TextBlock(lines=tuple(words)),))

    boxes = block_boxes(profile, card)

    assert len(boxes[0].lines) > 1
    assert all(len(line.split()) > 1 for line in boxes[0].lines)


def test_card_width_is_centred_and_fits_the_frame(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles", extra={"card_width": 0.6})
    _patch_font(monkeypatch)
    card = _Overlay(
        blocks=(
            _TextBlock(lines=("Основной текст",)),
            _TextBlock(lines=("напиши мне",)),
        )
    )

    boxes = block_boxes(profile, card)
    image = render_card(profile, card)

    expected = int(profile.width * 0.6)
    assert len(boxes) == 2
    assert all(box.width == expected for box in boxes)
    assert all(box.left == (profile.width - expected) // 2 for box in boxes)
    assert all(box.left + box.width <= profile.width for box in boxes)
    assert boxes[-1].top + boxes[-1].height <= profile.height
    frame = image.getbbox()
    assert frame is not None
    assert frame[0] == boxes[0].left
    assert frame[2] - frame[0] in (expected, expected + 1)
    assert frame[3] <= profile.height


def test_merge_blocks_draws_one_card_with_a_divider_and_bigger_cta(
    tmp_path: Path, monkeypatch
) -> None:
    profile = fixture_profile(
        tmp_path / "profiles",
        extra={
            "merge_blocks": True,
            "cta_divider": True,
            "cta_scale": 1.5,
            "card_width": 0.7,
        },
    )
    _patch_font(monkeypatch)
    card = _Overlay(
        blocks=(
            _TextBlock(lines=("Первый абзац", "продолжение текста")),
            _TextBlock(lines=("напиши мне",)),
        )
    )

    boxes = block_boxes(profile, card)
    image = render_card(profile, card)

    assert len(boxes) == 1
    box = boxes[0]
    assert box.width == int(profile.width * 0.7)
    assert "напиши мне" not in " ".join(box.lines)
    assert box.cta_lines == ("напиши мне",)
    assert box.font_px == 30
    assert box.cta_font_px == 45
    assert box.cta_line_px == int(30 * 1.5 * 1.28)
    assert box.cta_color == (255, 248, 239)
    assert box.divider is True
    column = box.left + 15
    divider_rows = [
        y for y in range(box.top, box.top + box.height) if image.getpixel((column, y))[3] == 60
    ]
    assert len(divider_rows) == 1


def test_merge_blocks_without_cta_has_no_divider(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(
        tmp_path / "profiles", extra={"merge_blocks": True, "cta_divider": True}
    )
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("Одна карточка",)),))

    boxes = block_boxes(profile, card)

    assert len(boxes) == 1
    assert boxes[0].cta_lines == ()
    assert boxes[0].divider is False


def test_long_cta_wraps_above_the_divider(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(
        tmp_path / "profiles",
        extra={"merge_blocks": True, "cta_divider": True, "card_width": 0.4},
    )
    _patch_font(monkeypatch)
    card = _Overlay(
        blocks=(
            _TextBlock(lines=("Основной текст",)),
            _TextBlock(lines=("напиши мне пожалуйста прямо сейчас",)),
        )
    )

    boxes = block_boxes(profile, card)

    assert len(boxes[0].cta_lines) > 1
    assert boxes[0].divider is True


def test_cta_scale_enlarges_the_separate_second_card(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles", extra={"cta_scale": 1.33})
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("Первый",)), _TextBlock(lines=("Второй",))))

    boxes = block_boxes(profile, card)

    assert boxes[0].font_px == 30
    assert boxes[0].line_px == int(30 * 1.28)
    assert boxes[1].font_px == 39
    assert boxes[1].line_px == int(30 * 1.33 * 1.28)


def test_full_width_text_pad_x_keeps_lines_inside_the_card(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles", extra={"text_pad_x": 0.10})
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=(" ".join(["а"] * 60),)),))

    boxes = block_boxes(profile, card)

    font = ImageFont.load_default(size=boxes[0].font_px)
    assert boxes[0].width == profile.width - 2 * int(profile.width * 0.10)
    assert all(font.getlength(line) <= boxes[0].width for line in boxes[0].lines)


def test_card_width_first_card_taller_than_the_frame_is_reported(
    tmp_path: Path, monkeypatch
) -> None:
    profile = fixture_profile(tmp_path / "profiles", extra={"card_width": 0.2})
    _patch_font(monkeypatch)
    card = _Overlay(
        blocks=(
            _TextBlock(lines=(" ".join(["слово"] * 40),)),
            _TextBlock(lines=("Второй",)),
        )
    )

    with pytest.raises(OverlayError, match="не помещается"):
        block_boxes(profile, card)


def test_card_taller_than_the_frame_is_reported(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles", extra={"card_width": 0.2})
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=(" ".join(["слово"] * 40),)),))

    with pytest.raises(OverlayError, match="не помещается"):
        block_boxes(profile, card)


def test_single_word_block_does_not_crash_a_merged_card(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles", extra={"merge_blocks": True})
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("Слово",)),))

    boxes = block_boxes(profile, card)

    assert len(boxes) == 1
    assert boxes[0].lines == ("Слово",)
    assert boxes[0].cta_lines == ()


def test_merge_blocks_with_only_blank_blocks_draws_nothing(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles", extra={"merge_blocks": True})
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("   ",)), _TextBlock(lines=())))

    assert block_boxes(profile, card) == ()


def test_text_pad_x_narrows_the_wrap_of_a_fixed_card(tmp_path: Path, monkeypatch) -> None:
    profile = fixture_profile(tmp_path / "profiles", extra={"card_width": 0.6, "text_pad_x": 0.10})
    _patch_font(monkeypatch)
    card = _Overlay(blocks=(_TextBlock(lines=("Первый абзац продолжение текста",)),))

    boxes = block_boxes(profile, card)

    font = ImageFont.load_default(size=boxes[0].font_px)
    limit = int(profile.width * 0.6) - 2 * int(profile.width * 0.10)
    assert all(font.getlength(line) <= limit for line in boxes[0].lines)
