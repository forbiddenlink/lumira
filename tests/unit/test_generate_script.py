"""scripts/generate.py must run end to end with the real generator signature."""

import importlib.util
import sys
from pathlib import Path
from unittest.mock import create_autospec

import pytest
from PIL import Image

from ai_artist.core.generator import ImageGenerator

SCRIPT = Path(__file__).parents[2] / "scripts" / "generate.py"


@pytest.fixture
def script(monkeypatch):
    spec = importlib.util.spec_from_file_location("generate_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # autospec rejects arguments the real ImageGenerator does not accept
    fake_class = create_autospec(ImageGenerator)
    fake_class.return_value.generate.return_value = [Image.new("RGB", (64, 64))]
    monkeypatch.setattr(module, "ImageGenerator", fake_class)
    module.fake_class = fake_class
    return module


@pytest.mark.parametrize(
    ("mode_args", "expected_images"),
    [(["--mode", "single", "--prompt", "a quiet lake"], 1), (["--mode", "nature"], 5)],
)
def test_modes_load_the_model_and_save_images(
    script, monkeypatch, tmp_path, mode_args, expected_images
):
    argv = ["generate.py", *mode_args, "--output-dir", str(tmp_path)]
    monkeypatch.setattr(sys, "argv", [*argv, "--config", str(tmp_path / "none.yaml")])

    assert script.main() == 0

    script.fake_class.return_value.load_model.assert_called_once_with()
    assert isinstance(script.fake_class.call_args.kwargs["model_id"], str)
    assert len(list(tmp_path.rglob("*.png"))) == expected_images
