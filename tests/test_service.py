from __future__ import annotations

from inspect import signature
from pathlib import Path

import pymupdf
from PIL import Image
import pytest

import doc_inspector.service as service_module
from doc_inspector.config import AppSettings
from doc_inspector.errors import DocumentInputError, RequestLimitError
from doc_inspector.ingest import NormalizedDocument
from doc_inspector.providers import ExtractionResult
from doc_inspector.rate_limit import HourlyRequestLimiter
from doc_inspector.schemas import LocatedValue, Receipt, SubsidyApplication, TokenUsage
from doc_inspector.service import (
    _inspect_document,
    inspect_document,
    inspect_document_detailed,
)
from doc_inspector.types import ProviderName, SchemaName


class FakeExtractor:
    def __init__(self, parsed: SubsidyApplication | Receipt) -> None:
        self.parsed = parsed
        self.received_document: NormalizedDocument | None = None

    def extract(
        self,
        document: NormalizedDocument,
        schema: SchemaName,
        provider: ProviderName,
    ) -> ExtractionResult:
        self.received_document = document
        return ExtractionResult(
            provider=provider,
            model="mock-model-from-config",
            parsed=self.parsed,
            usage=TokenUsage(input_tokens=8, output_tokens=2, total_tokens=10),
            warnings=("mock warning",),
        )


def offline_settings() -> AppSettings:
    return AppSettings(_env_file=None, render_dpi=72, max_image_long_edge=500)


def test_public_service_signature_is_fixed() -> None:
    assert tuple(signature(inspect_document).parameters) == ("path", "schema", "provider")


def test_inspect_single_image_returns_safe_bundle(tmp_path: Path) -> None:
    path = tmp_path / "private-source.png"
    Image.new("RGB", (64, 32), "white").save(path)
    parsed = SubsidyApplication(
        program_name=LocatedValue(value="測試補助", page_number=1, evidence_text="測試補助"),
        extraction_warnings=["欄位模糊"],
    )
    extractor = FakeExtractor(parsed)

    artifacts = _inspect_document(
        path,
        "subsidy_application",
        "gemini",
        settings=offline_settings(),
        extractor=extractor,
    )
    bundle = artifacts.bundle

    assert [page.page_number for page in artifacts.pages] == [1]
    assert bundle.source_file_name == path.name
    assert bundle.page_count == 1
    assert bundle.usage.total_tokens == 10
    assert bundle.warnings == ["mock warning", "欄位模糊"]
    assert bundle.review_report.status == "completed"
    assert bundle.review_report.overall_level == "red"
    assert str(tmp_path) not in bundle.model_dump_json()


def test_inspect_multipage_pdf_passes_all_pages_to_extractor(tmp_path: Path) -> None:
    path = tmp_path / "two-pages.pdf"
    document = pymupdf.open()
    document.new_page(width=100, height=100)
    document.new_page(width=100, height=100)
    document.save(path)
    document.close()
    extractor = FakeExtractor(Receipt())

    bundle = _inspect_document(
        path,
        "receipt",
        "openai",
        settings=offline_settings(),
        extractor=extractor,
    ).bundle

    assert bundle.page_count == 2
    assert extractor.received_document is not None
    assert [page.page_number for page in extractor.received_document.pages] == [1, 2]
    assert bundle.provider == "openai"


def test_verified_pdf_quote_still_flags_misread_total(tmp_path: Path) -> None:
    path = tmp_path / "synthetic-receipt.pdf"
    quote = "總計：1,200 元"
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        writer = pymupdf.TextWriter(page.rect)
        writer.append((72, 140), quote, font=pymupdf.Font("china-t"), fontsize=14)
        writer.write_text(page)
        pdf.save(path)

    for value, conflict in (("200", True), ("1200", False)):
        receipt = Receipt(total=LocatedValue(value=value, page_number=1, evidence_text=quote))
        bundle = _inspect_document(
            path, "receipt", "gemini", settings=offline_settings(), extractor=FakeExtractor(receipt)
        ).bundle
        assert bundle.provenance is not None
        total = next(field for field in bundle.provenance.fields if field.field_path == "total")
        assert total.verification_status == "verified"
        assert any(
            check.rule_id == "amount.evidence_conflict" and check.level == "yellow"
            for check in bundle.review_report.checks
        ) is conflict


def test_rejected_files_do_not_use_the_request_budget(tmp_path: Path) -> None:
    valid = tmp_path / "valid.png"
    Image.new("RGB", (64, 32), "white").save(valid)
    rejected = {
        "empty.png": b"",
        "corrupt.png": b"x",
        "corrupt.pdf": b"x",
        "unsupported.txt": b"x",
        "too-large.png": b"x" * 100_001,
    }
    for name, content in rejected.items():
        (tmp_path / name).write_bytes(content)
    with pymupdf.open() as pdf:
        pdf.new_page(width=100, height=100)
        pdf.new_page(width=100, height=100)
        pdf.save(tmp_path / "too-many-pages.pdf")
    settings = offline_settings().model_copy(
        update={"max_file_bytes": 100_000, "max_pdf_pages": 1}
    )
    extractor = FakeExtractor(Receipt())
    limiter = HourlyRequestLimiter(1)

    def inspect(name: str) -> None:
        _inspect_document(
            tmp_path / name,
            "receipt",
            "gemini",
            settings=settings,
            extractor=extractor,
            request_guard=limiter.check_and_record,
        )

    for name in (*rejected, "too-many-pages.pdf"):
        with pytest.raises(DocumentInputError):
            inspect(name)
    assert extractor.received_document is None

    inspect("valid.png")
    assert extractor.received_document is not None

    extractor.received_document = None
    with pytest.raises(RequestLimitError, match="共用上限"):
        inspect("valid.png")
    assert extractor.received_document is None


def test_detailed_service_checks_request_budget_before_calling_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "valid.png"
    Image.new("RGB", (64, 32), "white").save(path)
    extractor = FakeExtractor(Receipt())
    monkeypatch.setattr(service_module, "load_settings", offline_settings)
    monkeypatch.setattr(
        service_module, "LangChainStructuredExtractor", lambda _: extractor
    )

    def exhausted_guard() -> None:
        raise RequestLimitError("公開測試版目前已達每小時 60 次的共用上限。")

    with pytest.raises(RequestLimitError, match="共用上限"):
        inspect_document_detailed(path, "receipt", "openai", request_guard=exhausted_guard)

    assert extractor.received_document is None
