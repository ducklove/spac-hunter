"""증권신고서/투자설명서 field extraction, filings.json persistence, IPO calendar.

Live mode only (sample mode never touches this module). ``filings.json`` keeps
two caches:

* ``filings``      — per stock code, the best registration statement found near
  listing (투자설명서 preferred over 증권신고서) with best-effort extracted
  fields. Failed extractions are stored too (nulls + ``parseWarnings``) so a
  document is never re-downloaded unless its entry is deleted by hand.
* ``calendarDocs`` — per receipt number, extracted fields for pre-listing SPAC
  filings powering the subscription calendar; entries expire after 60 days.

Document downloads are bounded per run by the ``--filing-doc-limit`` budget;
backfill consumes it first and the calendar gets the remainder (capped at 5).
"""

import json
import logging
import re
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

from .constants import FILINGS_JSON_PATH, KST
from .parsing import normalize_name, parse_float, parse_int, today_kst
from .sources import dart, opendart

logger = logging.getLogger(__name__)

# Validation bounds for extracted fields.
IPO_PRICE_MIN = 500
IPO_PRICE_MAX = 50000
ESCROW_RATE_MAX_PCT = 8.0
ESCROW_AMOUNT_MIN = 100_000_000
OFFERING_SHARES_MIN = 100_000

# Backfill list.json window around the listing date (fallback: last 4 years).
BACKFILL_BEFORE_LISTING_DAYS = 180
BACKFILL_AFTER_LISTING_DAYS = 30
BACKFILL_FALLBACK_YEARS = 4

# IPO-calendar discovery window and per-run document budget cap.
CALENDAR_LOOKBACK_DAYS = 30
CALENDAR_DOC_BUDGET_MAX = 5
CALENDAR_DOC_MAX_AGE_DAYS = 60
TRUST_RATE_CHANGE_LOOKBACK_YEARS = 4
# v3: 변경 전 이율과 변경 전/후 예치금액도 추출한다(기존 v2 항목은 예산 내에서 재추출).
# v4: 새 예치 계약의 만기일·계약기간도 추출한다(만기 전 해지 = 중도해지이율 위험 표시용).
TRUST_RATE_CHANGE_PARSER_VERSION = 4
# 재예치 한 번에 원리금이 늘어날 수 있는 상한(연 8% 상한 이율의 여러 해 누적도 포함).
TRUST_CHANGE_MAX_GROWTH = 1.25

FIELD_KEYS = (
    "ipoPrice",
    "offeringShares",
    "escrowAmount",
    "escrowRatePct",
    "escrowAgent",
    "subscriptionStart",
    "subscriptionEnd",
    "paymentDate",
)

