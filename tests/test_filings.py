"""증권신고서 문서 수신/필드 추출, filings.json, 백필 예산, 청약 캘린더, enrich 통합.

All OpenDART HTTP is faked (the conftest network blocker would fail otherwise):
document zips are synthesized in memory and list.json/document.xml fetchers are
monkeypatched at the ``spac_hunter.sources.opendart`` module level.
"""

import argparse
import io
import json
import zipfile
from datetime import date, datetime, timedelta

import pytest

from spac_hunter import filings
from spac_hunter.constants import KST
from spac_hunter.domain.enrich import enrich_spac
from spac_hunter.domain.escrow import payment_date
from spac_hunter.filings import (
    backfill_filings,
    backfill_trust_rate_changes,
    build_ipo_calendar,
    extract_filing_fields,
    extract_trust_rate_change_fields,
    load_filings,
    save_filings,
)
from spac_hunter.output import write_outputs
from spac_hunter.sources import opendart

TODAY = date(2026, 6, 10)
NOW = datetime(2026, 6, 10, 18, 0, 0, tzinfo=KST)

SAMPLE_FILING_TEXT = (
    "제1부 모집 또는 매출에 관한 일반사항 "
    "모집 주식의 총수 6,000,000주 "
    "주당 확정공모가액 : 2,000원 "
    "청약기일 2026년 6월 15일 ~ 6월 16일 "
    "납입기일 : 2026년 6월 18일 "
    "예치기관 : 한국증권금융 "
    "예치(신탁)금액 : 12,000,000,000원 "
    "예치(신탁) 이자율 : 연 2.85%"
)


def make_document_zip(*bodies, encoding="cp949"):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for idx, body in enumerate(bodies):
            archive.writestr(f"2026060100000{idx}.xml", body.encode(encoding))
    return buffer.getvalue()


class FakeResponse:
    def __init__(self, content=b"", payload=None, status_code=200):
        self.content = content
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, responder):
        self.responder = responder
        self.get_calls = []

    def get(self, url, params=None, **kwargs):
        self.get_calls.append({"url": url, "params": dict(params or {})})
        return self.responder(url, dict(params or {}))


@pytest.fixture
def api_key(monkeypatch):
    monkeypatch.setenv("OPENDART_API_KEY", "test-key")


@pytest.fixture
def opendart_session(monkeypatch):
    def install(responder):
        session = FakeSession(responder)
        monkeypatch.setattr(opendart, "shared_session", lambda: session)
        return session

    return install


class TestFetchDocumentText:
    def test_cp949_zip_is_decoded_tag_stripped_and_normalized(self, api_key, opendart_session):
        body = "<SECTION-1><TITLE>모집 사항</TITLE><P>확정공모가액 :  2,000원</P></SECTION-1>"
        session = opendart_session(
            lambda url, params: FakeResponse(content=make_document_zip(body, encoding="cp949"))
        )

        text = opendart.fetch_document_text("20260601000001")

        assert "확정공모가액 : 2,000원" in text
        assert "<" not in text and ">" not in text
        assert "  " not in text  # whitespace collapsed
        call = session.get_calls[0]
        assert call["url"] == "https://opendart.fss.or.kr/api/document.xml"
        assert call["params"] == {"crtfc_key": "test-key", "rcept_no": "20260601000001"}

    def test_utf8_zip_is_decoded(self, api_key, opendart_session):
        body = "<BODY>예치기관 한국증권금융 청약기일 2026년 6월 15일</BODY>"
        opendart_session(
            lambda url, params: FakeResponse(content=make_document_zip(body, encoding="utf-8"))
        )

        text = opendart.fetch_document_text("20260601000001")

        assert "예치기관 한국증권금융" in text

    def test_multi_file_zip_concatenates_members(self, api_key, opendart_session):
        opendart_session(
            lambda url, params: FakeResponse(
                content=make_document_zip("<P>첫번째 본문</P>", "<P>두번째 본문</P>")
            )
        )

        text = opendart.fetch_document_text("20260601000001")

        assert "첫번째 본문" in text
        assert "두번째 본문" in text

    def test_error_xml_raises_with_status_and_message(self, api_key, opendart_session):
        error = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<result><status>020</status><message>조회 가능한 회수 초과</message></result>"
        )
        opendart_session(lambda url, params: FakeResponse(content=error.encode("utf-8")))

        with pytest.raises(RuntimeError, match="020.*조회 가능한 회수 초과"):
            opendart.fetch_document_text("20260601000001")

    def test_non_zip_non_xml_raises(self, api_key, opendart_session):
        opendart_session(lambda url, params: FakeResponse(content=b"\x00\x01garbage"))

        with pytest.raises(RuntimeError, match="비정상"):
            opendart.fetch_document_text("20260601000001")

    def test_without_key_raises(self, monkeypatch):
        monkeypatch.delenv("OPENDART_API_KEY", raising=False)
        with pytest.raises(RuntimeError, match="OPENDART_API_KEY"):
            opendart.fetch_document_text("20260601000001")


def list_payload(rows, status="000", total_page=1):
    return {
        "status": status,
        "message": "정상",
        "total_page": total_page,
        "list": rows,
    }


class TestFetchFilingList:
    def test_calendar_params_omit_corp_code_and_send_pblntf_ty(self, api_key, opendart_session):
        session = opendart_session(lambda url, params: FakeResponse(payload=list_payload([])))

        rows = opendart.fetch_filing_list(date(2026, 5, 11), TODAY, pblntf_ty="C")

        assert rows == []
        call = session.get_calls[0]
        assert call["url"] == "https://opendart.fss.or.kr/api/list.json"
        assert call["params"] == {
            "crtfc_key": "test-key",
            "bgn_de": "20260511",
            "end_de": "20260610",
            "page_no": "1",
            "page_count": "100",
            "pblntf_ty": "C",
        }

    def test_corp_code_param_is_sent_when_given(self, api_key, opendart_session):
        session = opendart_session(
            lambda url, params: FakeResponse(payload=list_payload([{"rcept_no": "1"}]))
        )

        rows = opendart.fetch_filing_list(date(2024, 1, 1), TODAY, corp_code="00999999")

        assert rows == [{"rcept_no": "1"}]
        assert session.get_calls[0]["params"]["corp_code"] == "00999999"
        assert "pblntf_ty" not in session.get_calls[0]["params"]

    def test_status_013_returns_empty(self, api_key, opendart_session):
        payload = {"status": "013", "message": "조회된 데이타가 없습니다."}
        opendart_session(lambda url, params: FakeResponse(payload=payload))
        assert opendart.fetch_filing_list(date(2026, 5, 11), TODAY) == []

    def test_error_status_raises(self, api_key, opendart_session):
        opendart_session(
            lambda url, params: FakeResponse(payload={"status": "020", "message": "회수 초과"})
        )
        with pytest.raises(RuntimeError, match="020.*회수 초과"):
            opendart.fetch_filing_list(date(2026, 5, 11), TODAY)

    def test_pagination_capped_at_three_pages(self, api_key, opendart_session):
        def responder(url, params):
            page = int(params["page_no"])
            return FakeResponse(payload=list_payload([{"rcept_no": str(page)}], total_page=5))

        session = opendart_session(responder)
        rows = opendart.fetch_filing_list(date(2026, 5, 11), TODAY)

        assert [call["params"]["page_no"] for call in session.get_calls] == ["1", "2", "3"]
        assert [row["rcept_no"] for row in rows] == ["1", "2", "3"]

    def test_without_key_raises(self, monkeypatch):
        monkeypatch.delenv("OPENDART_API_KEY", raising=False)
        with pytest.raises(RuntimeError, match="OPENDART_API_KEY"):
            opendart.fetch_filing_list(date(2026, 5, 11), TODAY)


