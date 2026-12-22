from __future__ import annotations

from pathlib import Path
import socket
from types import SimpleNamespace

import gradio as gr
from gradio.route_utils import delete_files_created_by_app
from PIL import Image
import pytest

import doc_inspector.ui as ui_module
from doc_inspector.demo import (
    PROVENANCE_DEMO_NAME,
    demo_extractions,
    provenance_demo_extraction,
    render_provenance_demo_pdf,
)
from doc_inspector.ingest import DocumentTextLayer, PageTextLayer, normalize_document
from doc_inspector.provenance import resolve_provenance
from doc_inspector.rules import inspect_extraction
from doc_inspector.schemas import InspectionBundle, LocatedValue, Receipt
from doc_inspector.service import InspectionArtifacts
from doc_inspector.ui import (
    annotate_page_preview,
    build_app,
    build_provenance_view,
    ensure_local_port_available,
    gradio_temp_root,
    inspection_update_stream,
    load_demo_document_callback,
    prepare_gradio_temp_root,
    run_inspection_callback,
    select_provenance_field_callback,
)


def fake_inspector(path: Path, schema: str, provider: str) -> InspectionBundle:
    receipt = Receipt(
        merchant_name=LocatedValue(value="測試商店", page_number=1),
        receipt_date=LocatedValue(value="2026-07-23", page_number=1),
        total=LocatedValue(value="100", page_number=1),
    )
    return InspectionBundle(
        provider=provider,
        model="mock-model",
        source_file_name=path.name,
        page_count=1,
        elapsed_ms=5,
        extraction=receipt,
        review_report=inspect_extraction(receipt),
    )


def red_demo_inspector(path: Path, schema: str, provider: str) -> InspectionBundle:
    extraction = demo_extractions()["subsidy_red"]
    return InspectionBundle(
        provider=provider,
        model="mock-model",
        source_file_name=path.name,
        page_count=1,
        elapsed_ms=5,
        extraction=extraction,
        review_report=inspect_extraction(extraction),
    )


def unsafe_table_inspector(
    path: Path,
    schema: str,
    provider: str,
) -> InspectionBundle:
    receipt = Receipt(
        merchant_name=LocatedValue(
            value="<script>alert(1)</script>",
            page_number=1,
            evidence_text='<img src=x onerror="alert(2)">',
        ),
        receipt_date=LocatedValue(value="2026-07-23", page_number=1),
        total=LocatedValue(value="100", page_number=1),
    )
    return InspectionBundle(
        provider=provider,
        model="mock-model",
        source_file_name=path.name,
        page_count=1,
        elapsed_ms=5,
        extraction=receipt,
        review_report=inspect_extraction(receipt),
    )


def test_callback_requires_explicit_cloud_consent(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="雲端傳送告知"):
        run_inspection_callback(
            "sample.png",
            "receipt",
            "openai",
            False,
            inspector=fake_inspector,
            export_root=tmp_path,
        )


def test_callback_returns_tables_and_downloads_without_absolute_source_path(tmp_path: Path) -> None:
    source = tmp_path / "private.png"
    source.write_bytes(b"not-read-by-fake")

    (
        status,
        action_plan,
        extraction,
        checks,
        payload,
        json_path,
        excel_path,
        _view,
        _selector,
        _detail,
        _preview,
    ) = run_inspection_callback(
        str(source),
        "receipt",
        "openai",
        True,
        inspector=fake_inspector,
        export_root=tmp_path / "exports",
    )

    assert "先修正" in status
    assert "查看修正建議" in status
    assert "怎麼處理" in action_plan
    assert extraction
    assert ">店家名稱<" in extraction
    assert "merchant_name" not in extraction
    assert checks
    assert "required." not in checks
    assert "amount." not in checks
    assert payload["source_file_name"] == "private.png"
    assert str(tmp_path) not in str(payload)
    assert Path(json_path).is_file()
    assert Path(excel_path).is_file()


def test_callback_escapes_source_name_in_status_html(tmp_path: Path) -> None:
    status, *_ = run_inspection_callback(
        "unsafe<script>.png",
        "receipt",
        "openai",
        True,
        inspector=fake_inspector,
        export_root=tmp_path,
    )

    assert "<script>" not in status
    assert "unsafe&lt;script&gt;.png" in status


