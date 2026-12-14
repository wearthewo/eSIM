"""The sample upload (/sample.xlsx): 30 fake eSIMs that pass every check."""

from __future__ import annotations

from app.core import pipeline, sheets
from app.core.validator import luhn_check_digit, luhn_ok


def test_sample_parses_and_validates_with_no_errors() -> None:
    parsed, report = pipeline.check_upload(sheets.build_sample(), "esim_sample_30.xlsx")
    assert sheets.SAMPLE_ROWS == 30
    assert len(parsed.records) == 30
    assert report.ok
    assert report.errors == [] and report.warnings == []
    assert len(report.valid) == 30


def test_sample_rows_are_clearly_fake() -> None:
    rows = sheets.sample_rows()
    iccids = [r[0] for r in rows]
    assert len(set(iccids)) == 30
    for row in rows:
        iccid, code, imsi, msisdn, name, plan, email = row
        assert iccid.startswith("89") and len(iccid) == 19 and luhn_ok(iccid)
        assert code.startswith("LPA:1$smdp.example.invalid$SAMPLE-")
        assert imsi.startswith("00101")  # the test network
        assert name.startswith("Sample Customer ")
        assert email.endswith("@example.com")
        assert plan and msisdn.startswith("+3069")


def test_sample_is_deterministic() -> None:
    assert sheets.build_sample() == sheets.build_sample()


def test_sample_iccids_do_not_clash_with_the_test_fixtures() -> None:
    from tests.conftest import synthetic_iccid

    fixtures = {synthetic_iccid(n) for n in range(1, 10_001)}
    assert fixtures.isdisjoint(r[0] for r in sheets.sample_rows())


def test_luhn_check_digit() -> None:
    for payload in ("899930000000000001", "8999000000000000", "7992739871"):
        assert luhn_ok(payload + luhn_check_digit(payload))
    assert luhn_check_digit("7992739871") == "3"  # the classic example
