from __future__ import annotations

import argparse
import time
from pathlib import Path

from PIL import Image

from app.parsers.ocr import PaddleOCRProvider, TesseractOCR, TrOCROCRProvider


def render_pages(path: Path, scale: float) -> list[Image.Image]:
    import fitz

    pages: list[Image.Image] = []
    with fitz.open(path) as pdf:
        for page in pdf:
            pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
            pages.append(Image.frombytes("RGB", [pix.width, pix.height], pix.samples))
    return pages


def provider(name: str):
    if name == "tesseract":
        return TesseractOCR()
    if name == "paddle":
        return PaddleOCRProvider()
    if name == "trocr":
        return TrOCROCRProvider()
    raise ValueError(name)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("pdf", type=Path)
    parser.add_argument("--providers", nargs="+", default=["tesseract", "paddle"])
    parser.add_argument("--scale", type=float, default=3.0)
    parser.add_argument("--sample-chars", type=int, default=350)
    args = parser.parse_args()

    pages = render_pages(args.pdf, args.scale)
    print(f"PDF: {args.pdf}")
    print(f"Pages: {len(pages)}")
    print(f"Render scale: {args.scale}x")

    for name in args.providers:
        print(f"\nProvider: {name}")
        try:
            ocr = provider(name)
        except Exception as error:
            print(f"UNAVAILABLE: {type(error).__name__}: {error}")
            continue

        started = time.perf_counter()
        for index, image in enumerate(pages, start=1):
            tick = time.perf_counter()
            result = ocr.recognize(image)
            sample = " ".join(result.text.split())[: args.sample_chars]
            print(
                f"page={index} chars={len(result.text.strip())} "
                f"confidence={result.confidence} quality={result.quality_score} "
                f"seconds={time.perf_counter()-tick:.2f}"
            )
            print(f"sample: {sample}")
        print(f"provider_seconds={time.perf_counter()-started:.2f}")


if __name__ == "__main__":
    main()