_IPO_PRICE_RE = re.compile(r"(?:확정공모가액|모집가액|공모가액)[^0-9]{0,40}?([\d,]+)\s*원")
_ESCROW_RATE_PRIMARY_RE = re.compile(
    r"(?:(?:예치|신탁)[^.0-9%]{0,8}?이자율|예치이율)[^0-9]{0,30}?([\d.]+)\s*%"
)
_ESCROW_RATE_FALLBACK_RE = re.compile(r"이자율[^0-9]{0,30}?([\d.]+)\s*%")
_ESCROW_AMOUNT_RE = re.compile(r"(?:예치|신탁)[^.\n]{0,12}?금액[^0-9]{0,25}?([\d,]+)\s*원")
_OFFERING_SHARES_RE = re.compile(
    r"(?:모집|공모)\s*주식\s*(?:의\s*)?(?:총\s*)?수[^0-9]{0,30}?([\d,]+)\s*주"
)
_AGENT_CONTEXT_LABEL_RE = re.compile(
    r"예치\s*기관|예치처|예치\s*은행|신탁\s*업자|수탁\s*기관|보관\s*기관|"
    r"공모\s*자금|예치\s*금|예치\s*\(\s*신탁\s*\)"
)
_AGENT_PATTERNS = (
    ("한국증권금융", re.compile(r"한국\s*증권\s*금융(?:\s*주식회사)?")),
    ("국민은행", re.compile(r"(?:KB\s*)?(?:국민\s*은행|\(주\)\s*국민\s*은행|주식회사\s*국민\s*은행)")),
    ("신한은행", re.compile(r"(?:\(주\)\s*)?(?:신한\s*은행|주식회사\s*신한\s*은행)")),
    ("우리은행", re.compile(r"(?:\(주\)\s*)?(?:우리\s*은행|주식회사\s*우리\s*은행)")),
    ("하나은행", re.compile(r"(?:KEB\s*)?(?:하나\s*은행|\(주\)\s*하나\s*은행|주식회사\s*하나\s*은행)")),
    ("농협은행", re.compile(r"(?:NH\s*)?(?:농협\s*은행|\(주\)\s*농협\s*은행|주식회사\s*농협\s*은행)")),
    ("기업은행", re.compile(r"(?:IBK\s*)?(?:기업\s*은행|중소\s*기업\s*은행)")),
    ("부산은행", re.compile(r"(?:BNK\s*)?부산\s*은행")),
    ("대구은행", re.compile(r"(?:iM\s*)?대구\s*은행")),
    ("광주은행", re.compile(r"광주\s*은행")),
    ("경남은행", re.compile(r"(?:BNK\s*)?경남\s*은행")),
    ("전북은행", re.compile(r"전북\s*은행")),
    ("수협은행", re.compile(r"(?:Sh\s*)?수협\s*은행")),
    ("산업은행", re.compile(r"(?:KDB\s*)?산업\s*은행|한국\s*산업\s*은행")),
    ("SC제일은행", re.compile(r"(?:SC\s*)?제일\s*은행")),
    ("한국씨티은행", re.compile(r"(?:한국\s*)?씨티\s*은행|Citibank", re.IGNORECASE)),
)
# Full date in any of the three supported shapes: 2026년 6월 15일 / 2026.06.15 / 2026-06-15.
_FULL_DATE_RE = re.compile(r"(\d{4})\s*[년.\-]\s*(\d{1,2})\s*[월.\-]\s*(\d{1,2})\s*일?")
# Year-less second half of a range like "2026년 6월 15일 ~ 6월 16일".
_PARTIAL_DATE_RE = re.compile(r"(\d{1,2})\s*월\s*(\d{1,2})\s*일")
_RANGE_SEP_RE = re.compile(r"(?:\s*\([^)]{1,8}\))?\s*[~∼〜]\s*")
_SUBSCRIPTION_WINDOW = 80
_PAYMENT_WINDOW = 60
_TRUST_CHANGE_DATE_LABELS = (
    "변경일",
    "변경 일자",
    "변경일자",
    "변경 예정일",
    "변경예정일",
    "계약체결일",
    "체결일",
    "시행일",
    "적용일",
    "효력발생일",
)
_PERCENT_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*%")
# 변경 전/후 뒤의 짧은 한글 라벨("이자율 연", "예치금액")과 구분자(:, -)를 건너뛴다. 숫자는 넘지 않는다.
_TRUST_CHANGE_LABEL = r"\s*[가-힣()\s]{0,12}?[:：]?\s*-?\s*(?:연\s*)?"
# "변경전: 3.75%", "변경 전 : - 4.50%", "변경 전 이자율 연 3.50%" 형태. 금액과 구분하려고 % 까지 요구한다.
_TRUST_RATE_BEFORE_RE = re.compile(r"변경\s*전" + _TRUST_CHANGE_LABEL + r"([0-9]+(?:\.[0-9]+)?)\s*%")
# "변경전: 8,000,000,000원", "(변경후: 8,470,977,763)" 형태.
# 날짜·이율과 겹치지 않게 천 단위 쉼표 또는 9자리 이상 숫자만 금액으로 본다.
_TRUST_AMOUNT = r"(\d{1,3}(?:,\d{3})+|\d{9,})"
_TRUST_AMOUNT_BEFORE_RE = re.compile(r"변경\s*전" + _TRUST_CHANGE_LABEL + _TRUST_AMOUNT + r"\s*원?")
_TRUST_AMOUNT_AFTER_RE = re.compile(r"변경\s*후" + _TRUST_CHANGE_LABEL + _TRUST_AMOUNT + r"\s*원?")
_TRUST_AMOUNT_ANY_RE = re.compile(_TRUST_AMOUNT + r"\s*원?")
# 새 예치 계약의 만기. "계약 만기일 : 2026-11-29", "계약만기일 : 2025/02/08",
# "본 예치는 2025년 9월30일 만기 상품", "본 예치는 8월31일 만기 상품"(연도 생략).
_TRUST_MATURITY_LABEL_RE = re.compile(
    r"만기\s*일\s*[:：]?\s*(\d{4})\s*[-./년]\s*(\d{1,2})\s*[-./월]\s*(\d{1,2})"
)
_TRUST_MATURITY_PRODUCT_RE = re.compile(r"(?:(\d{4})\s*년\s*)?(\d{1,2})\s*월\s*(\d{1,2})\s*일\s*만기")
# 계약기간. "3. 만기 - 변경 전 : 6개월 - 변경 후 : 3개월"(변경 후 우선), "3개월 만기 상품",
# "1년 만기(6개월 연동) 상품". "만기 도래"·"만기는 6개월"(변경 전 설명)은 계약기간이 아니다.
_TRUST_TERM_CHANGE_RE = re.compile(
    r"만기\s*[:：]?\s*-?\s*변경\s*전\s*[:：]?\s*\d{1,2}\s*(?:개월|년)\s*-?\s*"
    r"변경\s*후\s*[:：]?\s*(\d{1,2})\s*(개월|년)"
)
_TRUST_TERM_RE = re.compile(r"(\d{1,2})\s*(개월|년)\s*만기")
TRUST_TERM_MAX_MONTHS = 36


def is_valid_ipo_price(value):
    """공모가 sanity check: 500–50,000원, 100원 단위."""
    return value is not None and IPO_PRICE_MIN <= value <= IPO_PRICE_MAX and value % 100 == 0


def is_valid_escrow_rate_pct(value):
    """예치이율 sanity check: 0% 초과 8% 이하 (연리, % 단위)."""
    return value is not None and 0 < value <= ESCROW_RATE_MAX_PCT


def _candidate_ints(pattern, text):
    return [value for value in (parse_int(raw) for raw in pattern.findall(text)) if value is not None]


