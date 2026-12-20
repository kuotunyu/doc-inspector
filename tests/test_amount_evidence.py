"""A real quote can point at a different total than the extracted value."""
import pytest

from doc_inspector.rules import inspect_extraction
from doc_inspector.schemas import LocatedValue, Receipt, SubsidyApplication


@pytest.mark.parametrize(
    "model,field,label",
    [(Receipt, "total", "總計"), (Receipt, "subtotal", "小計"),
     (Receipt, "total", "Total"), (Receipt, "total", "GRAND TOTAL"),
     (Receipt, "total", "Ｔｏｔａｌ"), (Receipt, "subtotal", "Subtotal"),
     (Receipt, "subtotal", "sub total"),
     (SubsidyApplication, "declared_total", "申報總額"),
     (SubsidyApplication, "requested_amount", "申請金額")],
)
def test_conflicting_quote_needs_manual_review(model, field, label):
    value = LocatedValue(value="200", evidence_text=f"{label}：NT$1,200 元", page_number=1)
    report = inspect_extraction(model(**{field: value}))
    issues = [x for x in report.checks if x.rule_id == "amount.evidence_conflict"]
    assert len(issues) == 1
    assert issues[0].level == "yellow"
    assert issues[0].field_paths == [field]
    assert "1,200" not in issues[0].message


@pytest.mark.parametrize("text", [
    "總計：ＮＴ＄１，２００ 元", "合計 1200.00", "小計：200", "單價 200 數量 6",
    "Total: 1200", "Subtotal: 1250", "Tax Total: 1250", "Total due: 1250",
    "Total: 1250 1200", "Total: 1250 USD 15", "Total1250",
    "總計：1,200 折扣 100", "總計：1,2OO", "", None,
])
def test_equivalent_or_inconclusive_quotes_are_not_conflicts(text):
    report = inspect_extraction(Receipt(total=LocatedValue(value="1200", evidence_text=text)))
    assert not any(x.rule_id == "amount.evidence_conflict" for x in report.checks)
