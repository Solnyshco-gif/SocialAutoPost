"""Regression tests for stale videos and interrupted X image conversion."""
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

import video_media
import x_autopost


def test_stale_prepared_video_is_rejected(tmp_path):
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"new source")
    prepared = video_media.sidecar(source)
    prepared.write_bytes(b"old prepared video")
    source_time = source.stat().st_mtime_ns
    os.utime(prepared, ns=(source_time - 2_000_000_000, source_time - 2_000_000_000))
    with pytest.raises(video_media.VideoValidationError, match="устарел"):
        video_media.upload_path(source)


def test_empty_prepared_video_is_rejected(tmp_path):
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"source")
    prepared = video_media.sidecar(source)
    prepared.touch()
    with pytest.raises(video_media.VideoValidationError, match="пуст"):
        video_media.upload_path(source)


def test_fresh_prepared_video_is_used(tmp_path):
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"source")
    assert video_media.upload_path(source) == source
    prepared = video_media.sidecar(source)
    prepared.write_bytes(b"prepared")
    source_time = source.stat().st_mtime_ns
    os.utime(prepared, ns=(source_time + 2_000_000_000, source_time + 2_000_000_000))
    assert video_media.upload_path(source) == prepared


def test_x_image_failure_leaves_no_partial_file(tmp_path):
    source = tmp_path / "source.png"
    Image.new("RGB", (20, 20), "red").save(source)
    target = source.with_name(source.name + ".x-prepared.jpg")
    with patch.object(Image.Image, "save", side_effect=OSError("disk write failure")):
        with pytest.raises(x_autopost.XError, match="Не удалось"):
            x_autopost.image_jpg(source)
    assert not target.exists()
    assert not list(tmp_path.glob(".x-image-*"))


def test_x_image_failure_preserves_previous_valid_conversion(tmp_path):
    source = tmp_path / "source.png"
    Image.new("RGB", (20, 20), "red").save(source)
    target = x_autopost.image_jpg(source)
    before = target.read_bytes()
    with patch.object(Image.Image, "save", side_effect=OSError("disk write failure")):
        with pytest.raises(x_autopost.XError):
            x_autopost.image_jpg(source)
    assert target.read_bytes() == before
    assert not list(tmp_path.glob(".x-image-*"))
