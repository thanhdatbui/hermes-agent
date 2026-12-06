import importlib.util
from pathlib import Path
from unittest.mock import patch


def _load_winrt_ocr_module():
    mod_path = Path(r"D:\Taadaa\Hermes\skills\productivity\windows-native-ocr\scripts\winrt_ocr.py")
    spec = importlib.util.spec_from_file_location("hermes_winrt_ocr", mod_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_run_ocr_uses_tesseract_primary_and_formats_boxes(tmp_path):
    # Step 1: Verify Tesseract primary path with --boxes output formatting
    img = tmp_path / "sample.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    mod = _load_winrt_ocr_module()

    with patch("automation_core.ocr.tesseract_ocr_boxes", return_value=[("Đăng nhập", (10, 20, 110, 60))]):
        out_plain = mod.run_ocr(str(img), with_boxes=False)
        out_boxes = mod.run_ocr(str(img), with_boxes=True)

    assert out_plain == "Đăng nhập"
    parsed = mod.parse_ocr_boxes(out_boxes)
    assert parsed == [{"text": "Đăng nhập", "bounds": [10, 20, 110, 60], "center": (60, 40)}]


def test_run_ocr_falls_back_to_winrt_when_tesseract_empty(tmp_path):
    # Step 2: Verify WinRT fallback when Tesseract returns empty
    img = tmp_path / "empty.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    mod = _load_winrt_ocr_module()

    with (
        patch("automation_core.ocr.tesseract_ocr_boxes", return_value=[]),
        patch.object(mod, "_run_winrt_ocr_ps", return_value="Fallback Text") as mock_ps,
    ):
        out = mod.run_ocr(str(img), lang="en-US", with_boxes=False)

    assert out == "Fallback Text"
    mock_ps.assert_called_once()