def test_callback_escapes_model_values_in_result_table(tmp_path: Path) -> None:
    _, _, extraction, *_ = run_inspection_callback(
        "unsafe.png",
        "receipt",
        "openai",
        True,
        inspector=unsafe_table_inspector,
        export_root=tmp_path,
    )

    assert "<script>" not in extraction
    assert "<img" not in extraction
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in extraction
    assert "&lt;img src=x onerror=&quot;alert(2)&quot;&gt;" in extraction


def test_inspection_stream_disables_button_then_reenables_it(
    tmp_path: Path,
) -> None:
    updates = list(
        inspection_update_stream(
            str(tmp_path / "sample.png"),
            "receipt",
            "openai",
            True,
            inspector=fake_inspector,
            export_root=tmp_path / "exports",
        )
    )

    assert len(updates) == 2
    assert all(len(update) == 12 for update in updates)
    assert "正在預檢" in updates[0][0]
    assert updates[0][-1]["interactive"] is False
    assert updates[0][-1]["value"] == "預檢進行中…"
    assert "查看修正建議" in updates[1][0]
    assert updates[1][-1]["interactive"] is True
    assert updates[1][-1]["value"] == "再次預檢"


def test_inspection_stream_keeps_validation_error_visible() -> None:
    updates = list(
        inspection_update_stream(
            None,
            "receipt",
            "openai",
            False,
            inspector=fake_inspector,
        )
    )

    assert len(updates) == 2
    assert "無法開始預檢" in updates[1][0]
    assert "雲端傳送告知" in updates[1][0]
    assert updates[1][-1]["interactive"] is True
    assert updates[1][-1]["value"] == "開始預檢"


def test_port_check_does_not_terminate_port_owner() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as owner:
        owner.bind(("127.0.0.1", 0))
        port = owner.getsockname()[1]
        with pytest.raises(RuntimeError, match="未終止"):
            ensure_local_port_available(port)


def test_build_app_does_not_launch_server() -> None:
    app = build_app()

    assert app is not None
    assert app.analytics_enabled is False
    assert app.api_open is False
    assert app._queue.max_size == 8
    dependencies = app.get_config_file()["dependencies"]
    assert dependencies
    assert all(item["api_visibility"] == "private" for item in dependencies)


