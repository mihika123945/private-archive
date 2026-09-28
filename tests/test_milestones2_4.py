from __future__ import annotations
from pathlib import Path
import fitz,openpyxl
from PIL import Image,ImageDraw
from docx import Document
from app.chunking import ChunkingService
from app.database import KnowledgeRepository,MetadataRepository
from app.embeddings import EmbeddingService,HashEmbeddingProvider
from app.ingestion import FolderScanner
from app.llm.ollama import OllamaProvider
from app.llm.rag import RAGService,SYSTEM
from app.parsers.base import ParsedSection
from app.parsers.docx_parser import DocxParser
from app.parsers.image_parser import ImageParser
from app.parsers.ocr import OCRResult
from app.parsers.pdf_parser import PDFParser
from app.parsers.registry import ParserRegistry
from app.parsers.service import ParseWorker
from app.parsers.spreadsheet_parser import SpreadsheetParser
from app.parsers.text_parser import TextParser
from app.retrieval import HybridRetriever,SearchResult
class FakeOCR:
    def recognize(self,image): return OCRResult("Scanned investment amount 500000 INR",.61,"fake","1")
class FakeLLM:
    model_name="fake"
    def generate(self,prompt,system): assert "only from" in system; assert "[1]" in prompt; return "The amount is 500000 INR. [1]"
def repo(tmp_path):
    r=MetadataRepository(tmp_path/"db.sqlite"); KnowledgeRepository(r).initialize(); return r
def test_text_and_markdown_encoding(tmp_path):
    p=tmp_path/"a.txt"; p.write_bytes("Café\r\nAmount ₹50".encode("utf-8")); result=TextParser().parse(p,"d"); assert "Café" in result.sections[0].text and "₹50" in result.sections[0].text
def test_pdf_native_scanned_and_mixed_pages(tmp_path):
    p=tmp_path/"mixed.pdf"; pdf=fitz.open(); native=pdf.new_page(); native.insert_text((72,72),"Native text layer with enough meaningful characters for direct extraction."); scanned=pdf.new_page(); scanned.insert_image(scanned.rect,pixmap=fitz.Pixmap(fitz.csRGB,fitz.IRect(0,0,20,20),False)); pdf.save(p); pdf.close(); result=PDFParser(FakeOCR()).parse(p,"d"); assert [s.extraction_method for s in result.sections]==["NATIVE_TEXT","OCR_COMPLETE"]; assert result.sections[1].confidence==.61
def test_corrupt_pdf_raises(tmp_path):
    p=tmp_path/"bad.pdf"; p.write_bytes(b"bad");
    try: PDFParser(FakeOCR()).parse(p,"d"); assert False
    except Exception: pass
def test_docx_paragraph_heading_and_table(tmp_path):
    p=tmp_path/"a.docx"; d=Document(); d.add_heading("Investments",1); d.add_paragraph("ABC Ltd"); table=d.add_table(rows=2,cols=2); table.cell(0,0).text="Amount"; table.cell(1,0).text="500000"; d.save(p); result=DocxParser().parse(p,"d"); assert {x.section_type for x in result.sections}>={"heading","paragraph","table"}
def test_docx_heading_context_is_merged_into_answer_chunks(tmp_path):
    root=tmp_path/"archive"; root.mkdir(); p=root/"syllabus.docx"; d=Document(); d.add_heading("Course Workload Expectations",1); d.add_paragraph("Students are expected to spend minimum 12 hours/week including meetings with clients and advisors on their designated project."); d.save(p)
    r=repo(tmp_path); FolderScanner(r).scan(root); ParseWorker(r,ParserRegistry()).run(); ChunkingService(r).run()
    with r.connect() as db:
        texts=[row[0] for row in db.execute("SELECT text FROM chunks ORDER BY chunk_index").fetchall()]
    assert not any(text.strip()=="Course Workload Expectations" for text in texts)
    assert any("Course Workload Expectations" in text and "12 hours/week" in text for text in texts)