class TestExtractFilingFields:
    def test_full_sample_document_extracts_every_field(self):
        fields = extract_filing_fields(SAMPLE_FILING_TEXT)
        assert fields == {
            "ipoPrice": 2000,
            "offeringShares": 6_000_000,
            "escrowAmount": 12_000_000_000,
            "escrowRatePct": 2.85,
            "escrowAgent": "한국증권금융",
            "subscriptionStart": "2026-06-15",
            "subscriptionEnd": "2026-06-16",
            "paymentDate": "2026-06-18",
            "parseWarnings": [],
        }

    def test_ipo_price_mode_wins_over_minority_value(self):
        text = "모집가액 2,000원 공모가액 3,000원 확정공모가액 2,000원"
        fields = extract_filing_fields(text)
        assert fields["ipoPrice"] == 2000

    def test_ipo_price_invalid_unit_or_range_is_rejected_with_warning(self):
        for text in ("공모가액 1,250원", "공모가액 70,000원", "공모가액 300원"):
            fields = extract_filing_fields(text)
            assert fields["ipoPrice"] is None
            assert any(warning.startswith("ipoPrice: 검증 탈락") for warning in fields["parseWarnings"])

    def test_ipo_price_missing_pattern_warns(self):
        fields = extract_filing_fields("관련 문구 없음")
        assert fields["ipoPrice"] is None
        assert "ipoPrice: 패턴 미발견" in fields["parseWarnings"]

    def test_escrow_rate_variants(self):
        assert extract_filing_fields("예치 이자율 : 연 2.85%")["escrowRatePct"] == 2.85
        assert extract_filing_fields("신탁이자율 1.5 %")["escrowRatePct"] == 1.5
        assert extract_filing_fields("예치이율 3.2%")["escrowRatePct"] == 3.2
        assert extract_filing_fields("이자율: 연 2.0%")["escrowRatePct"] == 2.0

    def test_escrow_rate_out_of_band_is_rejected(self):
        for text in ("예치 이자율 연 9.5%", "예치 이자율 0%"):
            fields = extract_filing_fields(text)
            assert fields["escrowRatePct"] is None
            assert any(
                warning.startswith("escrowRatePct: 검증 탈락") for warning in fields["parseWarnings"]
            )

    def test_escrow_amount_minimum_one_hundred_million(self):
        assert (
            extract_filing_fields("예치(신탁)금액 : 10,000,000,000원")["escrowAmount"]
            == 10_000_000_000
        )
        small = extract_filing_fields("신탁금액 50,000,000원")
        assert small["escrowAmount"] is None
        assert any(w.startswith("escrowAmount: 검증 탈락") for w in small["parseWarnings"])

    def test_escrow_agent_is_cleaned_of_following_fields(self):
        text = "예치기관 : 한국증권금융 예치(신탁)금액 : 12,000,000,000원"
        assert extract_filing_fields(text)["escrowAgent"] == "한국증권금융"

    def test_escrow_agent_recovers_bank_from_sentence(self):
        text = "공모자금은 (주)국민은행에 예치하고, 해당 예치금은 합병 완료 전 인출하지 않습니다."
        assert extract_filing_fields(text)["escrowAgent"] == "국민은행"

    def test_escrow_agent_rejects_generic_fragment(self):
        fields = extract_filing_fields("예치기관 등에 관한 사항은 본 신고서를 참고하시기 바랍니다.")
        assert fields["escrowAgent"] is None
        assert "escrowAgent: 기관명 미확인" in fields["parseWarnings"]

    def test_escrow_agent_missing_warns(self):
        fields = extract_filing_fields("기관 정보 없음")
        assert fields["escrowAgent"] is None
        assert "escrowAgent: 패턴 미발견" in fields["parseWarnings"]

    def test_offering_shares_validation(self):
        assert extract_filing_fields("모집주식의 총수 6,000,000주")["offeringShares"] == 6_000_000
        assert extract_filing_fields("공모 주식수 : 250,000 주")["offeringShares"] == 250_000
        small = extract_filing_fields("모집주식수 50,000주")
        assert small["offeringShares"] is None
        assert any(w.startswith("offeringShares: 검증 탈락") for w in small["parseWarnings"])

    def test_subscription_korean_range_inherits_year(self):
        fields = extract_filing_fields("청약기일 2026년 6월 15일 ~ 6월 16일")
        assert (fields["subscriptionStart"], fields["subscriptionEnd"]) == ("2026-06-15", "2026-06-16")

    def test_subscription_dotted_range(self):
        fields = extract_filing_fields("청약기일: 2026.06.15 ~ 2026.06.16")
        assert (fields["subscriptionStart"], fields["subscriptionEnd"]) == ("2026-06-15", "2026-06-16")

    def test_subscription_iso_single_date_sets_both_ends(self):
        fields = extract_filing_fields("청약기일 2026-06-15")
        assert (fields["subscriptionStart"], fields["subscriptionEnd"]) == ("2026-06-15", "2026-06-15")

    def test_subscription_range_with_weekday_parentheses(self):
        fields = extract_filing_fields("청약기일 2026년 6월 15일(월) ~ 2026년 6월 16일(화)")
        assert (fields["subscriptionStart"], fields["subscriptionEnd"]) == ("2026-06-15", "2026-06-16")

    def test_subscription_invalid_date_warns(self):
        fields = extract_filing_fields("청약기일 2026년 13월 40일")
        assert fields["subscriptionStart"] is None
        assert "subscriptionStart: 날짜 검증 탈락" in fields["parseWarnings"]

    def test_payment_date_formats(self):
        assert extract_filing_fields("납입기일 : 2026년 6월 18일")["paymentDate"] == "2026-06-18"
        assert extract_filing_fields("납입기일 2026.06.18")["paymentDate"] == "2026-06-18"

    def test_empty_text_yields_all_nones_and_warnings(self):
        fields = extract_filing_fields("")
        for key in filings.FIELD_KEYS:
            assert fields[key] is None
        assert len(fields["parseWarnings"]) >= 6


class TestExtractTrustRateChangeFields:
    def test_changed_rate_and_labeled_start_date(self):
        text = (
            "주요사항보고서 신탁계약내용변경 "
            "변경 전 이자율 연 3.50% 변경 후 이자율 연 2.75% "
            "변경일 2025년 6월 11일"
        )

        fields = extract_trust_rate_change_fields(text, filing_date="2025-06-10")

        assert fields["ratePct"] == 2.75
        assert fields["startDate"] == "2025-06-11"
        assert fields["parseWarnings"] == []

    def test_filing_date_is_used_when_effective_date_is_missing(self):
        fields = extract_trust_rate_change_fields("변경 후 신탁이자율 연 2.65%", filing_date="2025-06-10")

        assert fields["ratePct"] == 2.65
        assert fields["startDate"] == "2025-06-10"

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            (
                # 한국제13호스팩 2024-11-07
                "기업인수목적회사의 예치ㆍ신탁계약 내용 변경 1. 변경 내용 - 예치이자율 변경 "
                "(변경전: 3.75%, 변경후: 3.10%) - 예치금액 변경 (변경전: 8,000,000,000원, "
                "변경후: 8,254,495,357원) 2. 변경 사유 기존 예치계약 만기 도래에 따른 공모자금 재예치 "
                "3. 변경 일자 2024-11-07",
                (3.1, 3.75, 8_000_000_000, 8_254_495_357, "2024-11-07"),
            ),
            (
                # 교보13호스팩 2023-10-31
                "1. 변경 내용 1. 표면금리 : - 변경 전 : 4.50% - 변경 후 : 4.10% 2. 예치금액 - "
                "변경전: 7,600,000,000원 - 변경후: 7,883,200,000원 2. 변경 사유 예치계약 만기 도래에 "
                "따른 공모자금 재예치의 건 3. 변경 일자 2023-10-30",
                (4.1, 4.5, 7_600_000_000, 7_883_200_000, "2023-10-30"),
            ),
            (
                # 한국제13호스팩 2025-11-07 (괄호형 금액, '원' 생략)
                "- 예치이자율 변경 (변경전: 3.10%, 변경후: 2.25%) -예치금액 (변경전: 8,254,495,357) "
                "(변경후: 8,470,977,763) 3. 변경 일자 2025-11-07",
                (2.25, 3.1, 8_254_495_357, 8_470_977_763, "2025-11-07"),
            ),
            (
                "구분 변경전 변경후 예치이율 3.75% 3.10% 예치금액 8,000,000,000원 8,254,495,357원 "
                "변경일자 2024년 11월 07일",
                (3.1, 3.75, 8_000_000_000, 8_254_495_357, "2024-11-07"),
            ),
        ],
    )
    def test_before_rate_and_escrow_amounts(self, text, expected):
        fields = extract_trust_rate_change_fields(text, filing_date="2025-12-31")

        assert (
            fields["ratePct"],
            fields["rateBeforePct"],
            fields["amountBefore"],
            fields["amountAfter"],
            fields["startDate"],
        ) == expected
        assert fields["parseWarnings"] == []

    @pytest.mark.parametrize(
        ("text", "maturity", "term"),
        [
            # 교보15호: 계약 체결일·만기일 명시
            ("변경 전 : 3.30% 변경 후 : 2.88% 3. 변경 일자 2025-12-01 4. 기타 투자판단에 참고할 사항 "
             "- 계약 체결일 : 2025-12-01 - 계약 만기일 : 2026-11-29", "2026-11-29", None),
            # 신한제10호: 슬래시 표기
            ("변경 후 : 3.45% 3. 변경 일자 2024-11-08 계약체결일 : 2024/11/08 계약만기일 : 2025/02/08",
             "2025-02-08", None),
            # 엔에이치26호: 만기 상품 날짜
            ("변경 후 : 3.30% 3. 변경 일자 2024-11-27 - 본 예치는 2025년 9월30일 만기 상품으로 "
             "계약기간 전 인출 시 예치이자율은 변동 될 수 있습니다.", "2025-09-30", None),
            # 엔에이치24호: 연도 생략 -> 시작일 이후 첫 8월 31일
            ("변경 후 : 3.30% 3. 변경 일자 2024-11-27 - 본 예치는 8월31일 만기 상품으로", "2025-08-31", None),
            # 삼성7호: 만기 변경 전/후 (변경 전 설명의 '만기는 6개월'은 무시)
            ("3. 만기 - 변경 전 : 6개월 - 변경 후 : 3개월 3. 변경 일자 2025-04-25 - 본 계약은 3개월 만기 상품"
             "(변경 전 특정금전신탁 만기는 6개월)으로", None, 3),
            ("변경 후 : 4.00% 3. 변경 일자 2023-12-15 - 본 예치는 1년 만기(6개월 연동) 상품으로", None, 12),
            ("2. 변경 사유 기존 예치계약 만기 도래에 따른 공모자금 재예치 3. 변경 일자 2024-06-28",
             None, None),
        ],
    )
    def test_new_contract_maturity_and_term(self, text, maturity, term):
        fields = extract_trust_rate_change_fields(text)
        assert (fields["maturityDate"], fields["termMonths"]) == (maturity, term)

    def test_implausible_amount_jump_is_dropped(self):
        fields = extract_trust_rate_change_fields(
            "변경 전 : 3.00% 변경 후 : 2.80% 예치금액 변경 전 : 7,000,000,000원 변경 후 : 70,000,000,000원"
        )
        assert (fields["amountBefore"], fields["amountAfter"]) == (None, None)
        assert any("amount" in warning for warning in fields["parseWarnings"])

    def test_body_date_beats_filing_date_when_label_is_missing(self):
        text = "기업인수목적회사의예치ㆍ신탁계약내용변경 (2025.12.18) 변경 후 2.92% 3. 2025-12-17"
        fields = extract_trust_rate_change_fields(text, filing_date="2025-12-18")

        assert fields["ratePct"] == 2.92
        assert fields["startDate"] == "2025-12-17"


