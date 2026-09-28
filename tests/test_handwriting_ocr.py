from __future__ import annotations

from PIL import Image, ImageDraw

from app.parsers.ocr import (
    HandwritingRecoveryOCR,
    OCRPipeline,
    OCRResult,
    PreprocessVariant,
    TesseractOCR,
    preprocessing_variants,
    quality_pass,
    segment_text_lines,
)


class RecordingLineProvider:
    name = "recording-line"
    version = "test"

    def __init__(self, text: str = "How to combine text and image in eLearning design") -> None:
        self.text = text
        self.sizes = []

    def recognize_line(self, image):
        self.sizes.append(image.size)
        return OCRResult(self.text, 0.90, self.name, self.version)


class FailingProvider:
    name = "failing"
    version = "test"

    def recognize(self, image):
        raise RuntimeError("provider down")


class GoodProvider:
    name = "good"
    version = "test"

    def recognize(self, image):
        return OCRResult("How to combine text and image in eLearning design", 0.90, self.name, self.version)


def handwritten_like_image() -> Image.Image:
    image = Image.new("RGB", (640, 300), "white")
    draw = ImageDraw.Draw(image)
    draw.text((40, 45), "How to combine text", fill="black")
    draw.text((42, 135), "and image in eLearning design", fill="black")
    return image


def test_preprocessing_generates_bounded_variants():
    variants = preprocessing_variants(handwritten_like_image(), max_variants=3)
    assert [v.name for v in variants] == ["grayscale", "contrast", "adaptive_threshold"]
    assert all(isinstance(v, PreprocessVariant) for v in variants)


def test_segmentation_produces_ordered_line_boxes():
    boxes = segment_text_lines(handwritten_like_image(), page=1)
    assert len(boxes) >= 2
    assert boxes == sorted(boxes, key=lambda box: (box.y, box.x))
    assert all(box.page == 1 for box in boxes)


def test_trocr_line_provider_receives_line_crops_not_whole_page():
    page = handwritten_like_image()
    provider = RecordingLineProvider("Readable handwritten line")
    recovery = HandwritingRecoveryOCR(lambda: provider, max_variants=1, max_lines=10)
    result = recovery.recognize(page)
    assert provider.sizes
    assert all(width < page.width or height < page.height for width, height in provider.sizes)
    assert "Readable handwritten line" in result.text


def test_provider_failure_is_isolated():
    pipeline = OCRPipeline([FailingProvider(), GoodProvider()])
    result = pipeline.recognize(handwritten_like_image())
    assert result.engine == "good"
    assert any("provider down" in str(item.get("error")) for item in result.fallback_history)


def test_paddle_unavailable_does_not_break_ocr():
    pipeline = OCRPipeline([FailingProvider(), GoodProvider()])
    result = pipeline.recognize(handwritten_like_image())
    assert result.usable


def test_garbage_high_confidence_output_rejected():
    result = OCRResult("6", 0.99, "test", "test")
    assert not quality_pass(result.text, result.quality_score)
    assert result.state in ("LOW_CONFIDENCE", "NEEDS_REVIEW")


def test_meaningful_handwriting_candidate_accepted():
    result = OCRResult("How to combine text and image in eLearning design", 0.93, "test", "test")
    assert result.usable
    assert result.state in ("HIGH_CONFIDENCE", "MEDIUM_CONFIDENCE")


def test_reading_order_and_correction_provenance_preserved():
    provider = RecordingLineProvider("line text")
    result = HandwritingRecoveryOCR(lambda: provider, max_variants=1, max_lines=10).recognize(handwritten_like_image())
    candidate = next(item for item in result.fallback_history if item.get("lines"))
    lines = candidate["lines"]
    assert [line["line"] for line in lines] == sorted(line["line"] for line in lines)
    assert {"machine_text", "corrected_text", "verified_by_user", "bbox"} <= set(lines[0])


def test_low_confidence_remains_unembedded_through_existing_gate(tmp_path):
    from app.chunking import ChunkingService
    from app.database import MetadataRepository
    from app.parsers.base import ParsedDocument, ParsedSection
    from app.database.knowledge import KnowledgeRepository

    repo = MetadataRepository(tmp_path / "state.db")
    repo.initialize()
    KnowledgeRepository(repo).initialize()
    with repo.connect() as db:
        db.execute("INSERT INTO roots(root_id,absolute_path) VALUES('r',?)", (str(tmp_path),))
        db.execute("INSERT INTO documents(document_id,size_bytes,processing_level,progressive_state) VALUES('d',1,'FULL_INDEX','TEXT_EXTRACTED')")
        db.execute("""INSERT INTO document_sources(source_id,document_id,root_id,absolute_path,filename,extension,size_bytes,modified_time,availability_status,support_status,change_status,processing_level,privacy_level,progressive_state)
            VALUES('s','d','r',?,'bad.png','.png',1,0,'AVAILABLE','SUPPORTED','NEW','FULL_INDEX','LOCAL_ONLY','TEXT_EXTRACTED')""", (str(tmp_path / "bad.png"),))
    KnowledgeRepository(repo).save_parsed(
        ParsedDocument("d", "test", "1", [ParsedSection("image", "6", "6", extraction_method="OCR_COMPLETE", confidence=0.99, ocr_provider="test", ocr_model_version="1", ocr_quality_score=0.4, ocr_raw_text="6", ocr_cleaned_text="6", ocr_state="LOW_CONFIDENCE")]),
        None,
        0,
    )
    assert ChunkingService(repo).run({"d"}) == 0
    with repo.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 0
        assert db.execute("SELECT progressive_state FROM documents WHERE document_id='d'").fetchone()[0] == "LOW_CONFIDENCE"


def test_pdf_ocr_renders_300_dpi_then_400_dpi_retry(tmp_path):
    import fitz
    from app.parsers.pdf_parser import PDFParser

    pdf_path = tmp_path / "blank.pdf"
    doc = fitz.open()
    doc.new_page(width=612, height=792)
    pdf_path.write_bytes(doc.tobytes())
    doc.close()

    class RetryOCR:
        def __init__(self):
            self.sizes = []

        def recognize(self, image):
            self.sizes.append(image.size)
            if len(self.sizes) == 1:
                return OCRResult("6", 0.99, "retry", "test")
            return OCRResult("How to combine text and image in eLearning design", 0.95, "retry", "test")

    ocr = RetryOCR()
    parsed = PDFParser(ocr=ocr, ocr_dpi=300, retry_dpi=400).parse(pdf_path, "doc")
    assert len(ocr.sizes) == 2
    assert ocr.sizes[0] == (2550, 3300)
    assert ocr.sizes[1] == (3400, 4400)
    assert parsed.sections[0].ocr_state in ("HIGH_CONFIDENCE", "MEDIUM_CONFIDENCE")
    assert "How to combine text" in parsed.sections[0].text