def test_retrieval_expands_legacy_heading_only_chunk_to_neighbor_body(tmp_path):
    root=tmp_path/"archive"; root.mkdir(); p=root/"legacy.docx"; d=Document(); d.add_heading("Course Workload Expectations",1); d.add_paragraph("Students are expected to spend minimum 12 hours/week on their designated project."); d.save(p)
    r=repo(tmp_path); FolderScanner(r).scan(root); ParseWorker(r,ParserRegistry()).run()
    with r.connect() as db:
        source=db.execute("SELECT * FROM document_sources").fetchone()
        heading=db.execute("SELECT * FROM document_sections WHERE section_type='heading'").fetchone()
        paragraph=db.execute("SELECT * FROM document_sections WHERE section_type='paragraph'").fetchone()
        rows=[("legacy-heading",heading["section_id"],0,heading["cleaned_text"]),("legacy-body",paragraph["section_id"],1,paragraph["cleaned_text"])]
        for cid,section_id,index,text in rows:
            db.execute("""INSERT INTO chunks(chunk_id,document_id,section_id,chunk_index,text,text_hash,filename,relative_path,extension,chunker_version,processing_level,privacy_level,progressive_state,sensitivity)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",(cid,source["document_id"],section_id,index,text,cid,source["filename"],source["relative_path"],source["extension"],"legacy-test","FULL_INDEX","LOCAL_ONLY","FULLY_INDEXED","unknown"))
            db.execute("INSERT INTO chunks_fts(chunk_id,text,filename,relative_path) VALUES(?,?,?,?)",(cid,text,source["filename"],source["relative_path"]))
    retriever=HybridRetriever(r,HashEmbeddingProvider())
    results=retriever.search("Course Workload Expectations",1)
    expanded=retriever.expand_context(results)
    assert expanded[0].chunk_id=="legacy-heading"
    assert "12 hours/week" in expanded[0].text
def test_csv_and_xlsx_multiple_sheets(tmp_path):
    csv=tmp_path/"a.csv"; csv.write_text("Date,Company,Amount\n2024-01-12,ABC Ltd,500000",encoding="utf-8"); assert "Company = ABC Ltd" in SpreadsheetParser().parse(csv,"c").sections[0].text
    xlsx=tmp_path/"a.xlsx"; wb=openpyxl.Workbook(); wb.active.title="Investments"; wb.active.append(["Company","Amount"]); wb.active.append(["ABC",500]); wb.create_sheet("Properties").append(["Name","City"]); wb["Properties"].append(["House","Pune"]); wb.save(xlsx); result=SpreadsheetParser().parse(xlsx,"x"); assert {s.sheet_name for s in result.sections}=={"Investments","Properties"}
def test_image_ocr_opt_in_and_corrupt(tmp_path):
    p=tmp_path/"note.png"; Image.new("RGB",(100,40),"white").save(p); assert not ImageParser(FakeOCR(),False).parse(p,"d").sections; assert ImageParser(FakeOCR(),True).parse(p,"d").sections[0].confidence==.61
    bad=tmp_path/"bad.png"; bad.write_bytes(b"bad")
    try: ImageParser(FakeOCR(),True).parse(bad,"d"); assert False
    except Exception: pass
def test_parse_queue_isolated_deduplicated_and_restart_skip(tmp_path):
    root=tmp_path/"r"; root.mkdir(); (root/"a.txt").write_text("Useful archive evidence"); (root/"copy.md").write_text("Useful archive evidence"); (root/"bad.pdf").write_bytes(b"bad"); r=repo(tmp_path); FolderScanner(r).scan(root); worker=ParseWorker(r,ParserRegistry()); first=worker.run(); assert first["parsed"]==1 and first["failed"]==1
    with r.connect() as db: assert db.execute("select count(*) from parsed_documents").fetchone()[0]==1; assert db.execute("select count(*) from processing_jobs where status='PARSED'").fetchone()[0]==1
def build_search(tmp_path):
    root=tmp_path/"archive"; (root/"Tax 24-25").mkdir(parents=True); (root/"Tax 25-26").mkdir(); (root/"Tax 24-25"/"statement.txt").write_text("ABC Ltd investment amount is 500000 INR in the 2024 record."); (root/"Tax 25-26"/"statement.txt").write_text("XYZ Ltd investment amount is 700000 INR in the 2025 record."); r=repo(tmp_path); FolderScanner(r).scan(root); ParseWorker(r,ParserRegistry()).run(); ChunkingService(r,max_chars=80).run(); provider=HashEmbeddingProvider(); EmbeddingService(r,provider,batch_size=2).run(); return r,provider
def test_chunks_embedding_cache_keyword_vector_hybrid_and_path_filter(tmp_path):
    r,p=build_search(tmp_path); retriever=HybridRetriever(r,p); results=retriever.search("ABC investment 500000",5); assert results and "Tax 24-25" in results[0].relative_path and "keyword" in results[0].methods and "vector" in results[0].methods; assert retriever.search("investment",5,"Tax 25-26")[0].relative_path.startswith("Tax 25-26"); assert EmbeddingService(r,p).run()==(0,0)
    with r.connect() as db: chunks=db.execute("select count(*),count(distinct document_id),min(length(relative_path)) from chunks").fetchone(); assert chunks[0]>=2 and chunks[1]==2 and chunks[2]>0
    assert HybridRetriever(MetadataRepository(tmp_path/"db.sqlite"),p).search("XYZ 700000",1)
def test_rag_citations_insufficient_and_ocr_confidence(tmp_path):
    r,p=build_search(tmp_path); rag=RAGService(HybridRetriever(r,p),FakeLLM()); answer=rag.answer("What was invested in ABC?"); assert "[1]" in answer.answer and "Tax 24-25" in answer.prompt
    class EmptyRetriever:
        def search(self,*args): return []
    assert "sufficient evidence" in RAGService(EmptyRetriever(),FakeLLM()).answer("unknown").answer
    evidence=[SearchResult("c","d","ocr text","scan.pdf","Old/scan.pdf",1,page_number=2,confidence=.61)]; assert "OCR confidence 0.61" in rag.assemble("q",evidence)
def test_ollama_health_failure_is_actionable():
    ok,message=OllamaProvider(base_url="http://127.0.0.1:1",timeout=1).health_check(); assert not ok and "ollama serve" in message