def _extract_ipo_price(text, warnings):
    values = _candidate_ints(_IPO_PRICE_RE, text)
    if not values:
        warnings.append("ipoPrice: 패턴 미발견")
        return None
    valid = [value for value in values if is_valid_ipo_price(value)]
    if not valid:
        warnings.append(f"ipoPrice: 검증 탈락 {values[:5]}")
        return None
    return Counter(valid).most_common(1)[0][0]


def _extract_first_valid_int(pattern, text, validator, field, warnings):
    values = _candidate_ints(pattern, text)
    if not values:
        warnings.append(f"{field}: 패턴 미발견")
        return None
    for value in values:
        if validator(value):
            return value
    warnings.append(f"{field}: 검증 탈락 {values[:5]}")
    return None


def _extract_escrow_rate(text, warnings):
    for pattern in (_ESCROW_RATE_PRIMARY_RE, _ESCROW_RATE_FALLBACK_RE):
        values = [value for value in map(parse_float, pattern.findall(text)) if value is not None]
        if not values:
            continue
        for value in values:
            if is_valid_escrow_rate_pct(value):
                return value
        warnings.append(f"escrowRatePct: 검증 탈락 {values[:5]}")
        return None
    warnings.append("escrowRatePct: 패턴 미발견")
    return None


def _agent_search_windows(text):
    normalized = re.sub(r"\s+", " ", str(text or "")).strip()
    if not normalized:
        return []
    windows = []
    for match in _AGENT_CONTEXT_LABEL_RE.finditer(normalized):
        start = max(0, match.start() - 80)
        end = min(len(normalized), match.end() + 180)
        windows.append(normalized[start:end])
    if not windows and len(normalized) <= 120:
        windows.append(normalized)
    return windows


def clean_escrow_agent(value):
    """Return a normalized escrow institution name or ``None`` for generic fragments."""

    text = re.sub(r"\s+", " ", str(value or "")).strip(" -·:|,.")
    if not text:
        return None
    text = text.replace("㈜", "(주)")
    for window in _agent_search_windows(text):
        for label, pattern in _AGENT_PATTERNS:
            if pattern.search(window):
                return label
    return None


def _extract_escrow_agent(text, warnings):
    agent = clean_escrow_agent(text)
    if agent:
        return agent
    if _AGENT_CONTEXT_LABEL_RE.search(str(text or "")):
        warnings.append("escrowAgent: 기관명 미확인")
    else:
        warnings.append("escrowAgent: 패턴 미발견")
    return None


def _to_iso_date(year, month, day):
    try:
        return date(int(year), int(month), int(day)).isoformat()
    except ValueError:
        return None


def _extract_subscription_window(text, warnings):
    """청약기일 다음 80자에서 시작/종료일을 찾는다 (단일 날짜면 시작=종료)."""
    label = re.search(r"청약\s*기일", text)
    if not label:
        warnings.append("subscriptionStart: '청약기일' 미발견")
        return None, None
    window = text[label.end() : label.end() + _SUBSCRIPTION_WINDOW]
    first = _FULL_DATE_RE.search(window)
    if not first:
        warnings.append("subscriptionStart: 날짜 미발견")
        return None, None
    start = _to_iso_date(*first.groups())
    if start is None:
        warnings.append("subscriptionStart: 날짜 검증 탈락")
        return None, None
    end = None
    separator = _RANGE_SEP_RE.match(window, first.end())
    if separator:
        second = _FULL_DATE_RE.match(window, separator.end())
        if second:
            end = _to_iso_date(*second.groups())
        else:
            partial = _PARTIAL_DATE_RE.match(window, separator.end())
            if partial:
                end = _to_iso_date(start[:4], *partial.groups())
    return start, end or start


def _extract_payment_date(text, warnings):
    label = re.search(r"납입\s*기일", text)
    if not label:
        warnings.append("paymentDate: '납입기일' 미발견")
        return None
    window = text[label.end() : label.end() + _PAYMENT_WINDOW]
    match = _FULL_DATE_RE.search(window)
    if not match:
        warnings.append("paymentDate: 날짜 미발견")
        return None
    parsed = _to_iso_date(*match.groups())
    if parsed is None:
        warnings.append("paymentDate: 날짜 검증 탈락")
        return None
    return parsed


def extract_filing_fields(text):
    """Best-effort regex extraction from a registration-statement plain text.

    Every field degrades to ``None`` (with a ``parseWarnings`` note) when its
    pattern is missing or all candidates fail validation.
    """
    text = re.sub(r"\s+", " ", str(text or ""))
    warnings = []
    subscription_start, subscription_end = _extract_subscription_window(text, warnings)
    fields = {
        "ipoPrice": _extract_ipo_price(text, warnings),
        "offeringShares": _extract_first_valid_int(
            _OFFERING_SHARES_RE, text, lambda v: v >= OFFERING_SHARES_MIN, "offeringShares", warnings
        ),
        "escrowAmount": _extract_first_valid_int(
            _ESCROW_AMOUNT_RE, text, lambda v: v >= ESCROW_AMOUNT_MIN, "escrowAmount", warnings
        ),
        "escrowRatePct": _extract_escrow_rate(text, warnings),
        "escrowAgent": _extract_escrow_agent(text, warnings),
        "subscriptionStart": subscription_start,
        "subscriptionEnd": subscription_end,
        "paymentDate": _extract_payment_date(text, warnings),
    }
    fields["parseWarnings"] = warnings
    return fields


