"""多帧动图 compose 静态预览测试：抽帧网格 / 确定性输出 / 单帧防护 / 像素缩限。"""

from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from src.A_memorix.core.image.asset_store import ImageAssetStore


def _make_gif(frames: int, size: tuple[int, int] = (8, 8)) -> bytes:
    images = []
    for index in range(frames):
        frame = Image.new("RGB", size, (index * 60 % 256, 100, 150))
        images.append(frame.convert("P", palette=Image.ADAPTIVE))
    buffer = BytesIO()
    images[0].save(buffer, format="GIF", save_all=True, append_images=images[1:], loop=0)
    return buffer.getvalue()


def test_compose_merges_frames_into_single_jpeg_grid(tmp_path: Path) -> None:
    store = ImageAssetStore(tmp_path / "assets", max_bytes=1024 * 1024, max_pixels=1_000_000)
    payload, inspected = store.compose_static_preview(_make_gif(4))
    assert inspected.frame_count == 1
    assert inspected.mime_type == "image/jpeg"
    # 4 帧 → 2x2 网格，每帧保持原尺寸
    assert (inspected.width, inspected.height) == (16, 16)
    with Image.open(BytesIO(payload)) as composed:
        assert composed.format == "JPEG"
        assert composed.size == (16, 16)


def test_compose_is_deterministic_for_content_addressing(tmp_path: Path) -> None:
    store = ImageAssetStore(tmp_path / "assets", max_bytes=1024 * 1024, max_pixels=1_000_000)
    gif = _make_gif(5)
    first_payload, first = store.compose_static_preview(gif)
    second_payload, second = store.compose_static_preview(gif)
    assert first_payload == second_payload
    assert ImageAssetStore.content_hash(first_payload) == ImageAssetStore.content_hash(second_payload)
    assert (first.width, first.height) == (second.width, second.height)


def test_compose_rejects_single_frame_input(tmp_path: Path) -> None:
    store = ImageAssetStore(tmp_path / "assets", max_bytes=1024 * 1024, max_pixels=1_000_000)
    with pytest.raises(ValueError, match="仅用于多帧输入"):
        store.compose_static_preview(_make_gif(1))


def test_compose_shrinks_grid_within_pixel_budget(tmp_path: Path) -> None:
    # 每帧 8x8，4 帧 256 像素超过 64 像素预算 → 网格整体缩小
    store = ImageAssetStore(tmp_path / "assets", max_bytes=1024 * 1024, max_pixels=64)
    payload, inspected = store.compose_static_preview(_make_gif(4))
    assert inspected.width * inspected.height <= 64
    assert inspected.frame_count == 1


def test_non_gif_multi_frame_webp_also_composed(tmp_path: Path) -> None:
    frames = [Image.new("RGB", (8, 8), (index * 80 % 256, 20, 40)) for index in range(3)]
    buffer = BytesIO()
    frames[0].save(buffer, format="WEBP", save_all=True, append_images=frames[1:], loop=0)
    store = ImageAssetStore(tmp_path / "assets", max_bytes=1024 * 1024, max_pixels=1_000_000)
    _, inspected = store.compose_static_preview(buffer.getvalue())
    assert inspected.frame_count == 1
    assert inspected.mime_type == "image/jpeg"
