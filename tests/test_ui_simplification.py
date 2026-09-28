from __future__ import annotations

from app.ui.processing_queue import _filter_queue_rows, processing_queue_rows
from app.retrieval import SearchResult
from app.ui.streamlit_app import _display_result_location, normalize_local_folder_input, scan_local_folder
from app.ui.view_models import friendly_source, friendly_state, friendly_target, friendly_type, normalize_section_metadata, public_source_path


def test_friendly_state_mapping_hides_internal_names():
    assert friendly_state("DISCOVERED", "FULL_INDEX") == "Ready"
    assert friendly_state("METADATA_INDEXED", "FULL_INDEX") == "Ready"
    assert friendly_state("TEXT_EXTRACTED", "FULL_INDEX") == "Ready"
    assert friendly_state("FULLY_INDEXED", "FULL_INDEX") == "Searchable"
    assert friendly_state("LOW_CONFIDENCE", "FULL_INDEX") == "Needs Review"
    assert friendly_state("NEEDS_REVIEW", "FULL_INDEX") == "Needs Review"
    assert friendly_state("PASSWORD_REQUIRED", "FULL_INDEX") == "Needs Review"
    assert friendly_state("FAILED", "FULL_INDEX") == "Failed"


def test_friendly_source_and_type_labels():
    assert friendly_source("local") == "Local"
    assert friendly_source("google_drive") == "Google Drive"
    assert friendly_source("gmail") == "Gmail"
    assert friendly_type(".xlsx") == "Spreadsheet"
    assert friendly_type(".png") == "Image"
    assert friendly_type(".pdf") == "Document"
    assert friendly_type("", "message/rfc822") == "Email"


def test_internal_cache_paths_are_collapsed_for_normal_search_results():
    path = r"C:\Users\Example User\AppData\Local\PrivateArchive\cache\file.pdf"
    assert public_source_path(path) == "file.pdf"


def test_advanced_target_label_keeps_raw_value_available():
    assert friendly_target("FULL_INDEX") == "Full search index"
    assert "FULL_INDEX" != friendly_target("FULL_INDEX")


def test_processing_queue_filters_status_and_type():
    rows = [
        {"display_type": "Document", "display_status": "Ready"},
        {"display_type": "Image", "display_status": "Needs Review"},
        {"display_type": "Spreadsheet", "display_status": "Searchable"},
    ]
    assert _filter_queue_rows(rows, "Documents", "Ready") == [rows[0]]
    assert _filter_queue_rows(rows, "Images", "Needs Review") == [rows[1]]
    assert _filter_queue_rows(rows, "Spreadsheets", "Indexed") == [rows[2]]


def test_gmail_queue_filter_is_supported_even_before_email_processing(tmp_path):
    from app.database import MetadataRepository

    repo = MetadataRepository(tmp_path / "state.db")
    repo.initialize()
    assert processing_queue_rows(repo, "Gmail") == []


def test_section_metadata_normalizes_dict_list_empty_none_and_legacy_string():
    assert normalize_section_metadata({"location": "page 2"})["location"] == "page 2"
    assert normalize_section_metadata('[{"sheet_name":"Final Leads","row_start":2}]')["sheet_name"] == "Final Leads"
    multi = normalize_section_metadata([{"section_title": "Intro"}, {"date": "2026-01-01"}])
    assert multi["section_title"] == "Intro"
    assert multi["date"] == "2026-01-01"
    assert normalize_section_metadata([])["rows"] == []
    assert normalize_section_metadata(None)["rows"] == []
    assert normalize_section_metadata("legacy value")["legacy_value"] == "legacy value"


def test_display_result_location_never_crashes_on_malformed_metadata():
    result = SearchResult("c", "d", "text", "file.pdf", "file.pdf", 1.0, page_number=3)
    assert _display_result_location(result, [{"bad": "shape"}]) == "page 3"
    assert _display_result_location(result, []) == "page 3"
    assert _display_result_location(result, None) == "page 3"
    sheet = SearchResult("c", "d", "text", "file.xlsx", "file.xlsx", 1.0, sheet_name="Final Leads", row_start=2, row_end=2)
    assert _display_result_location(sheet, [{"sheet_name": "Final Leads", "row_start": 2, "row_end": 2}]) == "sheet Final Leads, rows 2-2"


def test_local_folder_input_rejects_connector_identifiers():
    for value in (
        "outlook:AQMkADAw",
        "gmail:message-1",
        "google_drive:file-1",
        "dropbox:/folder/file.pdf",
    ):
        try:
            normalize_local_folder_input(value)
            assert False
        except ValueError as error:
            assert "Invalid local folder selection" in str(error)


def test_local_folder_input_accepts_quoted_windows_paths():
    assert normalize_local_folder_input(r'"C:\Users\Example User\Downloads"') == r"C:\Users\Example User\Downloads"
    assert normalize_local_folder_input(r"C:\Users\Example User\Documents\Test_Data") == r"C:\Users\Example User\Documents\Test_Data"


def test_scan_local_folder_passes_only_normalized_filesystem_path(tmp_path, monkeypatch):
    from app.database import MetadataRepository
    import app.ui.streamlit_app as app_ui

    root = tmp_path / "Downloads"
    root.mkdir()
    received = {}

    class Scanner:
        def __init__(self, repository):
            self.repository = repository

        def scan(self, folder, storage):
            received["folder"] = str(folder)
            received["storage"] = storage
            class Metrics:
                files_seen = 0
                supported_files = 0
            return Metrics()

    repo = MetadataRepository(tmp_path / "state.db")
    repo.initialize()
    monkeypatch.setattr(app_ui, "FolderScanner", Scanner)

    scan_local_folder(repo, root, "local SSD/NVMe")

    assert received["folder"] == str(root)
    assert received["storage"] == "local SSD/NVMe"


def test_scan_local_folder_rejects_cross_source_identifier_before_filesystem(tmp_path):
    from app.database import MetadataRepository

    repo = MetadataRepository(tmp_path / "state.db")
    repo.initialize()
    try:
        scan_local_folder(repo, "outlook:AQMkADAw")
        assert False
    except ValueError as error:
        assert "Invalid local folder selection" in str(error)