def _extract_trust_change_rate(text, warnings):
    candidates = []
    markers = (
        "변경 후",
        "변경후",
        "변경내용",
        "예치이율",
        "예치 이율",
        "신탁이자율",
        "신탁 이자율",
        "이자율",
    )
    for marker in markers:
        for match in re.finditer(re.escape(marker), text):
            window = text[match.start() : match.start() + 180]
            candidates.extend(parse_float(raw) for raw in _PERCENT_RE.findall(window))
    candidates = [value for value in candidates if value is not None]
    valid = [value for value in candidates if is_valid_escrow_rate_pct(value)]
    if valid:
        return valid[-1]

    all_values = [value for value in map(parse_float, _PERCENT_RE.findall(text)) if value is not None]
    all_valid = [value for value in all_values if is_valid_escrow_rate_pct(value)]
    if all_valid:
        return all_valid[-1]
    if candidates or all_values:
        warnings.append(f"trustRateChange.ratePct: 검증 탈락 {(candidates or all_values)[:5]}")
    else:
        warnings.append("trustRateChange.ratePct: 패턴 미발견")
    return None


def _extract_trust_change_start_date(text, fallback_date, warnings):
    for label in _TRUST_CHANGE_DATE_LABELS:
        for match in re.finditer(re.escape(label), text):
            window = text[match.end() : match.end() + 100]
            date_match = _FULL_DATE_RE.search(window)
            if not date_match:
                continue
            parsed = _to_iso_date(*date_match.groups())
            if parsed:
                return parsed
    dates = [_to_iso_date(*match.groups()) for match in _FULL_DATE_RE.finditer(text)]
    dates = [parsed for parsed in dates if parsed]
    non_filing_dates = [parsed for parsed in dates if parsed != fallback_date]
    if non_filing_dates:
        return non_filing_dates[-1]
    if fallback_date:
        return fallback_date
    warnings.append("trustRateChange.startDate: 날짜 미발견")
    return None


def _extract_trust_change_rate_before(text, rate_after):
    match = _TRUST_RATE_BEFORE_RE.search(text)
    if match:
        value = parse_float(match.group(1))
        return value if is_valid_escrow_rate_pct(value) else None
    # 표 형식(구분/변경전/변경후)은 이율이 정확히 두 개일 때만 앞의 값을 변경 전으로 본다.
    values = [
        value for value in map(parse_float, _PERCENT_RE.findall(text)) if is_valid_escrow_rate_pct(value)
    ]
    if len(values) == 2 and values[1] == rate_after:
        return values[0]
    return None


def _extract_trust_change_amounts(text, warnings):
    """변경 전/후 예치금액(원리금). 재예치 시 원금에 더해진 세후 이자를 그대로 보여준다."""
    before = _TRUST_AMOUNT_BEFORE_RE.search(text)
    after = _TRUST_AMOUNT_AFTER_RE.search(text)
    if before and after:
        amount_before, amount_after = parse_int(before.group(1)), parse_int(after.group(1))
    else:
        amounts = [
            value
            for value in (parse_int(raw) for raw in _TRUST_AMOUNT_ANY_RE.findall(text))
            if value is not None and value >= ESCROW_AMOUNT_MIN
        ]
        if len(amounts) != 2:
            return None, None
        amount_before, amount_after = amounts
    if (
        not amount_before
        or not amount_after
        or amount_before < ESCROW_AMOUNT_MIN
        or not amount_before * 0.99 <= amount_after <= amount_before * TRUST_CHANGE_MAX_GROWTH
    ):
        warnings.append(f"trustRateChange.amount: 검증 탈락 {amount_before}->{amount_after}")
        return None, None
    return amount_before, amount_after


def _term_months(count, unit):
    months = int(count) * (12 if unit == "년" else 1)
    return months if 0 < months <= TRUST_TERM_MAX_MONTHS else None


def _extract_trust_change_maturity(text, start_date):
    """새 예치 계약의 (만기일, 계약기간 개월). 공시에 없으면 None."""
    start = date.fromisoformat(start_date) if start_date else None

    def plausible(day):
        return day if day and (start is None or start < day <= start + timedelta(days=366 * 3)) else None

    maturity = None
    label = _TRUST_MATURITY_LABEL_RE.search(text)
    if label:
        maturity = plausible(_date_or_none(*label.groups()))
    if maturity is None:
        product = _TRUST_MATURITY_PRODUCT_RE.search(text)
        if product:
            year, month, day = product.groups()
            if year:
                maturity = plausible(_date_or_none(year, month, day))
            elif start:
                # 연도 생략("8월31일 만기")은 계약 시작일 이후 처음 오는 그 날짜다.
                for candidate_year in (start.year, start.year + 1):
                    candidate = plausible(_date_or_none(candidate_year, month, day))
                    if candidate:
                        maturity = candidate
                        break
    change = _TRUST_TERM_CHANGE_RE.search(text)
    term = change or _TRUST_TERM_RE.search(text)
    term_months = _term_months(*term.groups()) if term else None
    return (maturity.isoformat() if maturity else None), term_months


