#!/usr/bin/env python3
"""Universal image generation script for AI Artist.

Consolidates all generation modes into one easy-to-use interface.
"""

import argparse
import random
import sys
from pathlib import Path

# Add src to path
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from ai_artist.core.generator import ImageGenerator
from ai_artist.gallery.manager import GalleryManager
from ai_artist.utils.config import Config, get_torch_dtype, load_config
from ai_artist.utils.logging import get_logger

logger = get_logger(__name__)


# Prompt collections for different modes
CREATIVE_PROMPTS = [
    "ethereal cosmic landscape with swirling nebulas",
    "abstract geometric patterns in vibrant colors",
    "surreal dreamscape with floating islands",
    "bioluminescent forest at midnight",
    "crystalline structures in an alien world",
]

DIVERSE_PROMPTS = [
    "majestic mountain landscape at golden hour",
    "cozy reading nook with warm lighting",
    "futuristic cityscape at night",
    "serene japanese garden with cherry blossoms",
    "vintage cafe interior with afternoon sunlight",
]

NATURE_PROMPTS = [
    "dramatic ocean waves crashing on rocky shore",
    "misty forest with rays of sunlight filtering through",
    "vibrant autumn foliage in mountain valley",
    "pristine alpine lake with mountain reflections",
    "desert sand dunes at sunset",
]

ULTIMATE_PROMPTS = [
    # Landscapes
    "epic mountain vista with dramatic clouds",
    "tropical paradise beach at sunset",
    "northern lights over snowy landscape",
    # Abstract
    "flowing liquid colors in motion",
    "geometric sacred geometry patterns",
    "cosmic energy waves",
    # Urban
    "cyberpunk city street at night with neon",
    "cozy european cobblestone street",
    "modern minimalist architecture",
    # Fantasy
    "mystical forest with glowing mushrooms",
    "ancient temple ruins overgrown with vines",
    "ethereal crystal cave",
]


def load_generator(config: Config) -> ImageGenerator:
    """Build the local generator and load its weights (and LoRA, if configured)."""
    generator = ImageGenerator(
        model_id=config.model.base_model,
        device=config.model.device,
        dtype=get_torch_dtype(config.model.dtype),
    )
    generator.load_model()
    if config.model.lora_path:
        generator.load_lora(
            lora_path=Path(config.model.lora_path),
            lora_scale=config.model.lora_scale,
        )
    return generator


def generate_and_save(
    generator: ImageGenerator, gallery: GalleryManager, config: Config, prompt: str
) -> Path | None:
    """Generate one image, save it to the gallery and return its path."""
    # The gallery names files by second and seed, so a seed keeps names unique.
    seed = random.randrange(2**32)
    images = generator.generate(
        prompt=prompt,
        negative_prompt=config.generation.negative_prompt,
        width=config.generation.width,
        height=config.generation.height,
        num_inference_steps=config.generation.num_inference_steps,
        guidance_scale=config.generation.guidance_scale,
        num_images=1,
        seed=seed,
    )
    if not images:
        return None
    return gallery.save_image(
        image=images[0],
        prompt=prompt,
        metadata={"model": config.model.base_model, "seed": seed},
    )


def generate_single(
    config: Config, prompt: str | None = None, output_dir: Path | None = None
):
    """Generate a single image."""
    if not prompt:
        prompt = input("Enter prompt: ").strip()
        if not prompt:
            print("❌ Prompt cannot be empty")
            return

    print(f"\n🎨 Generating: {prompt}")

    gallery = GalleryManager(output_dir or Path("gallery"))
    saved_path = generate_and_save(load_generator(config), gallery, config, prompt)

    if saved_path:
        print(f"✅ Generated: {saved_path}")
    else:
        print("❌ Generation failed")


def generate_batch(config: Config, num_images: int, output_dir: Path | None = None):
    """Generate multiple images from user prompts."""
    prompts = []

    print(f"\n📝 Enter {num_images} prompts (or press Enter to use defaults):")
    for i in range(num_images):
        prompt = input(f"  Prompt {i + 1}/{num_images}: ").strip()
        if prompt:
            prompts.append(prompt)
        else:
            prompts.append(f"beautiful artistic scene {i + 1}")

    generator = load_generator(config)
    gallery = GalleryManager(output_dir or Path("gallery"))
    print(f"\n🎨 Generating {len(prompts)} images...")

    for i, prompt in enumerate(prompts, 1):
        print(f"\n[{i}/{len(prompts)}] {prompt}")
        saved_path = generate_and_save(generator, gallery, config, prompt)
        if saved_path:
            print(f"  ✅ {saved_path}")
        else:
            print("  ❌ Failed")


