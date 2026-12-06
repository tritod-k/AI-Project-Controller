"""Fail closed on retained bytes whose encoding cannot be verified."""

import hashlib
from pathlib import Path

import pytest
from tests.review.conftest import review_case as review_case
from tests.unit.test_r7_bootstrap_evidence import _setup_bootstrap_prep

from aipc.hardening.errors import SecretExposureError
from aipc.review.bootstrap import _scan_retained_bootstrap_bytes, build_bootstrap_evidence


def test_reject_undecodable_artifact_before_retention(tmp_path, review_case):
    context, receipt, log, *_ = _setup_bootstrap_prep(tmp_path, review_case)
    artifact = tmp_path / "fixture.txt"
    artifact.write_bytes(b"ordinary fixture\n" + bytes([255]))
    with pytest.raises(SecretExposureError):
        build_bootstrap_evidence(
            context=context,
            verification_receipt_path=receipt,
            test_log_path=log,
            extra_evidence={"fixture_log": artifact},
        )
    assert not Path(context.evidence_root).exists()


def test_python_bytes_literal_is_checked_even_when_source_text_is_clean():
    data = b'fixture = b"\\xff"\n'
    with pytest.raises(SecretExposureError):
        _scan_retained_bootstrap_bytes("fixture.py", data)


def test_valid_utf8_artifact_is_retained_byte_identically(tmp_path, review_case):
    context, receipt, log, *_ = _setup_bootstrap_prep(tmp_path, review_case)
    artifact = tmp_path / "fixture.txt"
    original = "ข้อมูลทดสอบ\r\n".encode()
    artifact.write_bytes(original)
    prepared = build_bootstrap_evidence(
        context=context,
        verification_receipt_path=receipt,
        test_log_path=log,
        extra_evidence={"fixture_log": artifact},
    )
    ref = next(item for item in prepared.evidence.items if item.evidence_id == "fixture_log")
    assert ref.path is not None
    retained = Path(prepared.evidence_root) / ref.path
    assert retained.read_bytes() == original
    indexed = next(item for item in prepared.evidence.artifacts if item.path == ref.path)
    assert indexed.sha256 == hashlib.sha256(original).hexdigest()