def _date_or_none(year, month, day):
    try:
        return date(int(year), int(month), int(day))
    except (TypeError, ValueError):
        return None


def extract_trust_rate_change_fields(text, filing_date=None):
    """Extract rates, escrow amounts, the new contract's maturity and the effective date."""
    text = re.sub(r"\s+", " ", str(text or ""))
    warnings = []
    rate_pct = _extract_trust_change_rate(text, warnings)
    amount_before, amount_after = _extract_trust_change_amounts(text, warnings)
    start_date = _extract_trust_change_start_date(text, filing_date, warnings)
    maturity_date, term_months = _extract_trust_change_maturity(text, start_date)
    fields = {
        "ratePct": rate_pct,
        "rateBeforePct": _extract_trust_change_rate_before(text, rate_pct),
        "amountBefore": amount_before,
        "amountAfter": amount_after,
        "maturityDate": maturity_date,
        "termMonths": term_months,
        "startDate": start_date,
    }
    fields["parseWarnings"] = warnings
    return fields


# DART 정정 투자설명서 V. 자금의 사용목적. 접수번호가 달라지면 재사용하지 않는다.
# escrowAmount는 공모주에 대응하는 원금만 포함한다. 주관사 의무인수분은 별도 기록.
_VERIFIED_OFFERINGS = {
    "20250110000560": {"offeringShares": 5_000_000},  # 유안타17호
    "20241107000228": {"escrowAmount": 11_000_000_000},  # 대신19호
    "20260521000518": {"escrowAmount": 13_000_000_000},  # 대신20호
    "20250807000053": {"escrowAmount": 14_000_000_000},  # 삼성10호
    "20250918000264": {"escrowAmount": 10_000_000_000, "underwriterEscrowAmount": 100_000_000},
    "20251117000034": {"escrowAmount": 12_000_000_000},  # 삼성12호 전액 예치 및 수수료 문단
    "20260109000087": {"escrowAmount": 12_000_000_000},  # 삼성13호
    "20251202000413": {"escrowAmount": 11_000_000_000, "underwriterEscrowAmount": 110_000_000},
    "20260608000232": {"escrowAmount": 14_000_000_000},  # 메리츠2호
}


def _apply_verified_offering(receipt_no, entry):
    verified = _VERIFIED_OFFERINGS.get(receipt_no)
    if verified:
        entry.update(verified)
        entry["parseWarnings"] = [
            warning for warning in entry.get("parseWarnings") or []
            if warning.partition(":")[0] not in verified
        ]
    return entry


def load_filings(path=None):
    """Read filings.json; missing or corrupt files fall back to an empty store."""
    path = Path(path) if path else FILINGS_JSON_PATH
    empty = {"filings": {}, "calendarDocs": {}}
    if not path.exists():
        return empty
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        return empty
    if not isinstance(payload, dict):
        return empty
    filings = payload.get("filings")
    calendar_docs = payload.get("calendarDocs")
    filings = dict(filings) if isinstance(filings, dict) else {}
    for entry in filings.values():
        if isinstance(entry, dict) and "escrowAgent" in entry:
            entry["escrowAgent"] = clean_escrow_agent(entry.get("escrowAgent"))
        if isinstance(entry, dict):
            _apply_verified_offering(entry.get("receiptNo"), entry)
    if isinstance(calendar_docs, dict):
        for receipt_no, doc in calendar_docs.items():
            if isinstance(doc, dict):
                _apply_verified_offering(receipt_no, doc)
    return {
        "filings": filings,
        "calendarDocs": dict(calendar_docs) if isinstance(calendar_docs, dict) else {},
    }


def save_filings(store, generated_at, path=None):
    """Write filings.json; a run that extracted nothing new leaves the file untouched.

    ``updatedAt`` only moves when ``filings``/``calendarDocs`` changed, so the daily
    refresh does not commit a timestamp-only diff.
    """
    path = Path(path) if path else FILINGS_JSON_PATH
    filings = store.get("filings") or {}
    calendar_docs = store.get("calendarDocs") or {}
    updated_at = generated_at.isoformat()
    try:
        previous_text = path.read_text(encoding="utf-8") if path.exists() else None
        previous = json.loads(previous_text) if previous_text else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        previous_text = previous = None
    if (
        isinstance(previous, dict)
        and previous.get("updatedAt")
        and previous.get("filings") == filings
        and previous.get("calendarDocs") == calendar_docs
    ):
        updated_at = previous["updatedAt"]
    payload = {"updatedAt": updated_at, "filings": filings, "calendarDocs": calendar_docs}
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if previous_text == text:
        return path
    path.write_text(text, encoding="utf-8")
    return path


def _format_rcept_dt(value):
    text = str(value or "").strip().replace(".", "-")
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    match = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", text)
    if match:
        return _to_iso_date(*match.groups())
    return text or None


def _empty_fields():
    fields = {key: None for key in FIELD_KEYS}
    fields["parseWarnings"] = []
    return fields