def generate_collection(
    config: Config,
    prompts: list[str],
    collection_name: str,
    output_dir: Path | None = None,
):
    """Generate a themed collection."""
    print(f"\n🎨 Generating {collection_name} Collection ({len(prompts)} images)")
    print("=" * 70)

    generator = load_generator(config)
    gallery = GalleryManager(output_dir or Path("gallery"))

    for i, prompt in enumerate(prompts, 1):
        print(f"\n[{i}/{len(prompts)}] {prompt}")
        saved_path = generate_and_save(generator, gallery, config, prompt)
        if saved_path:
            print(f"  ✅ {saved_path.name}")
        else:
            print("  ❌ Failed")

    print(f"\n✅ {collection_name} collection complete!")


def main():
    """CLI entry point."""
    parser = argparse.ArgumentParser(
        description="Universal image generation for AI Artist",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Single image with prompt
  python scripts/generate.py --mode single --prompt "mountain landscape"

  # Interactive single image
  python scripts/generate.py --mode single

  # Generate 5 images
  python scripts/generate.py --mode batch --num 5

  # Creative collection
  python scripts/generate.py --mode creative

  # Diverse collection
  python scripts/generate.py --mode diverse

  # Ultimate collection (12 images)
  python scripts/generate.py --mode ultimate

  # Custom prompts from file
  python scripts/generate.py --mode custom --prompts-file my_prompts.txt
        """,
    )

    parser.add_argument(
        "--mode",
        choices=[
            "single",
            "batch",
            "creative",
            "diverse",
            "nature",
            "ultimate",
            "custom",
        ],
        default="single",
        help="Generation mode",
    )
    parser.add_argument("--prompt", type=str, help="Prompt for single mode")
    parser.add_argument(
        "--num", type=int, default=5, help="Number of images for batch mode"
    )
    parser.add_argument(
        "--prompts-file",
        type=Path,
        help="File with prompts (one per line) for custom mode",
    )
    parser.add_argument(
        "--output-dir", type=Path, help="Output directory (default: gallery/)"
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("config/config.yaml"),
        help="Config file path",
    )

    args = parser.parse_args()

    # Load config
    try:
        config = load_config(args.config)
    except Exception as e:
        print(f"❌ Failed to load config: {e}")
        return 1

    print("🎨 AI Artist - Universal Generator")
    print("=" * 70)

    # Check for LoRA
    lora_path = config.model.lora_path
    lora_scale = config.model.lora_scale
    if lora_path:
        lora_name = Path(lora_path).name
        print(f"✨ LoRA Active: {lora_name} (scale: {lora_scale})")
    else:
        print("✨ Base Model (no LoRA)")
    print()

    try:
        # Route to appropriate handler
        if args.mode == "single":
            generate_single(config, args.prompt, args.output_dir)

        elif args.mode == "batch":
            generate_batch(config, args.num, args.output_dir)

        elif args.mode == "creative":
            generate_collection(config, CREATIVE_PROMPTS, "Creative", args.output_dir)

        elif args.mode == "diverse":
            generate_collection(config, DIVERSE_PROMPTS, "Diverse", args.output_dir)

        elif args.mode == "nature":
            generate_collection(config, NATURE_PROMPTS, "Nature", args.output_dir)

        elif args.mode == "ultimate":
            generate_collection(config, ULTIMATE_PROMPTS, "Ultimate", args.output_dir)

        elif args.mode == "custom":
            if not args.prompts_file or not args.prompts_file.exists():
                print("❌ --prompts-file required for custom mode")
                return 1

            prompts = args.prompts_file.read_text().strip().split("\n")
            prompts = [p.strip() for p in prompts if p.strip()]

            if not prompts:
                print("❌ No prompts found in file")
                return 1

            generate_collection(config, prompts, "Custom", args.output_dir)

        print("\n✨ Generation complete!")
        return 0

    except KeyboardInterrupt:
        print("\n\n⚠️  Generation cancelled by user")
        return 130
    except Exception as e:
        logger.exception("generation_failed", error=str(e))
        print(f"\n❌ Error: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