class TestFilingsStore:
    def test_save_load_round_trip(self, tmp_path):
        path = tmp_path / "filings.json"
        store = {
            "filings": {"000001": {"receiptNo": "20240105000123", "ipoPrice": 2000}},
            "calendarDocs": {"20260601000001": {"ipoPrice": 2000, "extractedAt": NOW.isoformat()}},
        }

        save_filings(store, NOW, path=path)
        loaded = load_filings(path=path)

        assert loaded == store
        raw = json.loads(path.read_text(encoding="utf-8"))
        assert raw["updatedAt"] == NOW.isoformat()
        assert list(raw.keys()) == ["updatedAt", "filings", "calendarDocs"]

    def test_unchanged_content_keeps_updated_at_and_file(self, tmp_path):
        """추출값이 그대로인 재실행은 updatedAt만 바뀐 커밋을 만들지 않는다."""
        path = tmp_path / "filings.json"
        store = {"filings": {"000001": {"receiptNo": "20240105000123", "ipoPrice": 2000}}, "calendarDocs": {}}
        save_filings(store, NOW, path=path)
        before = path.read_bytes()
        mtime = path.stat().st_mtime_ns

        save_filings(load_filings(path=path), NOW + timedelta(days=1), path=path)

        assert path.read_bytes() == before
        assert path.stat().st_mtime_ns == mtime
        assert json.loads(before)["updatedAt"] == NOW.isoformat()

    def test_changed_content_moves_updated_at(self, tmp_path):
        path = tmp_path / "filings.json"
        save_filings({"filings": {}, "calendarDocs": {}}, NOW, path=path)
        later = NOW + timedelta(days=1)

        save_filings({"filings": {"000001": {"ipoPrice": 2000}}, "calendarDocs": {}}, later, path=path)

        raw = json.loads(path.read_text(encoding="utf-8"))
        assert raw["updatedAt"] == later.isoformat()
        assert raw["filings"] == {"000001": {"ipoPrice": 2000}}

    def test_missing_file_returns_empty_store(self, tmp_path):
        assert load_filings(path=tmp_path / "missing.json") == {"filings": {}, "calendarDocs": {}}

    def test_corrupt_or_wrong_shape_falls_back_to_empty(self, tmp_path):
        broken = tmp_path / "broken.json"
        broken.write_text("{not json", encoding="utf-8")
        assert load_filings(path=broken) == {"filings": {}, "calendarDocs": {}}

        wrong_type = tmp_path / "list.json"
        wrong_type.write_text("[1, 2, 3]", encoding="utf-8")
        assert load_filings(path=wrong_type) == {"filings": {}, "calendarDocs": {}}

        partial = tmp_path / "partial.json"
        partial.write_text('{"filings": "oops", "calendarDocs": null}', encoding="utf-8")
        assert load_filings(path=partial) == {"filings": {}, "calendarDocs": {}}

    def test_load_sanitizes_cached_escrow_agent_fragments(self, tmp_path):
        path = tmp_path / "filings.json"
        path.write_text(
            json.dumps(
                {
                    "filings": {
                        "000001": {"escrowAgent": "금 액 보통예금 국민은행 1"},
                        "000002": {"escrowAgent": "등에"},
                    },
                    "calendarDocs": {},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        loaded = load_filings(path=path)

        assert loaded["filings"]["000001"]["escrowAgent"] == "국민은행"
        assert loaded["filings"]["000002"]["escrowAgent"] is None


def filing_row(rcept_no="20240105000123", report_nm="투자설명서", rcept_dt="20240105"):
    return {"rcept_no": rcept_no, "report_nm": report_nm, "rcept_dt": rcept_dt}


@pytest.fixture
def backfill_env(monkeypatch):
    """Patch the opendart fetchers; returns the recorded list/document call logs."""
    calls = {"list": [], "doc": []}

    def install(corp_map=None, list_rows=None, doc_text=SAMPLE_FILING_TEXT):
        corp_map = corp_map if corp_map is not None else {"000001": "00999991", "000002": "00999992"}
        monkeypatch.setattr(opendart, "load_corp_code_map", lambda *a, **k: corp_map)

        def fake_list(bgn_de, end_de, corp_code=None, pblntf_ty=None, **kwargs):
            calls["list"].append(
                {"bgn_de": bgn_de, "end_de": end_de, "corp_code": corp_code, "pblntf_ty": pblntf_ty}
            )
            if isinstance(list_rows, Exception):
                raise list_rows
            if callable(list_rows):
                return list_rows(corp_code)
            return list_rows if list_rows is not None else [filing_row()]

        def fake_doc(receipt_no):
            calls["doc"].append(receipt_no)
            if isinstance(doc_text, Exception):
                raise doc_text
            return doc_text

        monkeypatch.setattr(opendart, "fetch_filing_list", fake_list)
        monkeypatch.setattr(opendart, "fetch_document_text", fake_doc)
        monkeypatch.setattr(filings.dart, "fetch_dart_trust_rate_change_disclosures", lambda *a, **k: [])
        monkeypatch.setattr(
            filings.dart,
            "fetch_dart_document_text",
            lambda receipt_no: pytest.fail(f"DART document fetch was not expected: {receipt_no}"),
        )
        return calls

    return install


class TestBackfillFilings:
    def test_extracts_and_stores_entry_with_metadata(self, backfill_env):
        calls = backfill_env(corp_map={"000001": "00999991"})
        store = {"filings": {}, "calendarDocs": {}}

        used, errors = backfill_filings(
            store, [{"code": "000001", "name": "테스트1호스팩"}], {"000001": None}, 10,
            today=TODAY, now=NOW,
        )

        assert (used, errors) == (1, {})
        assert calls["doc"] == ["20240105000123"]
        entry = store["filings"]["000001"]
        assert entry["receiptNo"] == "20240105000123"
        assert entry["reportName"] == "투자설명서"
        assert entry["filingDate"] == "2024-01-05"
        assert entry["url"] == "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20240105000123"
        assert entry["ipoPrice"] == 2000
        assert entry["escrowRatePct"] == 2.85
        assert entry["subscriptionStart"] == "2026-06-15"
        assert entry["extractedAt"] == NOW.isoformat()
        assert entry["parseWarnings"] == []

    def test_budget_limits_document_requests(self, backfill_env):
        corp_map = {f"00000{i}": f"0099999{i}" for i in range(1, 6)}
        calls = backfill_env(
            corp_map=corp_map,
            list_rows=lambda corp_code: [filing_row(rcept_no=f"2024010500{corp_code[-3:]}")],
        )
        items = [{"code": f"00000{i}", "name": f"테스트{i}호스팩"} for i in range(1, 6)]
        store = {"filings": {}, "calendarDocs": {}}

        used, errors = backfill_filings(store, items, {}, 2, today=TODAY, now=NOW)

        assert used == 2
        assert len(calls["doc"]) == 2
        assert len(calls["list"]) == 2  # codes beyond the budget are not even listed
        assert set(store["filings"]) == {"000001", "000002"}

    def test_existing_entries_are_skipped(self, backfill_env):
        calls = backfill_env()
        store = {"filings": {"000001": {"receiptNo": None, "parseWarnings": ["x"]}}, "calendarDocs": {}}
        items = [{"code": "000001", "name": "기존스팩"}, {"code": "000002", "name": "신규스팩"}]

        used, _ = backfill_filings(store, items, {}, 10, today=TODAY, now=NOW)

        assert used == 1
        assert len(calls["list"]) == 1  # only 000002
        assert store["filings"]["000001"] == {"receiptNo": None, "parseWarnings": ["x"]}

    def test_prefers_prospectus_then_latest_receipt(self, backfill_env):
        rows = [
            filing_row(rcept_no="20240110000009", report_nm="증권신고서(지분증권)"),
            filing_row(rcept_no="20240105000001", report_nm="투자설명서"),
            filing_row(rcept_no="20240106000002", report_nm="[기재정정]투자설명서"),
        ]
        backfill_env(corp_map={"000001": "00999991"}, list_rows=rows)
        store = {"filings": {}, "calendarDocs": {}}

        backfill_filings(store, [{"code": "000001", "name": "스팩"}], {}, 10, today=TODAY, now=NOW)

        assert store["filings"]["000001"]["receiptNo"] == "20240106000002"

    def test_registration_statement_used_when_no_prospectus(self, backfill_env):
        rows = [
            filing_row(rcept_no="20240103000001", report_nm="증권신고서(지분증권)"),
            filing_row(rcept_no="20240104000002", report_nm="사업보고서"),
        ]
        backfill_env(corp_map={"000001": "00999991"}, list_rows=rows)
        store = {"filings": {}, "calendarDocs": {}}

        backfill_filings(store, [{"code": "000001", "name": "스팩"}], {}, 10, today=TODAY, now=NOW)

        assert store["filings"]["000001"]["receiptNo"] == "20240103000001"

    def test_no_candidate_saves_null_entry_without_doc_request(self, backfill_env):
        calls = backfill_env(corp_map={"000001": "00999991"}, list_rows=[filing_row(report_nm="사업보고서")])
        store = {"filings": {}, "calendarDocs": {}}

        used, errors = backfill_filings(
            store, [{"code": "000001", "name": "스팩"}], {}, 10, today=TODAY, now=NOW
        )

        assert (used, errors) == (0, {})
        assert calls["doc"] == []
        entry = store["filings"]["000001"]
        assert entry["receiptNo"] is None
        assert entry["ipoPrice"] is None
        assert entry["parseWarnings"] == ["증권신고서/투자설명서 미발견"]

    def test_document_failure_still_saves_entry_with_warning(self, backfill_env):
        backfill_env(corp_map={"000001": "00999991"}, doc_text=RuntimeError("문서 없음"))
        store = {"filings": {}, "calendarDocs": {}}

        used, errors = backfill_filings(
            store, [{"code": "000001", "name": "스팩"}], {}, 10, today=TODAY, now=NOW
        )

        assert (used, errors) == (1, {})
        entry = store["filings"]["000001"]
        assert entry["receiptNo"] == "20240105000123"
        assert entry["ipoPrice"] is None
        assert entry["parseWarnings"] == ["문서 추출 실패: 문서 없음"]

    def test_listing_date_window_and_fallback_window(self, backfill_env):
        calls = backfill_env(corp_map={"000001": "00999991", "000002": "00999992"})
        listing = date(2024, 3, 15)
        items = [{"code": "000001", "name": "가스팩"}, {"code": "000002", "name": "나스팩"}]
        store = {"filings": {}, "calendarDocs": {}}

        backfill_filings(store, items, {"000001": listing}, 10, today=TODAY, now=NOW)

        assert calls["list"][0]["bgn_de"] == listing - timedelta(days=180)
        assert calls["list"][0]["end_de"] == listing + timedelta(days=30)
        assert calls["list"][1]["bgn_de"] == TODAY - timedelta(days=365 * 4)
        assert calls["list"][1]["end_de"] == TODAY

    def test_unknown_corp_code_is_skipped(self, backfill_env):
        calls = backfill_env(corp_map={})
        store = {"filings": {}, "calendarDocs": {}}

        used, errors = backfill_filings(
            store, [{"code": "000001", "name": "스팩"}], {}, 10, today=TODAY, now=NOW
        )

        assert (used, errors) == (0, {})
        assert calls["list"] == []
        assert store["filings"] == {}

    def test_list_failure_records_error_and_stops(self, backfill_env):
        calls = backfill_env(list_rows=RuntimeError("quota"))
        items = [{"code": "000001", "name": "가스팩"}, {"code": "000002", "name": "나스팩"}]
        store = {"filings": {}, "calendarDocs": {}}

        used, errors = backfill_filings(store, items, {}, 10, today=TODAY, now=NOW)

        assert used == 0
        assert errors == {"000001": "신고서 목록 조회 실패: quota"}
        assert len(calls["list"]) == 1  # the loop stops after the first failure
        assert store["filings"] == {}

    def test_zero_budget_is_a_noop(self, monkeypatch):
        def fail(*args, **kwargs):
            raise AssertionError("must not be called with zero budget")

        monkeypatch.setattr(opendart, "load_corp_code_map", fail)
        monkeypatch.setattr(opendart, "fetch_filing_list", fail)
        store = {"filings": {}, "calendarDocs": {}}

        assert backfill_filings(store, [{"code": "000001", "name": "스팩"}], {}, 0) == (0, {})
        assert store["filings"] == {}


class TestBackfillTrustRateChanges:
    def test_extracts_and_stores_unseen_change_disclosure(self, backfill_env):
        change_text = (
            "신탁계약내용변경 변경 전 이자율 연 3.50% "
            "변경 후 이자율 연 2.75% 변경일 2025년 6월 11일"
        )
        calls = backfill_env(
            corp_map={"000001": "00999991"},
            list_rows=[
                filing_row("20250610000001", "사업보고서", "20250610"),
                filing_row("20250611000002", "주요사항보고서(신탁계약내용변경)", "20250611"),
            ],
            doc_text=change_text,
        )
        store = {"filings": {"000001": {"receiptNo": "20240105000123"}}, "calendarDocs": {}}

        used, errors = backfill_trust_rate_changes(
            store,
            [{"code": "000001", "name": "테스트1호스팩"}],
            {"000001": date(2024, 1, 2)},
            5,
            today=TODAY,
            now=NOW,
        )

        assert used == 1
        assert errors == {}
        assert calls["doc"] == ["20250611000002"]
        assert store["filings"]["000001"]["escrowRateChanges"] == [
            {
                "receiptNo": "20250611000002",
                "reportName": "주요사항보고서(신탁계약내용변경)",
                "filingDate": "2025-06-11",
                "url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20250611000002",
                "startDate": "2025-06-11",
                "ratePct": 2.75,
                "rateBeforePct": 3.5,
                "amountBefore": None,
                "amountAfter": None,
                "maturityDate": None,
                "termMonths": None,
                "parserVersion": filings.TRUST_RATE_CHANGE_PARSER_VERSION,
                "parseWarnings": [],
            }
        ]
        assert store["filings"]["000001"]["trustRateChangeScannedAt"] == NOW.isoformat()

    def test_existing_receipt_is_not_redownloaded(self, backfill_env):
        calls = backfill_env(
            corp_map={"000001": "00999991"},
            list_rows=[filing_row("20250611000002", "주요사항보고서(신탁계약내용변경)", "20250611")],
            doc_text="변경 후 이자율 연 2.75%",
        )
        store = {
            "filings": {
                "000001": {
                    "receiptNo": "20240105000123",
                    "escrowRateChanges": [
                        {
                            "receiptNo": "20250611000002",
                            "startDate": "2025-06-11",
                            "ratePct": 2.75,
                            "parserVersion": filings.TRUST_RATE_CHANGE_PARSER_VERSION,
                        }
                    ],
                }
            },
            "calendarDocs": {},
        }

        used, errors = backfill_trust_rate_changes(
            store,
            [{"code": "000001", "name": "테스트1호스팩"}],
            {"000001": date(2024, 1, 2)},
            5,
            today=TODAY,
            now=NOW,
        )

        assert used == 0
        assert errors == {}
        assert calls["doc"] == []

    def test_stale_parser_version_receipt_is_redownloaded(self, backfill_env):
        calls = backfill_env(
            corp_map={"000001": "00999991"},
            list_rows=[filing_row("20250611000002", "주요사항보고서(신탁계약내용변경)", "20250611")],
            doc_text="변경 후 이자율 연 2.75% 변경일 2025년 6월 10일",
        )
        store = {
            "filings": {
                "000001": {
                    "receiptNo": "20240105000123",
                    "escrowRateChanges": [
                        {"receiptNo": "20250611000002", "startDate": "2025-06-11", "ratePct": 2.75}
                    ],
                }
            },
            "calendarDocs": {},
        }

        used, errors = backfill_trust_rate_changes(
            store,
            [{"code": "000001", "name": "테스트1호스팩"}],
            {"000001": date(2024, 1, 2)},
            5,
            today=TODAY,
            now=NOW,
        )

        assert used == 1
        assert errors == {}
        assert calls["doc"] == ["20250611000002"]
        assert store["filings"]["000001"]["escrowRateChanges"][0]["startDate"] == "2025-06-10"
        assert (
            store["filings"]["000001"]["escrowRateChanges"][0]["parserVersion"]
            == filings.TRUST_RATE_CHANGE_PARSER_VERSION
        )

    def test_public_dart_contract_change_is_backfilled(self, backfill_env, monkeypatch):
        calls = backfill_env(corp_map={})
        dart_docs = []

        monkeypatch.setattr(
            filings.dart,
            "fetch_dart_trust_rate_change_disclosures",
            lambda code, name, listing_date, today: [
                {
                    "date": "2025-12-18",
                    "title": "기업인수목적회사의예치ㆍ신탁계약내용변경",
                    "receiptNo": "20251218900249",
                    "url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20251218900249",
                }
            ],
        )

        def fake_dart_doc(receipt_no):
            dart_docs.append(receipt_no)
            return (
                "기업인수목적회사의 예치ㆍ신탁계약 내용 변경 "
                "변경 전 : 3.20% 변경 후 : 2.92% 3. 변경 일자 2025-12-17"
            )

        monkeypatch.setattr(filings.dart, "fetch_dart_document_text", fake_dart_doc)
        store = {"filings": {"487360": {"receiptNo": "20241210000275"}}, "calendarDocs": {}}

        used, errors = backfill_trust_rate_changes(
            store,
            [{"code": "487360", "name": "신한제14호스팩"}],
            {"487360": date(2024, 12, 23)},
            5,
            today=TODAY,
            now=NOW,
        )

        assert used == 1
        assert errors == {}
        assert calls["doc"] == []
        assert dart_docs == ["20251218900249"]
        assert store["filings"]["487360"]["escrowRateChanges"] == [
            {
                "receiptNo": "20251218900249",
                "reportName": "기업인수목적회사의예치ㆍ신탁계약내용변경",
                "filingDate": "2025-12-18",
                "url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20251218900249",
                "startDate": "2025-12-17",
                "ratePct": 2.92,
                "rateBeforePct": 3.2,
                "amountBefore": None,
                "amountAfter": None,
                "maturityDate": None,
                "termMonths": None,
                "parserVersion": filings.TRUST_RATE_CHANGE_PARSER_VERSION,
                "parseWarnings": [],
            }
        ]


def calendar_row(
    corp_code="11111111",
    corp_name="새로운제1호스팩",
    rcept_no="20260601000001",
    report_nm="증권신고서(지분증권)",
    rcept_dt="20260601",
):
    return {
        "corp_code": corp_code,
        "corp_name": corp_name,
        "rcept_no": rcept_no,
        "report_nm": report_nm,
        "rcept_dt": rcept_dt,
    }


@pytest.fixture
def calendar_env(monkeypatch):
    calls = {"list": [], "doc": []}

    def install(rows, doc_text=SAMPLE_FILING_TEXT):
        def fake_list(bgn_de, end_de, corp_code=None, pblntf_ty=None, **kwargs):
            calls["list"].append(
                {"bgn_de": bgn_de, "end_de": end_de, "corp_code": corp_code, "pblntf_ty": pblntf_ty}
            )
            return rows

        def fake_doc(receipt_no):
            calls["doc"].append(receipt_no)
            if isinstance(doc_text, Exception):
                raise doc_text
            return doc_text

        monkeypatch.setattr(opendart, "fetch_filing_list", fake_list)
        monkeypatch.setattr(opendart, "fetch_document_text", fake_doc)
        return calls

    return install


class TestBuildIpoCalendar:
    def test_filters_and_builds_enriched_entries(self, calendar_env):
        calls = calendar_env(
            [
                calendar_row(),
                calendar_row(corp_code="22222222", corp_name="일반제조회사", rcept_no="20260601000002"),
                calendar_row(corp_code="33333333", corp_name="다른스팩", report_nm="사업보고서"),
                calendar_row(corp_code="44444444", corp_name="기존 상장스팩", rcept_no="20260601000004"),
            ]
        )
        store = {"filings": {}, "calendarDocs": {}}

        entries, used = build_ipo_calendar(store, ["기존상장스팩"], 5, today=TODAY, now=NOW)

        assert used == 1
        assert calls["list"][0] == {
            "bgn_de": TODAY - timedelta(days=30),
            "end_de": TODAY,
            "corp_code": None,
            "pblntf_ty": "C",
        }
        assert len(entries) == 1
        entry = entries[0]
        assert entry["corpName"] == "새로운제1호스팩"
        assert entry["corpCode"] == "11111111"
        assert entry["reportName"] == "증권신고서(지분증권)"
        assert entry["receiptNo"] == "20260601000001"
        assert entry["url"] == "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20260601000001"
        assert entry["filingDate"] == "2026-06-01"
        assert entry["subscriptionStart"] == "2026-06-15"
        assert entry["subscriptionEnd"] == "2026-06-16"
        assert entry["paymentDate"] == "2026-06-18"
        assert entry["ipoPrice"] == 2000
        # 추출 결과는 receiptNo 기준으로 calendarDocs에 캐시된다.
        assert store["calendarDocs"]["20260601000001"]["extractedAt"] == NOW.isoformat()

    def test_english_spac_name_matches_case_insensitively(self, calendar_env):
        calendar_env([calendar_row(corp_name="ace spac partners", report_nm="투자설명서")])
        entries, _ = build_ipo_calendar({"filings": {}, "calendarDocs": {}}, [], 0, today=TODAY, now=NOW)
        assert [entry["corpName"] for entry in entries] == ["ace spac partners"]

    def test_legal_acquisition_purpose_name_matches(self, calendar_env):
        # 상장 전 스팩은 법인명이 "○○기업인수목적주식회사"로 신고되는 경우가 많다.
        calendar_env(
            [
                calendar_row(
                    corp_code="55555555",
                    corp_name="하나금융31호기업인수목적",
                    rcept_no="20260601000055",
                )
            ]
        )
        entries, _ = build_ipo_calendar({"filings": {}, "calendarDocs": {}}, [], 0, today=TODAY, now=NOW)
        assert [entry["corpName"] for entry in entries] == ["하나금융31호기업인수목적"]

    def test_latest_receipt_per_corp_code_wins(self, calendar_env):
        calendar_env(
            [
                calendar_row(rcept_no="20260601000001"),
                calendar_row(rcept_no="20260605000009", report_nm="[기재정정]증권신고서(지분증권)"),
            ]
        )
        entries, _ = build_ipo_calendar({"filings": {}, "calendarDocs": {}}, [], 0, today=TODAY, now=NOW)
        assert len(entries) == 1
        assert entries[0]["receiptNo"] == "20260605000009"

    def test_cached_docs_skip_extraction_and_budget(self, calendar_env):
        calls = calendar_env([calendar_row()])
        cached = {
            "ipoPrice": 2100,
            "subscriptionStart": "2026-06-20",
            "subscriptionEnd": "2026-06-21",
            "paymentDate": "2026-06-23",
            "parseWarnings": [],
            "extractedAt": (NOW - timedelta(days=5)).isoformat(),
        }
        store = {"filings": {}, "calendarDocs": {"20260601000001": dict(cached)}}

        entries, used = build_ipo_calendar(store, [], 5, today=TODAY, now=NOW)

        assert used == 0
        assert calls["doc"] == []
        assert entries[0]["ipoPrice"] == 2100
        assert entries[0]["subscriptionStart"] == "2026-06-20"

    def test_budget_zero_leaves_fields_none(self, calendar_env):
        calls = calendar_env([calendar_row()])
        entries, used = build_ipo_calendar({"filings": {}, "calendarDocs": {}}, [], 0, today=TODAY, now=NOW)

        assert (used, calls["doc"]) == (0, [])
        entry = entries[0]
        assert entry["ipoPrice"] is None
        assert entry["subscriptionStart"] is None

    def test_budget_caps_document_count(self, calendar_env):
        calls = calendar_env(
            [calendar_row(corp_code=f"{i}1111111", rcept_no=f"2026060100000{i}") for i in range(1, 4)]
        )
        entries, used = build_ipo_calendar({"filings": {}, "calendarDocs": {}}, [], 2, today=TODAY, now=NOW)

        assert used == 2
        assert len(calls["doc"]) == 2
        assert len(entries) == 3

    def test_stale_calendar_docs_are_pruned(self, calendar_env):
        calendar_env([calendar_row()])
        store = {
            "filings": {},
            "calendarDocs": {
                "20250101000001": {"ipoPrice": 2000, "extractedAt": (NOW - timedelta(days=61)).isoformat()},
                "20260520000002": {"ipoPrice": 2000, "extractedAt": (NOW - timedelta(days=5)).isoformat()},
                "20240101000003": {"ipoPrice": 2000, "extractedAt": "정상아님"},
            },
        }

        build_ipo_calendar(store, [], 0, today=TODAY, now=NOW)

        assert set(store["calendarDocs"]) == {"20260520000002"}

    def test_sorted_by_subscription_start_then_filing_date_desc(self, calendar_env):
        calendar_env(
            [
                calendar_row(corp_code="1AAAAAAA", rcept_no="20260601000001", rcept_dt="20260601"),
                calendar_row(corp_code="2BBBBBBB", rcept_no="20260605000002", rcept_dt="20260605"),
                calendar_row(corp_code="3CCCCCCC", rcept_no="20260603000003", rcept_dt="20260603"),
            ]
        )
        store = {
            "filings": {},
            "calendarDocs": {
                "20260601000001": {"subscriptionStart": "2026-06-20", "extractedAt": NOW.isoformat()},
                "20260603000003": {"subscriptionStart": "2026-06-10", "extractedAt": NOW.isoformat()},
            },
        }

        entries, _ = build_ipo_calendar(store, [], 0, today=TODAY, now=NOW)

        # 2026-06-20(청약) > 2026-06-05(신고서 접수일 fallback) > 2026-06-10(청약)... desc by key:
        assert [entry["receiptNo"] for entry in entries] == [
            "20260601000001",  # subscriptionStart 2026-06-20
            "20260603000003",  # subscriptionStart 2026-06-10
            "20260605000002",  # fallback filingDate 2026-06-05
        ]


def make_args():
    return argparse.Namespace(trust_rate=0.0, trust_rate_label="테스트 0.000%", liquidation_haircut=0)


FILING_ENTRY = {
    "receiptNo": "20240105000123",
    "reportName": "투자설명서",
    "filingDate": "2024-01-05",
    "url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20240105000123",
    "ipoPrice": 2100,
    "offeringShares": 6_000_000,
    "escrowAmount": 12_000_000_000,
    "escrowRatePct": 2.85,
    "escrowAgent": "한국증권금융",
    "subscriptionStart": "2023-12-18",
    "subscriptionEnd": "2023-12-19",
    "paymentDate": "2023-12-21",
    "extractedAt": "2026-06-10T18:00:00+09:00",
    "parseWarnings": [],
}


def enrich(filing=None, override=None):
    overrides = {"000001": override} if override else {}
    return enrich_spac(
        {"code": "000001", "name": "테스트1호스팩", "market": "KOSDAQ", "isin": None},
        {"listingDate": "2024-01-02"},
        {"price": 2000},
        [],
        overrides,
        make_args(),
        TODAY,
        [],
        {},
        filing=filing,
    )


class TestEnrichWithFiling:
    def test_filing_price_and_rate_are_adopted_with_sources(self):
        spac = enrich(filing=FILING_ENTRY)

        assert spac["ipoPrice"] == 2100
        assert spac["ipoPriceSource"] == "증권신고서(20240105000123)"
        assert spac["ratio"] == round(2000 / 2100, 4)
        assert spac["filing"] == FILING_ENTRY
        assert spac["liquidationValueSource"] == (
            "공모예치금+예상 이자(공시 예치이율, 신탁보수 0.1%p·원천징수 15.4% 차감, 수령 예정일까지)"
        )
        # 합병 미신청: 납입(2023-12-21)+31개월 = 2026-07-21 상장폐지 사유 -> 13일 뒤 상장폐지
        # -> 102일 뒤 잔여재산 분배. 청산기한(상장일+36개월)은 그대로 둔다.
        assert spac["liquidationDate"] == "2027-01-02"
        assert spac["expectedDelistingDate"] == "2026-08-03"
        assert spac["payoutDate"] == "2026-11-13"
        assert spac["payoutDateSource"].startswith(
            "합병 미신청: 납입+30개월 관리종목·1개월 뒤 상장폐지 사유(2026-07-21)"
        )
        assert spac["daysToPayout"] == (date(2026, 11, 13) - TODAY).days
        net = (0.0285 - 0.001) * (1 - 0.154)
        expected_trust = 2100
        for days in (366, 365, 327):  # 12개월마다 재예치, 2025-12-21 ~ 2026-11-13
            expected_trust *= 1 + net * days / 365
        assert spac["trustValuePerShare"] == round(expected_trust, 2)
        assert spac["annualizedReturn"] == round(
            ((expected_trust / 2000) ** (365 / spac["daysToPayout"]) - 1) * 100, 2
        )
        assert spac["valuationBasis"] == {
            "trustStartDate": "2023-12-21",
            "trustFeePct": 0.1,
            "trustFeeSource": "기본 가정",
            "interestTaxPct": 15.4,
            "rolloverMonths": 12,
            "escrowAmountsGross": False,
            "anchor": None,
        }
        assert spac["escrowRatePeriods"] == [
            {
                "startDate": "2023-12-21",
                "endDate": "2026-11-13",
                "ratePct": 2.85,
                "source": "증권신고서",
                "receiptNo": "20240105000123",
                "reportName": "투자설명서",
                "filingDate": "2024-01-05",
                "url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20240105000123",
            }
        ]

    def test_trust_contract_change_periods_drive_returns(self):
        filing = {
            **FILING_ENTRY,
            "escrowRateChanges": [
                {
                    "receiptNo": "20250611000002",
                    "reportName": "주요사항보고서(신탁계약내용변경)",
                    "filingDate": "2025-06-11",
                    "url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20250611000002",
                    "startDate": "2025-06-11",
                    "ratePct": 2.75,
                    "parseWarnings": [],
                }
            ],
        }

        spac = enrich(filing=filing)

        first = 1 + (0.0285 - 0.001) * 0.846 * 366 / 365  # 2023-12-21 ~ 2024-12-21 (재예치)
        first *= 1 + (0.0285 - 0.001) * 0.846 * 172 / 365  # ~ 2025-06-11 (변경 공시)
        second = 1
        for days in (365, 155):  # 2025-06-11 이후 12개월 재예치(2026-06-11) ~ 2026-11-13 수령
            second *= 1 + (0.0275 - 0.001) * 0.846 * days / 365
        assert spac["trustValuePerShare"] == round(2100 * first * second, 2)
        assert [period["ratePct"] for period in spac["escrowRatePeriods"]] == [2.85, 2.75]
        assert spac["escrowRatePeriods"][0]["endDate"] == "2025-06-10"
        assert spac["escrowRatePeriods"][1]["endDate"] == "2026-11-13"

    def test_disclosed_escrow_balance_anchors_the_estimate(self):
        filing = {
            **FILING_ENTRY,
            "ipoPrice": 2000,
            "offeringShares": 4_000_000,
            "escrowRatePct": 3.0,  # 신고서 본문 추출 오류(실제 최초 예치이율 3.75%)
            "subscriptionStart": "2023-11-01",
            "subscriptionEnd": "2023-11-02",
            "paymentDate": "2023-11-01",  # 추출 오류(청약개시일) -> 청약 종료 2영업일 뒤 2023-11-06
            "escrowRateChanges": [
                {
                    "receiptNo": "20241107900553",
                    "reportName": "기업인수목적회사의예치ㆍ신탁계약내용변경",
                    "filingDate": "2024-11-07",
                    "url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20241107900553",
                    "startDate": "2024-11-07",
                    "ratePct": 3.1,
                    "rateBeforePct": 3.75,
                    "amountBefore": 8_000_000_000,
                    "amountAfter": 8_254_495_357,
                },
                {
                    "receiptNo": "20251107900178",
                    "reportName": "기업인수목적회사의예치ㆍ신탁계약내용변경",
                    "filingDate": "2025-11-07",
                    "url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20251107900178",
                    "startDate": "2025-11-07",
                    "ratePct": 2.25,
                    "rateBeforePct": 3.1,
                    "amountBefore": 8_254_495_357,
                    "amountAfter": 8_470_977_763,
                },
            ],
        }

        # 보수 0%p는 공시 예치금에서 역산된다(예금형 한국제13호). overrides 없이도 같은 값.
        spac = enrich(filing=filing)
        assert spac["valuationBasis"]["trustFeePct"] == 0.0
        assert spac["valuationBasis"]["trustFeeSource"] == "공시 예치금 역산(1건)"

        anchor_value = 8_470_977_763 / 4_000_000
        # 실제 한국제13호: 납입 2023-11-06, 2026-06-18 상장폐지, 2026-09-30 분배 예정.
        assert spac["expectedDelistingDate"] == "2026-06-19"
        assert spac["payoutDate"] == "2026-09-29"
        # 2025-11-07 공시 잔액 -> 2026-09-29 수령(같은 예치 계약 안, 326일 단리)
        expected = anchor_value * (1 + 0.0225 * 0.846 * 326 / 365)
        assert spac["trustValuePerShare"] == round(expected, 2)
        assert spac["liquidationValueSource"].startswith("공시 예치금(2025-11-07)+예상 이자")
        assert "신탁보수 0%p" in spac["liquidationValueSource"]
        assert enrich(filing=filing, override={"trustFeePct": 0.2})["valuationBasis"]["trustFeeSource"] == (
            "overrides.json"
        )
        assert spac["valuationBasis"]["anchor"] == {
            "date": "2025-11-07",
            "valuePerShare": round(anchor_value, 4),
            "amount": 8_470_977_763,
            "shares": 4_000_000,
            "receiptNo": "20251107900178",
            "reportName": "기업인수목적회사의예치ㆍ신탁계약내용변경",
            "url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20251107900178",
        }
        # 최초 구간 이율은 첫 재예치 공시의 '변경 전' 이율로 보정한다.
        first = spac["escrowRatePeriods"][0]
        assert (first["startDate"], first["ratePct"], first["source"], first["receiptNo"]) == (
            "2023-11-06",
            3.75,
            "신탁계약내용변경(변경 전 이율)",
            "20241107900553",
        )

    def test_anchor_is_skipped_when_share_count_disagrees_with_escrow(self):
        filing = {
            **FILING_ENTRY,
            "offeringShares": 400_000,  # 추출 오류: 공모금액과 10배 차이
            "escrowRateChanges": [
                {
                    "receiptNo": "20241107900553",
                    "startDate": "2024-11-07",
                    "ratePct": 3.1,
                    "amountBefore": 12_000_000_000,
                    "amountAfter": 12_300_000_000,
                }
            ],
        }
        spac = enrich(filing=filing)
        assert spac["valuationBasis"]["anchor"] is None
        assert spac["liquidationValueSource"].startswith("공모예치금+예상 이자")

    def test_payout_overrides_and_lag_argument(self):
        spac = enrich(filing=FILING_ENTRY, override={"payoutDate": "2027-02-01"})
        assert spac["payoutDate"] == "2027-02-01"
        assert spac["payoutDateSource"] == "overrides.json"
        assert spac["daysToPayout"] == (date(2027, 2, 1) - TODAY).days

        args = make_args()
        args.payout_lag_days = 0
        spac = enrich_spac(
            {"code": "000001", "name": "테스트1호스팩", "market": "KOSDAQ", "isin": None},
            {"listingDate": "2024-01-02"},
            {"price": 2000},
            [],
            {},
            args,
            TODAY,
            [],
            {},
            filing=FILING_ENTRY,
        )
        assert spac["payoutDate"] == spac["expectedDelistingDate"] == "2026-08-03"

    def test_pending_merger_waits_for_the_36_month_deadline(self):
        spac = enrich(filing=FILING_ENTRY, override={"mergerStatus": "합병 신청"})
        # 납입 2023-12-21 + 36개월 = 2026-12-21 사유 -> +13일 상장폐지 -> +102일 분배
        assert spac["expectedDelistingDate"] == "2027-01-03"
        assert spac["payoutDate"] == "2027-04-15"
        assert spac["payoutDateSource"].startswith("합병 진행 중: 합병기한(납입+36개월)")

    def test_late_merger_withdrawal_and_dissolution_move_the_payout(self):
        def build(disclosures):
            return enrich_spac(
                {"code": "000001", "name": "테스트1호스팩", "market": "KOSDAQ", "isin": None},
                {"listingDate": "2024-01-02"},
                {"price": 2000},
                [],
                {},
                make_args(),
                TODAY,
                disclosures,
                {},
                filing=FILING_ENTRY,
            )

        withdrawn = build([
            {"date": "2025-10-01", "title": "주요사항보고서(회사합병결정)"},
            {"date": "2026-08-10", "title": "기업인수목적회사관련합병취소ㆍ부인사실발생"},
        ])
        # 30개월(2026-07-21) 뒤 철회 -> 철회 1개월 뒤 사유(교보15호: 7/31 철회 -> 9/2 사유)
        assert withdrawn["mergerStatus"] is None
        assert withdrawn["expectedDelistingDate"] == "2026-09-23"
        assert withdrawn["payoutDateSource"].startswith("합병 철회 1개월 뒤 상장폐지 사유(2026-09-10)")

        dissolved = build([{"date": "2026-06-05", "title": "주요사항보고서(해산사유발생)"}])
        assert dissolved["expectedDelistingDate"] == "2026-06-05"
        assert dissolved["payoutDate"] == "2026-09-15"


class TestPaymentDate:
    @pytest.mark.parametrize(
        ("filing", "expected"),
        [
            # 신고서 추출값이 청약개시일(추출 오류) -> 청약 종료 2영업일 뒤(한국제13호 실제 납입 2023-11-06)
            (
                {
                    "subscriptionStart": "2023-11-01",
                    "subscriptionEnd": "2023-11-02",
                    "paymentDate": "2023-11-01",
                },
                date(2023, 11, 6),
            ),
            # 금요일 청약 종료 -> 화요일 납입(교보15호)
            (
                {"subscriptionStart": "2023-11-23", "subscriptionEnd": "2023-11-24", "paymentDate": None},
                date(2023, 11, 28),
            ),
            (
                {
                    "subscriptionStart": "2023-12-18",
                    "subscriptionEnd": "2023-12-19",
                    "paymentDate": "2023-12-21",
                },
                date(2023, 12, 21),
            ),
            ({"paymentDate": "2023-12-21"}, date(2023, 12, 21)),
            ({}, None),
            (None, None),
        ],
    )
    def test_payment_date(self, filing, expected):
        assert payment_date(filing) == expected

    def test_override_price_beats_filing_and_omits_source(self):
        spac = enrich(filing=FILING_ENTRY, override={"ipoPrice": 3000})

        assert spac["ipoPrice"] == 3000
        assert "ipoPriceSource" not in spac
        assert spac["filing"] == FILING_ENTRY  # 임베드는 유지

    def test_invalid_filing_price_falls_back_to_default(self):
        filing = {**FILING_ENTRY, "ipoPrice": 2050}  # 100원 단위 아님
        spac = enrich(filing=filing)
        assert spac["ipoPrice"] == 2000
        assert "ipoPriceSource" not in spac

        filing = {**FILING_ENTRY, "ipoPrice": 60000}  # 상한 초과
        assert enrich(filing=filing)["ipoPrice"] == 2000

    def test_invalid_filing_rate_omits_liquidation_estimate(self):
        filing = {**FILING_ENTRY, "escrowRatePct": 9.5}
        spac = enrich(filing=filing)

        assert spac["liquidationValueSource"] is None
        assert spac["trustValuePerShare"] is None
        assert spac["expectedReturn"] is None
        assert spac["annualizedReturn"] is None

    def test_override_trust_value_keeps_priority_over_filing_rate(self):
        spac = enrich(filing=FILING_ENTRY, override={"trustValuePerShare": 2080})
        assert spac["trustValuePerShare"] == 2080
        assert spac["liquidationValueSource"] == "overrides.json 예치금"

    def test_override_liquidation_value_keeps_priority(self):
        spac = enrich(filing=FILING_ENTRY, override={"liquidationValuePerShare": 2120})
        assert spac["liquidationValuePerShare"] == 2120
        assert spac["liquidationValueSource"] == "overrides.json 청산분배금"
        assert spac["valuationBasis"] is None
        # 확정 분배금도 청산기한이 아니라 수령 예정일까지의 기간으로 연환산한다.
        assert spac["annualizedReturn"] == round(((2120 / 2000) ** (365 / spac["daysToPayout"]) - 1) * 100, 2)

    def test_null_extraction_entry_is_embedded_without_effects(self):
        filing = {
            "receiptNo": None,
            "reportName": None,
            "filingDate": None,
            "url": None,
            **{key: None for key in filings.FIELD_KEYS},
            "extractedAt": NOW.isoformat(),
            "parseWarnings": ["증권신고서/투자설명서 미발견"],
        }
        spac = enrich(filing=filing)

        assert spac["filing"] == filing
        assert spac["ipoPrice"] == 2000
        assert "ipoPriceSource" not in spac
        assert spac["liquidationValueSource"] is None

    def test_without_filing_output_is_unchanged(self):
        spac = enrich()

        assert "filing" not in spac
        assert "ipoPriceSource" not in spac
        assert spac["ipoPrice"] == 2000
        assert spac["liquidationValueSource"] is None


class TestCollectFilings:
    """cli.collect_filings: 키 없음 경로, 백필 우선 예산 분배(잔여 최대 5), 실패 내성."""

    ITEMS = [{"code": "000001", "name": "테스트1호스팩"}]
    KIND = {"테스트1호스팩": {"listingDate": "2024-01-02"}}

    def _patch_store(self, monkeypatch, store=None):
        from spac_hunter import cli

        store = store if store is not None else {"filings": {}, "calendarDocs": {}}
        saved = []
        monkeypatch.setattr(filings, "load_filings", lambda path=None: store)
        monkeypatch.setattr(
            filings, "save_filings", lambda st, at, path=None: saved.append((st, at))
        )
        monkeypatch.setattr(filings, "backfill_trust_rate_changes", lambda *a, **k: (0, {}))
        return cli, store, saved

    def test_without_key_reads_store_and_scans_public_trust_changes(self, monkeypatch):
        monkeypatch.delenv("OPENDART_API_KEY", raising=False)
        store = {"filings": {"000001": {"receiptNo": "1"}}, "calendarDocs": {}}
        cli, _, saved = self._patch_store(monkeypatch, store)
        captured = {}
        monkeypatch.setattr(
            filings, "backfill_filings", lambda *a, **k: pytest.fail("키 없이 백필 금지")
        )
        monkeypatch.setattr(
            filings,
            "backfill_trust_rate_changes",
            lambda st, items, listing_dates, budget, **k: captured.update(
                {"budget": budget, "listing_dates": listing_dates}
            )
            or (0, {}),
        )
        errors = {}

        entries, calendar = cli.collect_filings(
            argparse.Namespace(filing_doc_limit=10), self.ITEMS, self.KIND, GENERATED_AT, errors
        )

        assert entries == {"000001": {"receiptNo": "1"}}
        assert calendar is None
        assert captured == {"budget": 10, "listing_dates": {"000001": date(2024, 1, 2)}}
        assert saved == [(store, GENERATED_AT)]
        assert errors == {}

    def test_budget_split_backfill_first_calendar_capped_at_five(self, api_key, monkeypatch):
        cli, store, saved = self._patch_store(monkeypatch)
        captured = {}

        def fake_backfill(st, items, listing_dates, budget, today=None, now=None):
            captured["backfill_budget"] = budget
            captured["listing_dates"] = listing_dates
            return 2, {}

        def fake_calendar(st, names, budget, today=None, now=None):
            captured["calendar_budget"] = budget
            captured["universe_names"] = names
            return [{"corpName": "새스팩"}], 1

        monkeypatch.setattr(filings, "backfill_filings", fake_backfill)
        monkeypatch.setattr(filings, "build_ipo_calendar", fake_calendar)
        errors = {}

        entries, calendar = cli.collect_filings(
            argparse.Namespace(filing_doc_limit=10), self.ITEMS, self.KIND, GENERATED_AT, errors
        )

        assert captured["backfill_budget"] == 10
        assert captured["listing_dates"] == {"000001": date(2024, 1, 2)}
        assert captured["calendar_budget"] == 5  # min(5, 10 - 2)
        assert captured["universe_names"] == ["테스트1호스팩"]
        assert calendar == [{"corpName": "새스팩"}]
        assert entries == {}
        assert len(saved) == 1
        assert errors == {}

    def test_backfill_consuming_budget_shrinks_calendar_share(self, api_key, monkeypatch):
        cli, _, _ = self._patch_store(monkeypatch)
        captured = {}
        monkeypatch.setattr(filings, "backfill_filings", lambda *a, **k: (7, {}))
        monkeypatch.setattr(
            filings,
            "build_ipo_calendar",
            lambda st, names, budget, today=None, now=None: captured.update(budget=budget) or ([], 0),
        )

        cli.collect_filings(
            argparse.Namespace(filing_doc_limit=10), self.ITEMS, self.KIND, GENERATED_AT, {}
        )

        assert captured["budget"] == 3  # 10 - 7, 5 미만이므로 그대로

    def test_calendar_failure_is_recorded_and_store_still_saved(self, api_key, monkeypatch):
        cli, _, saved = self._patch_store(monkeypatch)
        monkeypatch.setattr(filings, "backfill_filings", lambda *a, **k: (0, {"000009": "목록 실패"}))

        def boom(*args, **kwargs):
            raise RuntimeError("quota")

        monkeypatch.setattr(filings, "build_ipo_calendar", boom)
        errors = {}

        entries, calendar = cli.collect_filings(
            argparse.Namespace(filing_doc_limit=10), self.ITEMS, self.KIND, GENERATED_AT, errors
        )

        assert calendar is None
        assert errors == {"filings": {"000009": "목록 실패", "calendar": "quota"}}
        assert len(saved) == 1  # 진행분 보존


GENERATED_AT = datetime(2026, 6, 10, 12, 0, 0, tzinfo=KST)


def read_payload(path):
    text = path.read_text(encoding="utf-8")
    assert text.startswith("window.SPAC_DATA = ")
    return json.loads(text[len("window.SPAC_DATA = ") :].rstrip().rstrip(";"))


class TestWriteOutputsIpoCalendar:
    def test_calendar_is_serialized_into_data_js_only(self, tmp_path, spac_factory):
        calendar = [
            {
                "corpName": "새로운제1호스팩",
                "corpCode": "11111111",
                "reportName": "증권신고서(지분증권)",
                "receiptNo": "20260601000001",
                "url": "https://dart.fss.or.kr/dsaf001/main.do?rcpNo=20260601000001",
                "filingDate": "2026-06-01",
                "ipoPrice": 2000,
                "subscriptionStart": "2026-06-15",
                "subscriptionEnd": "2026-06-16",
                "paymentDate": "2026-06-18",
            }
        ]
        data_js, current_json = write_outputs(
            GENERATED_AT,
            [spac_factory()],
            errors={},
            trust_rate=0.0,
            trust_rate_source="테스트 0.000%",
            force=True,
            data_js_path=tmp_path / "data.js",
            current_json_path=tmp_path / "current.json",
            ipo_calendar=calendar,
        )

        payload = read_payload(data_js)
        assert payload["ipoCalendar"] == calendar
        # data.js 전용 키 — current.json에는 포함하지 않는다.
        current = json.loads(current_json.read_text(encoding="utf-8"))
        assert "ipoCalendar" not in current

    def test_default_is_null(self, tmp_path, spac_factory):
        data_js, _ = write_outputs(
            GENERATED_AT,
            [spac_factory()],
            errors={},
            trust_rate=0.0,
            trust_rate_source="테스트 0.000%",
            force=True,
            data_js_path=tmp_path / "data.js",
            current_json_path=tmp_path / "current.json",
        )
        assert read_payload(data_js)["ipoCalendar"] is None


def test_verified_offerings_on_reload_and_reextraction(tmp_path, monkeypatch):
    path = tmp_path / "filings.json"
    path.write_text(json.dumps({"filings": {
        "493790": {"receiptNo": "20250110000560", "offeringShares": 50_000_000},
        "other": {"receiptNo": "different", "escrowAmount": 9_000_000_000},
        "0044K0": {"receiptNo": "20250807000053", "parseWarnings": [
            "escrowAmount: 패턴 미발견", "escrowAgent: 패턴 미발견"
        ]},
    }}))
    cached = filings.load_filings(path)["filings"]
    assert cached["493790"]["offeringShares"] == 5_000_000
    assert cached["other"]["escrowAmount"] == 9_000_000_000
    assert cached["0044K0"]["parseWarnings"] == ["escrowAgent: 패턴 미발견"]
    monkeypatch.setattr(filings.opendart, "fetch_document_text", lambda _: "공모주식수 5,000,000주")
    fields = filings._document_fields("20250918000264")
    assert fields["escrowAmount"] == 10_000_000_000
    assert fields["underwriterEscrowAmount"] == 100_000_000