def _document_fields(receipt_no):
    """Fetch + extract one document; failures degrade to null fields + warning."""
    try:
        text = opendart.fetch_document_text(receipt_no)
    except Exception as exc:  # noqa: BLE001
        logger.warning("OpenDART 문서 추출 실패 %s: %s", receipt_no, exc)
        fields = _empty_fields()
        fields["parseWarnings"] = [f"문서 추출 실패: {exc}"]
        return fields
    return _apply_verified_offering(receipt_no, extract_filing_fields(text))


def _document_trust_rate_change_fields(receipt_no, filing_date=None, fetcher=None, source_label="OpenDART"):
    """Fetch + extract one trust-contract change document."""
    fetcher = fetcher or opendart.fetch_document_text
    try:
        text = fetcher(receipt_no)
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s 신탁계약 변경 문서 추출 실패 %s: %s", source_label, receipt_no, exc)
        return {"ratePct": None, "startDate": filing_date, "parseWarnings": [f"문서 추출 실패: {exc}"]}
    return extract_trust_rate_change_fields(text, filing_date=filing_date)


def _filing_entry(receipt_no, report_name, filing_date, url, fields, now):
    entry = {
        "receiptNo": receipt_no,
        "reportName": report_name,
        "filingDate": filing_date,
        "url": url,
    }
    for key in FIELD_KEYS:
        value = fields.get(key)
        entry[key] = clean_escrow_agent(value) if key == "escrowAgent" else value
    entry["extractedAt"] = now.isoformat()
    entry["parseWarnings"] = list(fields.get("parseWarnings") or [])
    return _apply_verified_offering(receipt_no, entry)


def _is_trust_rate_change_row(row):
    title = str(row.get("report_nm") or row.get("title") or row.get("reportName") or "")
    compact = re.sub(r"[\sㆍ·・.\[\]()]", "", title)
    return "신탁계약내용변경" in compact or ("신탁계약" in compact and "변경" in compact)


def _row_value(row, *keys):
    for key in keys:
        value = row.get(key)
        if value is not None and str(value).strip():
            return value
    return None


def _row_receipt_no(row):
    return str(_row_value(row, "rcept_no", "receiptNo", "receipt_no") or "").strip()


