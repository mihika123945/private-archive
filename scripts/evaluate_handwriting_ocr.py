from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from PIL import Image

from app.parsers.ocr import (
    HandwritingRecoveryOCR,
    LazyOCRProvider,
    OCRPipeline,
    PaddleOCRProvider,
    TesseractOCR,
    TrOCRLineProvider,
    quality_score,
    segment_text_lines,
)


def edit_distance(a: list[str] | str, b: list[str] | str) -> int:
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        current = [i]
        for j, cb in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (ca != cb)))
        previous = current
    return previous[-1]


def error_rates(predicted: str, truth: str) -> dict[str, float]:
    chars = max(1, len(truth))
    truth_words = truth.split()
    predicted_words = predicted.split()
    return {
        "cer": edit_distance(predicted, truth) / chars,
        "wer": edit_distance(predicted_words, truth_words) / max(1, len(truth_words)),
    }


def render_pages(pdf: Path, out: Path, dpi: int) -> list[Path]:
    import fitz
    paths = []
    with fitz.open(pdf) as doc:
        for number, page in enumerate(doc, start=1):
            pix = page.get_pixmap(dpi=dpi, alpha=False)
            path = out / f"{pdf.stem}_page_{number}_{dpi}dpi.png"
            path.write_bytes(pix.tobytes("png"))
            paths.append(path)
    return paths


def run_provider(name: str, image: Image.Image):
    if name == "tesseract":
        provider = TesseractOCR()
    elif name == "paddle":
        provider = PaddleOCRProvider()
    elif name == "trocr-small":
        provider = HandwritingRecoveryOCR(lambda: TrOCRLineProvider("microsoft/trocr-small-handwritten"))
    elif name == "trocr-base":
        provider = HandwritingRecoveryOCR(lambda: TrOCRLineProvider("microsoft/trocr-base-handwritten"))
    else:
        raise ValueError(name)
    started = time.perf_counter()
    result = provider.recognize(image)
    return result, time.perf_counter() - started


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("pdf", type=Path)
    parser.add_argument("--out", type=Path, default=Path("debug/test-output/handwriting_eval"))
    parser.add_argument("--dpi", type=int, default=300)
    parser.add_argument("--providers", nargs="+", default=["tesseract", "paddle", "trocr-small"])
    parser.add_argument("--truth", type=Path)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    truth = args.truth.read_text(encoding="utf-8") if args.truth and args.truth.exists() else None
    rendered = render_pages(args.pdf, args.out, args.dpi)
    report = {"pdf": str(args.pdf), "dpi": args.dpi, "pages": []}
    for page_number, path in enumerate(rendered, start=1):
        image = Image.open(path)
        boxes = segment_text_lines(image, page_number)
        page_report = {"page": page_number, "render": str(path), "dimensions": image.size, "detected_lines": len(boxes), "boxes": [b.as_dict() for b in boxes], "providers": {}}
        for name in args.providers:
            try:
                result, seconds = run_provider(name, image)
                data = {
                    "text": result.text,
                    "confidence": result.confidence,
                    "quality": result.quality_score,
                    "state": result.state,
                    "runtime_seconds": seconds,
                    "history": result.fallback_history,
                }
                if truth:
                    data.update(error_rates(result.text, truth))
                (args.out / f"{args.pdf.stem}_page_{page_number}_{name}.txt").write_text(result.text, encoding="utf-8")
            except Exception as error:
                data = {"error": f"{type(error).__name__}: {error}", "runtime_seconds": None}
            page_report["providers"][name] = data
        report["pages"].append(page_report)
    (args.out / f"{args.pdf.stem}_handwriting_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