def test_gradio_temp_root_is_shared_with_download_components(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configured = tmp_path / "managed-cache"
    monkeypatch.setenv("GRADIO_TEMP_DIR", str(configured))

    root = prepare_gradio_temp_root()
    app = build_app()
    download_buttons = [
        block for block in app.blocks.values() if isinstance(block, gr.DownloadButton)
    ]

    assert root == configured.resolve()
    assert root.is_dir()
    assert gradio_temp_root() == root
    assert download_buttons
    assert all(Path(button.GRADIO_CACHE) == root for button in download_buttons)


def test_gradio_temp_root_rejects_relative_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GRADIO_TEMP_DIR", "relative-cache")

    with pytest.raises(RuntimeError, match="絕對路徑"):
        gradio_temp_root()


def test_launch_applies_public_resource_limits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launch_kwargs: dict[str, object] = {}
    build_kwargs: dict[str, object] = {}

    class FakeApp:
        def launch(self, **kwargs: object) -> None:
            launch_kwargs.update(kwargs)

    def fake_build_app(**kwargs: object) -> FakeApp:
        build_kwargs.update(kwargs)
        return FakeApp()

    settings = SimpleNamespace(
        gradio_server_port=7861,
        gradio_server_name="127.0.0.1",
        public_max_requests_per_hour=60,
        public_max_requests_per_day=200,
        max_file_bytes=25 * 1024 * 1024,
    )
    monkeypatch.setenv("GRADIO_TEMP_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(ui_module, "load_settings", lambda: settings)
    monkeypatch.setattr(ui_module, "ensure_local_port_available", lambda *_: None)
    monkeypatch.setattr(ui_module, "build_app", fake_build_app)

    ui_module.launch()

    assert launch_kwargs["max_file_size"] == 25 * 1024 * 1024
    assert launch_kwargs["max_threads"] == 4
    assert launch_kwargs["state_session_capacity"] == 200
    assert launch_kwargs["enable_monitoring"] is False
    assert launch_kwargs["run_history"] is False
    assert launch_kwargs["theme"] is ui_module.CIVIC_THEME
    assert "allowed_paths" not in launch_kwargs
    inspector = build_kwargs["inspector"]
    assert inspector.func is ui_module.inspect_document_detailed
    limiter = inspector.keywords["request_guard"].__self__
    assert limiter.max_requests == 60
    assert limiter.max_requests_per_day == 200


def test_civic_theme_keeps_light_and_dark_tokens_consistent() -> None:
    theme = ui_module.CIVIC_THEME.to_dict()["theme"]
    paired_tokens = (
        "body_background_fill",
        "body_text_color",
        "body_text_color_subdued",
        "background_fill_primary",
        "background_fill_secondary",
        "block_background_fill",
        "block_info_text_color",
        "block_label_text_color",
        "input_background_fill",
        "input_placeholder_color",
        "button_primary_background_fill",
        "button_secondary_background_fill",
        "button_secondary_text_color",
    )

    for token in paired_tokens:
        assert theme[token] == theme[f"{token}_dark"]


def test_civic_css_keeps_steps_and_dropdowns_readable() -> None:
    css = ui_module.CIVIC_CSS

    assert ".workflow-section + .workflow-section" in css
    assert "border-top: 10px solid var(--ui-bg)" in css
    assert "box-shadow: inset 0 2px 0 var(--ui-border)" in css
    assert "width: 18px" in css
    assert "min-width: 18px" in css
    assert "max-width: 18px" in css
    assert "flex: 0 0 18px" in css
    assert "font-size: 22px" in css
    assert '.gradio-container [role="listbox"] [role="option"]' in css
    assert "position: absolute !important" in css
    assert "top: calc(100% + 6px) !important" in css
    assert "bottom: auto !important" in css
    assert '.workflow-section:has([role="listbox"])' in css
    assert "min-height: 46px" in css
    assert "font-size: 20px" in css
    assert "width: 46px" in css
    assert "flex: 0 0 46px" in css
    assert "padding: 18px 28px 0" in css
    assert ".results-heading::before" not in css


def test_civic_css_keeps_legend_cards_equal_sized() -> None:
    css = ui_module.CIVIC_CSS

    assert "grid-auto-rows: 1fr" in css
    assert "align-items: stretch" in css
    assert "height: 100%" in css
    assert "align-self: stretch" in css


def test_load_demo_document_selects_file_and_matching_schema(tmp_path: Path) -> None:
    file_path, schema, status = load_demo_document_callback(
        "receipt_green",
        demo_root=tmp_path,
    )

    assert Path(file_path).is_file()
    assert Path(file_path).name == "receipt_green.png"
    assert schema == "receipt"
    assert "不含真實個資" in status


def test_load_demo_document_offers_the_verifiable_pdf_example(tmp_path: Path) -> None:
    file_path, schema, status = load_demo_document_callback(
        PROVENANCE_DEMO_NAME,
        demo_root=tmp_path,
    )

    assert Path(file_path).suffix == ".pdf"
    assert Path(file_path).name == f"{PROVENANCE_DEMO_NAME}.pdf"
    assert schema == "subsidy_application"
    assert "不含真實個資" in status


def test_load_demo_document_rejects_unknown_choice(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="請先選擇"):
        load_demo_document_callback("unknown", demo_root=tmp_path)


def provenance_inspector(
    path: Path,
    schema: str,
    provider: str,
) -> InspectionArtifacts:
    """Replay the provenance demo through real ingestion and resolution."""

    extraction = provenance_demo_extraction()
    document = normalize_document(path)
    bundle = InspectionBundle(
        provider=provider,
        model="mock-model",
        source_file_name=path.name,
        page_count=len(document.pages),
        elapsed_ms=5,
        extraction=extraction,
        review_report=inspect_extraction(extraction),
        provenance=resolve_provenance(
            extraction, document.text_layer, pages=document.pages
        ),
    )
    return InspectionArtifacts(bundle=bundle, pages=document.pages)


def _run_provenance_demo(tmp_path: Path):
    source = render_provenance_demo_pdf(tmp_path / "subsidy_provenance.pdf")
    result = run_inspection_callback(
        str(source),
        "subsidy_application",
        "gemini",
        True,
        inspector=provenance_inspector,
        export_root=tmp_path / "exports",
    )
    return result


def test_source_verification_defaults_to_a_field_with_a_verified_location(
    tmp_path: Path,
) -> None:
    *_, view, selector, detail, preview = _run_provenance_demo(tmp_path)

    assert selector["value"] == "program_name"
    assert selector["choices"][0][0].startswith("補助方案")
    assert "已核驗來源" in selector["choices"][0][0]
    assert "已核驗來源" in detail
    assert "PDF 內建文字層" in detail
    assert "provenance-verified" in detail
    assert preview is not None
    assert Path(preview).is_file()
    assert set(view) == {"run_dir", "fields", "values", "labels", "previews"}


@pytest.mark.parametrize(
    ("field_path", "expected_marker", "expected_class", "has_preview"),
    [
        ("requested_amount", "位置為近似結果", "provenance-approximate", True),
        ("declared_total", "找到多處相同證據", "provenance-ambiguous", True),
        (
            "additional_fields.0.located_value",
            "只有頁碼，位置未經本機驗證",
            "provenance-page_only",
            True,
        ),
        (
            "additional_fields.1.located_value",
            "本機找不到這段證據",
            "provenance-unresolved",
            False,
        ),
    ],
)
def test_each_verification_status_reads_differently_and_never_looks_verified(
    tmp_path: Path,
    field_path: str,
    expected_marker: str,
    expected_class: str,
    has_preview: bool,
) -> None:
    *_, view, _selector, _detail, _preview = _run_provenance_demo(tmp_path)

    detail, preview = select_provenance_field_callback(view, field_path)

    assert expected_marker in detail
    assert expected_class in detail
    assert "provenance-verified" not in detail
    assert "已核驗來源" not in detail
    assert (preview is not None) is has_preview


def test_gradio_cleaner_removes_every_page_preview(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GRADIO_TEMP_DIR", str(tmp_path / "cache"))
    root = prepare_gradio_temp_root()
    source = render_provenance_demo_pdf(tmp_path / "subsidy_provenance.pdf")
    app = build_app(inspector=provenance_inspector)
    (run_inspection,) = [
        event.fn for event in app.fns.values() if event.name == "run_from_interface"
    ]

    list(run_inspection(str(source), "subsidy_application", "gemini", True))
    pages = sorted(path.name for path in root.rglob("page-*.png"))
    assert pages == ["page-01.png", "page-02.png", "page-03.png"]

    delete_files_created_by_app(app, 600)
    assert len(list(root.rglob("page-*.png"))) == 3

    delete_files_created_by_app(app, None)
    assert list(root.rglob("page-*.png")) == []


def test_only_trustworthy_locations_get_a_drawn_highlight(tmp_path: Path) -> None:
    *_, view, _selector, _detail, _preview = _run_provenance_demo(tmp_path)

    _, verified_preview = select_provenance_field_callback(view, "program_name")
    _, ambiguous_preview = select_provenance_field_callback(view, "declared_total")

    assert verified_preview is not None
    assert ambiguous_preview is not None
    assert Path(verified_preview).name.startswith("evidence-")
    assert Path(ambiguous_preview).name.startswith("page-")


def test_additional_fields_are_named_by_their_document_label(tmp_path: Path) -> None:
    *_, view, selector, _detail, _preview = _run_provenance_demo(tmp_path)

    labels = {value: label for label, value in selector["choices"]}
    detail, _ = select_provenance_field_callback(
        view, "additional_fields.0.located_value"
    )

    assert labels["additional_fields.0.located_value"].startswith("其他欄位：附件金額")
    assert "其他欄位：附件金額" in detail


def test_provenance_panel_escapes_model_supplied_text(tmp_path: Path) -> None:
    view = build_provenance_view(
        InspectionArtifacts(
            bundle=InspectionBundle(
                provider="gemini",
                model="m",
                source_file_name="x.png",
                page_count=1,
                elapsed_ms=0,
                extraction=Receipt(
                    merchant_name=LocatedValue(
                        value="<script>alert(1)</script>",
                        page_number=1,
                        evidence_text='<img src=x onerror="alert(2)">',
                    )
                ),
                review_report=inspect_extraction(Receipt()),
                provenance=resolve_provenance(
                    Receipt(
                        merchant_name=LocatedValue(
                            value="<script>alert(1)</script>",
                            page_number=1,
                            evidence_text='<img src=x onerror="alert(2)">',
                        )
                    ),
                    DocumentTextLayer(pages=(PageTextLayer(page_number=1),)),
                ),
            ),
            pages=(),
        ),
        tmp_path / "run",
    )

    detail, preview = select_provenance_field_callback(view, "merchant_name")

    assert "<script>" not in detail
    assert "<img" not in detail
    assert "&lt;script&gt;" in detail
    assert preview is None
    assert "只顯示文字結果" in detail


def test_unknown_or_missing_selection_renders_a_safe_placeholder(tmp_path: Path) -> None:
    *_, view, _selector, _detail, _preview = _run_provenance_demo(tmp_path)

    for missing_view, missing_field in (
        (None, "program_name"),
        (view, None),
        (view, "not.a.real.field"),
    ):
        detail, preview = select_provenance_field_callback(missing_view, missing_field)

        assert "尚未選擇欄位" in detail
        assert preview is None


def test_expired_page_image_is_explained_instead_of_left_blank(tmp_path: Path) -> None:
    *_, view, _selector, _detail, _preview = _run_provenance_demo(tmp_path)
    for payload in view["previews"].values():
        Path(payload["path"]).unlink()

    detail, preview = select_provenance_field_callback(view, "program_name")

    assert preview is None
    assert "provenance-verified" in detail
    assert "已經清除" in detail
    assert "重新預檢" in detail


def test_bundle_without_provenance_leaves_the_panel_empty(tmp_path: Path) -> None:
    source = tmp_path / "receipt.png"
    source.write_bytes(b"not-read-by-fake")

    *_, view, selector, detail, preview = run_inspection_callback(
        str(source),
        "receipt",
        "openai",
        True,
        inspector=fake_inspector,
        export_root=tmp_path / "exports",
    )

    assert selector["choices"] == []
    assert selector["value"] is None
    assert "尚未選擇欄位" in detail
    assert preview is None
    assert view["fields"] == {}


def test_annotated_preview_keeps_the_page_readable(tmp_path: Path) -> None:
    page = tmp_path / "page.png"
    Image.new("RGB", (200, 300), "white").save(page)

    annotated = annotate_page_preview(page, (100.0, 200.0, 400.0, 300.0), tmp_path / "out.png")

    with Image.open(annotated) as image:
        image.load()
        pixels = image.convert("RGB")
    inside = pixels.getpixel((60, 75))
    outside = pixels.getpixel((10, 10))

    assert annotated.is_file()
    assert pixels.size == (200, 300)
    assert outside == (255, 255, 255)
    assert inside != (255, 255, 255)
    assert min(inside) > 180


def test_red_demo_result_leads_with_plain_language_actions(tmp_path: Path) -> None:
    source = tmp_path / "subsidy_red.png"
    source.write_bytes(b"not-read-by-fake")

    status, action_plan, extraction, checks, *_ = run_inspection_callback(
        str(source),
        "subsidy_application",
        "gemini",
        True,
        inspector=red_demo_inspector,
        export_root=tmp_path / "exports",
    )

    assert "先修正 4 項" in status
    assert "1 項需要人工確認" in status
    assert "先照這份清單處理" in action_plan
    assert "申請日期" in action_plan
    assert "逐字核對身分證字號" in action_plan
    assert "重新加總每筆補助明細" in action_plan
    assert "明細加總：1300；申報總額：1200" in action_plan
    assert "application_date" not in action_plan
    assert "applicants.0" not in action_plan
    assert ">申請人 1／證件類型<" in extraction
    assert ">日期格式<" in checks