def _trust_rate_change_entry(row, fields):
    receipt_no = _row_receipt_no(row)
    filing_date = _format_rcept_dt(_row_value(row, "rcept_dt", "date", "filingDate"))
    report_name = re.sub(
        r"\s+", " ", str(_row_value(row, "report_nm", "title", "reportName") or "")
    ).strip() or None
    url = _row_value(row, "url")
    return {
        "receiptNo": receipt_no,
        "reportName": report_name,
        "filingDate": filing_date,
        "url": url or (f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={receipt_no}" if receipt_no else None),
        "startDate": fields.get("startDate") or filing_date,
        "ratePct": fields.get("ratePct"),
        "rateBeforePct": fields.get("rateBeforePct"),
        "amountBefore": fields.get("amountBefore"),
        "amountAfter": fields.get("amountAfter"),
        "maturityDate": fields.get("maturityDate"),
        "termMonths": fields.get("termMonths"),
        "parserVersion": TRUST_RATE_CHANGE_PARSER_VERSION,
        "parseWarnings": list(fields.get("parseWarnings") or []),
    }


def _merge_trust_rate_changes(existing, additions):
    merged = {}
    for entry in list(existing or []) + list(additions or []):
        if not isinstance(entry, dict):
            continue
        receipt_no = str(entry.get("receiptNo") or "").strip()
        key = receipt_no or f"{entry.get('startDate')}|{entry.get('ratePct')}|{entry.get('reportName')}"
        if key:
            merged[key] = entry
    rows = list(merged.values())
    rows.sort(
        key=lambda entry: (
            str(entry.get("startDate") or entry.get("filingDate") or ""),
            str(entry.get("receiptNo") or ""),
        )
    )
    return rows


def _trust_rate_change_needs_refresh(change):
    if not isinstance(change, dict):
        return False
    if parse_float(change.get("ratePct")) is None or not change.get("startDate"):
        return True
    try:
        version = int(change.get("parserVersion") or 0)
    except (TypeError, ValueError):
        version = 0
    return version < TRUST_RATE_CHANGE_PARSER_VERSION


def _select_registration_row(rows):
    """투자설명서 우선, 증권신고서 차선 — 그 안에서 최신(rcept_no 최대) 1건."""
    for token in ("투자설명서", "증권신고서"):
        candidates = [row for row in rows if token in str(row.get("report_nm") or "")]
        if candidates:
            return max(candidates, key=lambda row: str(row.get("rcept_no") or ""))
    return None


def backfill_filings(store, items, listing_dates, doc_budget, today=None, now=None):
    """Backfill ``store["filings"]`` for universe items without an entry.

    Codes are processed only while document budget remains (one document per
    code). A code whose list lookup finds no registration statement is stored
    as a null entry (no budget spent) so it is not re-scanned every run.
    Returns ``(docs_used, errors)``.
    """
    errors = {}
    used = 0
    if doc_budget <= 0:
        return used, errors
    today = today or today_kst()
    now = now or datetime.now(KST)
    filings = store.setdefault("filings", {})
    try:
        corp_map = opendart.load_corp_code_map()
    except Exception as exc:  # noqa: BLE001
        errors["corpCode"] = str(exc)
        logger.warning("OpenDART corpCode 매핑 실패, 신고서 백필 생략: %s", exc)
        return used, errors
    for item in items:
        if used >= doc_budget:
            break
        code = item["code"]
        if code in filings:
            continue
        corp_code = corp_map.get(code)
        if not corp_code:
            continue
        listing_date = listing_dates.get(code)
        if listing_date:
            bgn_de = listing_date - timedelta(days=BACKFILL_BEFORE_LISTING_DAYS)
            end_de = listing_date + timedelta(days=BACKFILL_AFTER_LISTING_DAYS)
        else:
            bgn_de = today - timedelta(days=365 * BACKFILL_FALLBACK_YEARS)
            end_de = today
        try:
            rows = opendart.fetch_filing_list(bgn_de, end_de, corp_code=corp_code)
        except Exception as exc:  # noqa: BLE001
            # Quota/network trouble would repeat for every remaining code; stop here.
            errors[code] = f"신고서 목록 조회 실패: {exc}"
            logger.warning("OpenDART 신고서 목록 조회 실패 %s(%s): %s", item.get("name"), code, exc)
            break
        row = _select_registration_row(rows)
        if row is None:
            fields = _empty_fields()
            fields["parseWarnings"] = ["증권신고서/투자설명서 미발견"]
            filings[code] = _filing_entry(None, None, None, None, fields, now)
            continue
        receipt_no = str(row.get("rcept_no") or "").strip()
        report_name = re.sub(r"\s+", " ", str(row.get("report_nm") or "")).strip() or None
        used += 1
        filings[code] = _filing_entry(
            receipt_no,
            report_name,
            _format_rcept_dt(row.get("rcept_dt")),
            f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={receipt_no}",
            _document_fields(receipt_no),
            now,
        )
    return used, errors


def backfill_trust_rate_changes(store, items, listing_dates, doc_budget, today=None, now=None):
    """Backfill 신탁계약내용변경 disclosures and changed escrow rates.

    The search combines OpenDART list.json and DART public detail search.
    Document text is downloaded only for unseen trust-contract change receipts
    and is bounded by ``doc_budget``.
    """
    errors = {}
    used = 0
    if doc_budget <= 0:
        return used, errors
    today = today or today_kst()
    now = now or datetime.now(KST)
    filings = store.setdefault("filings", {})
    try:
        corp_map = opendart.load_corp_code_map()
    except Exception as exc:  # noqa: BLE001
        errors["corpCode"] = str(exc)
        corp_map = {}
        logger.warning("OpenDART corpCode 매핑 실패, DART 공시통합검색으로 신탁계약 변경 백필 계속: %s", exc)

    opendart_available = True
    public_dart_available = True
    for item in items:
        if used >= doc_budget:
            break
        code = item["code"]
        filing_entry = filings.get(code)
        if not isinstance(filing_entry, dict):
            continue
        corp_code = corp_map.get(code)
        listing_date = listing_dates.get(code)
        bgn_de = listing_date or (today - timedelta(days=365 * TRUST_RATE_CHANGE_LOOKBACK_YEARS))
        end_de = today
        trust_rows = []

        if public_dart_available:
            try:
                public_rows = dart.fetch_dart_trust_rate_change_disclosures(
                    code, item.get("name"), listing_date, today
                )
            except Exception as exc:  # noqa: BLE001
                public_dart_available = False
                errors.setdefault(code, f"DART 신탁계약 변경 검색 실패: {exc}")
                logger.warning("DART 신탁계약 변경 검색 실패 %s(%s): %s", item.get("name"), code, exc)
            else:
                trust_rows.extend(
                    {**row, "_documentSource": "dart"}
                    for row in public_rows
                    if _is_trust_rate_change_row(row)
                )

        if corp_code and opendart_available:
            try:
                rows = opendart.fetch_filing_list(bgn_de, end_de, corp_code=corp_code)
            except Exception as exc:  # noqa: BLE001
                opendart_available = False
                errors.setdefault(code, f"OpenDART 신탁계약 변경 목록 조회 실패: {exc}")
                logger.warning(
                    "OpenDART 신탁계약 변경 목록 조회 실패 %s(%s): %s", item.get("name"), code, exc
                )
            else:
                trust_rows.extend(
                    {**row, "_documentSource": "opendart"} for row in rows if _is_trust_rate_change_row(row)
                )

        deduped_rows = {}
        for row in trust_rows:
            receipt_no = _row_receipt_no(row)
            row_date = _format_rcept_dt(_row_value(row, "rcept_dt", "date"))
            row_title = _row_value(row, "report_nm", "title")
            key = receipt_no or f"{row_date}|{row_title}"
            if key and key not in deduped_rows:
                deduped_rows[key] = row
        trust_rows = sorted(
            deduped_rows.values(),
            key=lambda row: (
                str(_format_rcept_dt(_row_value(row, "rcept_dt", "date", "filingDate")) or ""),
                _row_receipt_no(row),
            ),
        )
        if not trust_rows:
            filing_entry["trustRateChangeScannedAt"] = now.isoformat()
            continue

        existing_changes = filing_entry.get("escrowRateChanges") or []
        seen_receipts = {
            str(change.get("receiptNo") or "").strip()
            for change in existing_changes
            if isinstance(change, dict)
            and not _trust_rate_change_needs_refresh(change)
        }
        additions = []
        for row in trust_rows:
            if used >= doc_budget:
                break
            receipt_no = _row_receipt_no(row)
            if not receipt_no or receipt_no in seen_receipts:
                continue
            used += 1
            filing_date = _format_rcept_dt(_row_value(row, "rcept_dt", "date", "filingDate"))
            if row.get("_documentSource") == "dart":
                fields = _document_trust_rate_change_fields(
                    receipt_no,
                    filing_date=filing_date,
                    fetcher=dart.fetch_dart_document_text,
                    source_label="DART",
                )
            else:
                fields = _document_trust_rate_change_fields(receipt_no, filing_date=filing_date)
            entry = _trust_rate_change_entry(row, fields)
            if is_valid_escrow_rate_pct(parse_float(entry.get("ratePct"))) and entry.get("startDate"):
                additions.append(entry)
            else:
                errors[code] = f"신탁계약 변경 금리 추출 실패: {receipt_no}"
        if additions:
            filing_entry["escrowRateChanges"] = _merge_trust_rate_changes(existing_changes, additions)
        elif existing_changes:
            filing_entry["escrowRateChanges"] = _merge_trust_rate_changes(existing_changes, [])
        filing_entry["trustRateChangeScannedAt"] = now.isoformat()
    return used, errors


def _prune_calendar_docs(calendar_docs, now, max_age_days=CALENDAR_DOC_MAX_AGE_DAYS):
    """Drop calendarDocs entries extracted more than ``max_age_days`` ago."""
    cutoff = now - timedelta(days=max_age_days)
    for key in list(calendar_docs):
        raw = (calendar_docs.get(key) or {}).get("extractedAt") or ""
        try:
            extracted_at = datetime.fromisoformat(str(raw))
        except ValueError:
            del calendar_docs[key]
            continue
        if extracted_at.tzinfo is None:
            extracted_at = extracted_at.replace(tzinfo=KST)
        if extracted_at < cutoff:
            del calendar_docs[key]


def build_ipo_calendar(store, universe_names, doc_budget, today=None, now=None):
    """Discover pre-listing SPAC registration filings as subscription-calendar rows.

    list.json is queried without corp_code (발행공시, last 30 days); rows are
    kept when corp_name contains 스팩/SPAC/기업인수목적 (pre-listing SPACs file
    under their legal ○○기업인수목적 name) and report_nm is a 증권신고서 or
    투자설명서, excluding names already in the universe. The newest receipt per
    corp_code survives. Within ``doc_budget``, documents are extracted (cached
    in ``store["calendarDocs"]``, stale entries pruned) to enrich subscription
    dates and the IPO price. Returns ``(entries, docs_used)`` sorted by
    subscriptionStart (fallback filingDate) descending.
    """
    today = today or today_kst()
    now = now or datetime.now(KST)
    rows = opendart.fetch_filing_list(
        today - timedelta(days=CALENDAR_LOOKBACK_DAYS), today, pblntf_ty="C"
    )
    excluded = {normalize_name(name) for name in universe_names or []}
    candidates = {}
    for row in rows:
        corp_name = str(row.get("corp_name") or "").strip()
        report_name = re.sub(r"\s+", " ", str(row.get("report_nm") or "")).strip()
        if (
            "스팩" not in corp_name
            and "기업인수목적" not in corp_name
            and "SPAC" not in corp_name.upper()
        ):
            continue
        if "증권신고서" not in report_name and "투자설명서" not in report_name:
            continue
        if normalize_name(corp_name) in excluded:
            continue
        corp_code = str(row.get("corp_code") or "").strip()
        receipt_no = str(row.get("rcept_no") or "").strip()
        if not corp_code or not receipt_no:
            continue
        current = candidates.get(corp_code)
        if current is not None and receipt_no <= current["receiptNo"]:
            continue
        candidates[corp_code] = {
            "corpName": corp_name,
            "corpCode": corp_code,
            "reportName": report_name,
            "receiptNo": receipt_no,
            "url": f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={receipt_no}",
            "filingDate": _format_rcept_dt(row.get("rcept_dt")),
            "ipoPrice": None,
            "subscriptionStart": None,
            "subscriptionEnd": None,
            "paymentDate": None,
        }
    calendar_docs = store.setdefault("calendarDocs", {})
    _prune_calendar_docs(calendar_docs, now)
    used = 0
    entries = []
    for entry in candidates.values():
        doc = calendar_docs.get(entry["receiptNo"])
        if doc is None and used < doc_budget:
            used += 1
            doc = dict(_document_fields(entry["receiptNo"]))
            doc["extractedAt"] = now.isoformat()
            calendar_docs[entry["receiptNo"]] = doc
        if doc:
            for key in ("ipoPrice", "subscriptionStart", "subscriptionEnd", "paymentDate"):
                entry[key] = doc.get(key)
        entries.append(entry)
    entries.sort(
        key=lambda entry: str(entry.get("subscriptionStart") or entry.get("filingDate") or ""),
        reverse=True,
    )
    return entries, used
