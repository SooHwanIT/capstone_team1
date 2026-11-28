"""시스템 연동 — 주문서와 실시간 배송이 다를 때 '지금 무엇이 사실인가'를 정함 (플래그 live_facts)

1) reconcile()        주문 1건의 현재 상태를 필드별 출처 우선순위로 정하고, 판단 이유를 trace 한 줄로 남김
2) resolve_targets()  대상 주문 확정 (workflow.resolve_orders 개선안) — '진행 중'을 실시간 배송 기준으로, 없으면 '없음'이 사실
3) SafeCaller         도구 호출 래퍼 — 타임아웃 · 1회 재시도 · 실패 시 '확인 불가' 사실 · 요청 단위 캐시 · 장애 주입(테스트용)
4) build_facts()      확정된 주문들에 대해 1)~3)을 묶어 workflow 의 facts 에 합칠 사실 묶음을 만듦
5) answer_facts()     답변 LLM 용 보기 (목록 상태 보정 · 오류 코드 비노출), audit() 전체 데이터 정합성 점검

출처 우선순위 (필드 단위)
- 배송 진행(출고전·배송중·배송지연·배송완료)·배송완료 시각·도착 예정일 → shipments
  근거: SHIP-004 4항 '도착 예정일은 택배사 연동 정보 기준'. 주문서(orders.status)는 캐시라 늦게 바뀐다
  (orders.sync_warning 1건, 상담 이력 '캐시된 주문 상태를 실시간 배송 정보 대신 안내' 8건).
- 구매확정·취소·반품·교환·환불 → orders.status + orders.claim (주문 시스템 소관). 이때 shipments 의 배송완료는 '원 배송' 결과.
- 상품별 진행 → items[].line_status (부분 클레임은 일부 상품에만 해당)

취소·반품 가능 여부 같은 판단은 하지 않는다 (core/rules.py 몫). 계산은 원본 ISO 날짜로, 표기는 core.tools.korean_date.
LLM 을 부르지 않는다.
"""
import concurrent.futures as cf
import datetime as dt
import json
import re
import time
from collections import Counter
from dataclasses import dataclass, field

from core.tools import SESSION_BOUND, SPECS, korean_date, localize_dates

# ------------------------------------------------------------------ 상수 (근거)
PROGRESS = {"결제완료": 0, "상품준비중": 0, "출고전": 0, "배송중": 1, "배송지연": 1, "배송완료": 2}  # SHIP-004 3항 진행 순서
LIVE_STATUS = {"배송중": "배송중", "배송지연": "배송중", "배송완료": "배송완료"}  # shipments 상태 → 주문 상태 어휘
MUTABLE = {"결제완료", "상품준비중", "배송중", "배송완료"}  # 구매확정 전 — 주문서가 실시간과 어긋날 수 있음
PRE_DELIVERY = {"결제완료", "상품준비중", "배송중"}         # 주문서상 도착 전 — 실시간으로는 이미 출고·도착했을 수 있음
IN_TRANSIT = {"출고전", "배송중", "배송지연"}             # shipments 기준 아직 도착 전
RECHECK_DELIVERED = True  # 배송 문의는 주문서 '배송완료'도 실시간 재확인 (상담 이력 8건: 캐시의 배송완료를 안내했는데 실제 배송중)
LOST_REPORT_DAYS = 7     # SHIP-009 1항 배송완료 후 미수령 신고 기한 → 배송사고 기본 대상 범위
PICKUP_GRACE_DAYS = 7    # 회수 예정일 + 7일(왕복 운송 1~3 영업일 여유, SHIP-004 2항 준용)이 지나도 회수중이면 '확인 필요'
STALE_HOURS = 12         # 택배사 연동 시각이 기준 시각보다 이만큼 오래되면 '연동 오래됨' (trace 에만)
MAX_TARGETS = 3
TOOL_TIMEOUT = 2.0       # 초. 모의 도구는 수 ms — 실제 백엔드 p99 에 맞춰 조정
RETRIES = 1              # 일시 장애(타임아웃·예외·형식 오류)만 재시도

# workflow 의 의도 묶음과 같은 값 (workflow 를 import 하지 않으려고 둠)
SHIPPING = {"배송조회", "배송지연", "배송지변경", "배송사고", "보상요구"}
ACTION = {"주문취소", "반품문의", "교환문의"}
DETAIL = {"주문취소", "반품문의", "교환문의", "환불조회", "쿠폰문의", "배송지변경"}  # 주문서(get_order)가 근거인 의도
NEEDS_LIVE = {"주문취소", "반품문의", "교환문의", "배송지변경", "배송비문의"}  # 판단이 '출고·도착했나'에 달린 의도
# → 주문서상 도착 전(PRE_DELIVERY)인 주문만 배송 조회. 주문서가 이미 배송완료면 취소·주소 변경은 어차피 불가, 수령 시각은 주문 이력으로 충분

SOURCE_LABEL = {"shipments.status": "택배사 연동(실시간)", "orders.status": "주문서", "orders.claim": "주문서 클레임"}
# facts['<주문> 현재 상태'] 형식 (5번 verify 와 합의):
#   상태        안내할 현재 주문 상태 (주문 상태 어휘: 결제완료·상품준비중·배송중·배송완료·구매확정·클레임 상태)
#   배송        (구매확정 전 주문이고 상태와 다를 때만) 택배사 연동 상태: 출고전·배송지연
#   주문서 상태  (현재 상태와 다를 때만) 주문서 캐시 값 — 답변에 '아직 {주문서 상태}'로 쓰면 안 됨
#   출처        택배사 연동(실시간) · 주문서 · 주문서 클레임 · 주문서 (실시간 확인 불가)
#   내용        표기 그대로의 사실 조각 (' · ' 구분)
FACT_KEY = " 현재 상태"
ORDER_ID = re.compile(r"ORD-\d{8}-\d{4}")
ALL_WORDS = re.compile(r"전부|모두|둘\s*다|두\s*(개|건|주문)\s*다|다\s*(반품|교환|환불|취소)")


def _at(s):
    return dt.datetime.fromisoformat(s) if s else None


def _date(s):
    return dt.date.fromisoformat(s[:10]) if s else None


def kd(value):
    """ISO 문자열·date·datetime → '11월 30일(월)' / '11월 26일(목) 18:07'"""
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return korean_date(value.replace(microsecond=0).isoformat())
    if isinstance(value, dt.date):
        return korean_date(value.isoformat())
    return korean_date(value)


def _names(order, line_ids=None):
    return ", ".join(i["product_name"] for i in order["items"] if line_ids is None or i["line_id"] in line_ids)


def _josa(word, pair):
    """받침에 맞는 조사: _josa('배송중', '은는') → '은', _josa('결제완료', '이가') → '가'"""
    last = word[-1] if word else ""
    jong = ("가" <= last <= "힣" and (ord(last) - 0xAC00) % 28 > 0) or last in "013678"  # 영·일·삼·육·칠·팔
    return pair[0] if jong else pair[1]


def _q(word, pair):
    """'배송중'은 / '결제완료'는 처럼 따옴표 + 조사"""
    return f"'{word}'{_josa(word, pair)}"


# ------------------------------------------------------------------ 1) 주문 1건의 현재 상태
@dataclass
class LiveOrder:
    order_id: str
    status: str                  # 고객에게 안내할 현재 주문 상태 (주문 상태 어휘)
    delivery: str | None = None  # 배송 진행 상태 (shipments 어휘). None = 조회 안 함·실패
    source: str = "orders.status"
    parts: list = field(default_factory=list)    # 답변용 사실 조각 (표기 그대로)
    reasons: list = field(default_factory=list)  # 판단 이유 (trace)
    flags: list = field(default_factory=list)    # 불일치·주의 유형 (audit 집계 단위)
    basis: list = field(default_factory=list)    # 근거 문서 ID · 데이터 필드
    shipment: dict | None = None                 # 기준 시각으로 맞춘 배송 원본 (rules.decide 에 넘김)
    order_status: str = ""                       # 주문서(orders.status)가 말하는 상태 — 현재 상태와 다르면 사실에 같이 보여줌
    in_delivery: bool = False                    # 구매확정 전 주문 (배송 진행을 shipments 로 판단한 경우)
    region: str = ""                             # 제주·도서산간 (구매확정 전 주문만)
    alerts: list = field(default_factory=list)   # 의도와 상관없이 늘 보여줄 조각 (확인 불가 · 확인 필요)

    @property
    def unavailable(self):
        return "실시간 확인 불가" in self.flags

    @property
    def pending(self):
        """아직 도착 전인가 — 실시간 기준. 실시간 확인이 안 되면 주문서 기준"""
        if self.unavailable:
            return self.status in {"결제완료", "상품준비중", "배송중"}
        return self.delivery in IN_TRANSIT

    @property
    def head(self):
        return self.status + ("(배송지연)" if self.delivery == "배송지연" else "")

    @property
    def summary(self):
        return f"{self.head} — {' · '.join(self.parts)}" if self.parts else self.head

    def fact(self, detail=True):
        """답변 LLM·검증(5번)이 읽는 '<주문> 현재 상태' 값 — 형식은 FACT_KEY 위 주석.
        detail=False: 배송 진행 세부(예정일·이동·택배사)를 빼고 상태와 확인 불가·확인 필요만 (취소·반품 등 배송 질문이 아닐 때)"""
        label = SOURCE_LABEL.get(self.source) or self.source.replace("orders.status", "주문서")
        d = {"상태": self.status}
        if self.in_delivery and self.delivery and self.delivery != self.status:
            d["배송"] = self.delivery
        if self.order_status and self.order_status != self.status:
            d["주문서 상태"] = self.order_status
        d["출처"] = label
        parts = self.parts if detail else self.alerts
        if parts:
            d["내용"] = " · ".join(parts)
        return d

    def line(self):
        why = " · ".join(self.reasons) or "출처 일치"
        basis = f" ({' · '.join(self.basis)})" if self.basis else ""
        return f"현재 상태 {self.order_id}: {self.head} ← {self.source} — {why}{basis}"


def reconcile(order, shipment, now):
    """주문서(order 원본)와 배송(shipment: 원본 · 도구 결과 · 오류 dict · None=조회 안 함)으로 현재 상태를 정함"""
    lo = LiveOrder(order["order_id"], order["status"])
    order = _order_as_of(order, now, lo)
    lo.status = lo.order_status = order["status"]
    lo.in_delivery = order["status"] in MUTABLE
    if isinstance(shipment, dict) and "error" not in shipment:
        lo.shipment, cut = as_of(_normalize(shipment), now)
        lo.delivery = lo.shipment.get("status")
        if cut:
            if "기준 시각 이후 기록 제외" not in lo.flags:
                lo.flags.append("기준 시각 이후 기록 제외")
            lo.reasons.append(f"기준 시각 {kd(now)} 이후 배송 기록 {cut}건은 아직 일어나지 않은 일로 제외")
    if order["status"] in MUTABLE:
        _delivery_state(lo, order, shipment, now)
        _extras(lo, order, now)
    else:
        _lifecycle_state(lo, order, shipment, now)
    return lo


def _order_as_of(order, now, lo):
    """주문서도 같은 기준 시각으로 — status_history 중 now 이후 기록은 빼고 그 시점의 상태로 (평가 기준 시각 안에서는 바뀌지 않음)"""
    hist = order.get("status_history") or []
    keep = [h for h in hist if _at(h["at"]) <= now]
    if not keep or len(keep) == len(hist):
        return order
    lo.flags.append("기준 시각 이후 기록 제외")
    lo.reasons.append(f"주문서의 기준 시각 이후 상태 기록 {len(hist) - len(keep)}건 제외 → {keep[-1]['status']}")
    return {**order, "status": keep[-1]["status"]}


def _normalize(s):
    """도구 결과(recent_events)와 원본(events)을 같은 모양으로 — rules.installed() 도 events 를 봄"""
    return {**s, "events": s["recent_events"]} if "events" not in s and "recent_events" in s else s


def as_of(s, now):
    """기준 시각(now) 이후에 기록된 배송 이벤트는 아직 일어나지 않은 일 → 빼고 상태를 다시 맞춤. 반환: (배송, 뺀 건수)"""
    events = s.get("events") or []
    keep = [e for e in events if _at(e["at"]) <= now]
    late = bool(s.get("delivered_at")) and _at(s["delivered_at"]) > now
    if len(keep) == len(events) and not late:
        return s, 0
    s = {**s, "events": keep}
    if late:
        last = keep[-1]["status"] if keep else None
        s["delivered_at"] = None
        s["status"] = "배송지연" if last == "배송지연" else ("배송중" if keep else "출고전")
    return s, max(len(events) - len(keep), int(late))


def _last_event(s):
    if s.get("delivered_at"):
        return f"{kd(s['delivered_at'])} 배송완료"
    ev = s.get("events") or []
    return f"{kd(ev[-1]['at'])} {ev[-1]['status']}" if ev else s.get("status")


def _delivery_state(lo, order, raw, now):
    """구매확정 전 주문 — 배송 진행은 shipments 가 1순위"""
    ost = order["status"]
    if lo.shipment is None:
        code = raw.get("error") if isinstance(raw, dict) else None
        if code is None:
            lo.reasons.append("배송 조회 안 함 (이 의도에는 불필요) — 주문서 상태 그대로")
        elif code == "NO_SHIPMENT":
            lo.delivery = "출고전"
            lo.parts.append("배송 정보(택배사·운송장) 미등록")
            lo.reasons.append("배송 정보 미등록(NO_SHIPMENT) → 출고 전으로 봄")
        else:
            lo.flags.append("실시간 확인 불가")
            lo.source = "orders.status (실시간 확인 불가)"
            lo.alerts.append("주문서 기준 상태이며, 배송 조회 시스템 응답이 없어 실시간 배송 상태를 확인하지 못함 — 도착 예정일·배송완료 여부는 단정하지 않음")
            lo.parts.append(lo.alerts[-1])
            lo.reasons.append(f"배송 조회 실패({code}) → 주문서 상태만 '확인 불가' 표시와 함께 전달")
        return
    sst = lo.delivery
    lo.basis += ["SHIP-004 4항", f"shipments.status={sst}", f"orders.status={ost}"]
    live = LIVE_STATUS.get(sst)
    if live is None:  # 출고전·출고취소
        _before_shipping(lo, ost, sst)
        return
    lo.status, lo.source = live, "shipments.status"
    gap = PROGRESS[live] - PROGRESS[ost]
    if gap > 0:
        lo.flags.append("주문 상태 동기화 지연")
        lo.reasons.append(f"배송 상태는 shipments 기준: 주문서는 {ost}이나 {_last_event(lo.shipment)} 이벤트 있음")
        if order.get("sync_warning"):
            lo.basis.append("orders.sync_warning")
    elif gap < 0:
        lo.flags.append("주문서가 앞섬")
        lo.reasons.append(f"주문서는 {ost}이나 택배사 연동은 아직 {sst} — 실시간 배송 기준으로 안내")
    _delivery_parts(lo, now, ost if gap else None)


def _before_shipping(lo, ost, sst):
    s = lo.shipment
    if sst != "출고전":  # 출고취소 또는 처음 보는 상태 — 단정하지 않음
        lo.flags.append("출고취소-주문 불일치" if sst == "출고취소" else "알 수 없는 배송 상태")
        lo.reasons.append(f"택배사 연동은 {sst}인데 주문서는 {ost} — 상담원 확인 필요")
        lo.alerts.append(f"택배사 연동 상태 '{sst}' — 확인 필요")
        lo.parts.append(lo.alerts[-1])
        return
    if PROGRESS.get(ost, 0) > 0:
        lo.flags.append("출처 역전")
        lo.reasons.append(f"주문서는 {ost}이나 택배사 연동은 {sst} — 확인 필요")
    else:
        lo.reasons.append(f"출고 전 단계는 주문서 상태({ost})가 더 세분 → 주문서 기준")
    lo.parts.append("출고 전")
    if s.get("scheduled_ship_date"):
        lo.parts.append(f"출고 예정일 {kd(s['scheduled_ship_date'])}")
    if s.get("estimated_delivery_date"):
        lo.parts.append(f"도착 예정일 {kd(s['estimated_delivery_date'])}")
    if s.get("carrier"):
        lo.parts.append(s["carrier"])


def _delivery_parts(lo, now, stale_from):
    s = lo.shipment
    if s.get("delivered_at"):
        note = f" (택배사 연동 기준 · 주문서 상태 {_q(stale_from, '은는')} 동기화 지연)" if stale_from else ""
        lo.parts.append(f"{kd(s['delivered_at'])} 배송완료{note}")
        _late_note(lo, s)
    else:
        _eta_parts(lo, s, now)
        ev = s.get("events") or []
        if ev:
            where = f" ({ev[-1]['location']})" if ev[-1].get("location") else ""
            lo.parts.append(f"최근 이동 {kd(ev[-1]['at'])} {ev[-1]['status']}{where}")
        if stale_from:
            lo.parts.append(f"주문서 상태 {_q(stale_from, '은는')} 택배사 연동과 다름 — 택배사 연동 기준")
    if s.get("carrier"):
        lo.parts.append(s["carrier"])


def _eta_parts(lo, s, now):
    eta, first = s.get("estimated_delivery_date"), s.get("initial_estimated_delivery_date")
    if lo.delivery == "배송지연":
        lo.flags.append("배송지연")
        lo.reasons.append("택배사 연동은 배송지연 (주문서 '배송중'보다 세분)" + (f" · 예정일 {kd(first)} → {kd(eta)}" if first and first != eta else ""))
    if eta:
        txt = f"도착 예정일 {kd(eta)}" + (f" (최초 예정 {kd(first)}에서 변경)" if first and first != eta else "")
        if _date(eta) < now.date():
            lo.flags.append("도착 예정일 경과")
            lo.reasons.append(f"도착 예정일 {kd(eta)}이 기준일 {kd(now.date())}보다 이전인데 미도착")
            txt += " — 예정일이 지났으나 아직 배송완료 기록 없음"
        lo.parts.append(txt)
    if lo.delivery == "배송지연" and s.get("delay_reason"):
        lo.parts.append(f"지연 사유: {s['delay_reason']}")


def _late_note(lo, s):
    """지연됐다가 배송완료된 주문 — is_delayed 가 남아 있어도 '지금 지연 중'이 아님"""
    if not s.get("is_delayed"):
        return
    first = s.get("initial_estimated_delivery_date") or s.get("estimated_delivery_date")
    lo.flags.append("지연 후 배송완료")
    lo.reasons.append("is_delayed=True 이지만 배송완료 — 현재 지연 중으로 안내하지 않음")
    lo.parts.append(f"예정({kd(first)})보다 늦게 도착 — 현재 지연 중 아님" if first else "지연 후 도착 — 현재 지연 중 아님")
    comp = s.get("delay_compensation") or {}
    if comp.get("amount"):
        lo.parts.append(f"지연 보상 {comp.get('type', '')} {comp['amount']:,}원 {comp.get('status', '')}".replace("  ", " ").strip())


def _lifecycle_state(lo, order, raw, now):
    """구매확정·취소·클레임 주문 — 주문 시스템(orders)이 1순위, shipments 는 원 배송 결과"""
    ost, s, claim = order["status"], lo.shipment, order.get("claim") or {}
    lo.basis.append(f"orders.status={ost}")
    if isinstance(raw, dict) and raw.get("error") == "TOOL_UNAVAILABLE":
        lo.flags.append("실시간 확인 불가")
        lo.reasons.append("배송 조회 실패 → 배송·지연 보상 기록은 '확인 불가'")
        lo.parts.append("배송 조회 시스템 응답이 없어 배송 기록(지연·보상 포함)을 확인하지 못함")
    if ost == "취소완료":
        if s and s.get("status") != "출고취소":
            lo.flags.append("취소-출고 불일치")
            lo.reasons.append(f"주문서는 취소완료인데 택배사 연동은 {s.get('status')} — 확인 필요")
            lo.parts.append(f"택배사 연동은 {s.get('status')}로 표시됨 — 확인 필요")
        if claim:  # 취소 환불도 입금 예정일 전이면 '입금 완료'가 아님
            _claim_parts(lo, order, claim, now)
        return
    if claim:
        _claim_parts(lo, order, claim, now)
    if s and s.get("delivered_at"):
        lo.parts.append(f"{'원 배송 ' if claim else ''}{kd(s['delivered_at'])} 배송완료")
        if claim:
            lo.flags.append("원 배송 상태")
            lo.reasons.append("클레임 진행은 orders.claim 기준 — shipments 의 배송완료는 원 배송 결과라 현재 상태로 쓰지 않음")
        _late_note(lo, s)


def _claim_parts(lo, order, claim, now):
    lo.source = "orders.claim"
    lo.basis.append(f"orders.claim.status={claim['status']}")
    if claim["status"] != order["status"]:
        lo.parts.append(f"클레임 {claim['type']} {claim['status']}")
        lo.reasons.append(f"주문서 '{order['status']}'보다 클레임 진행 {_q(claim['status'], '이가')} 세분")
    targets = set(claim.get("target_lines") or [])
    if targets and len(targets) < len(order["items"]):
        lo.flags.append("부분 클레임")
        lo.basis.append("items[].line_status")
        inside = ", ".join(f"{i['product_name']}({i['line_status']})" for i in order["items"] if i["line_id"] in targets)
        lo.parts += [f"클레임 대상 상품: {inside}", f"대상 아님: {_names(order, {i['line_id'] for i in order['items']} - targets)}"]
        lo.reasons.append(f"주문 상태 {_q(order['status'], '은는')} 일부 상품에만 해당 (target_lines)")
    _pickup_parts(lo, claim, now)
    _refund_parts(lo, claim, now)
    if claim.get("exchange_to_option"):
        lo.parts.append("교환 희망 옵션 " + ", ".join(f"{k} {v}" for k, v in claim["exchange_to_option"].items()))
        lo.parts.append(f"재발송 운송장 {claim.get('reship_tracking') or '미등록'}")


def _pickup_parts(lo, claim, now):
    p = claim.get("pickup") or {}
    if not p or p.get("status") == "회수완료":
        return
    sched = p.get("scheduled_date")
    txt = f"회수 {p.get('status')}" + (f" (회수 예정일 {kd(sched)})" if sched else "")
    if sched and now.date() > _date(sched) + dt.timedelta(days=PICKUP_GRACE_DAYS):
        lo.flags.append("회수 예정일 경과")
        lo.reasons.append(f"회수 예정일 {kd(sched)} + {PICKUP_GRACE_DAYS}일이 지났는데 회수 상태 '{p.get('status')}' — 기록 갱신 여부 확인 필요")
        txt += " — 예정일이 한참 지났는데 회수 완료 기록 없음, 확인 필요"
    lo.parts.append(txt)


def _refund_parts(lo, claim, now):
    r = claim.get("refund") or {}
    if not r:
        return
    if not r.get("approved_at"):
        lo.parts.append("환불 승인 전 (회수·검수 후 승인)")
        return
    txt, exp = f"환불 승인 {kd(_at(r['approved_at']).date())}", r.get("expected_by")
    if exp and _date(exp) >= now.date():
        lo.flags.append("환불 입금 대기")
        lo.reasons.append(f"claim 은 {claim['status']}(승인)이지만 입금 예정일 {kd(exp)} 전 — 입금 완료로 단정하지 않음")
        txt += f" · 입금 예정일 {kd(exp)} (기준일 현재 예정일 전)"
    elif exp:
        txt += f" · 입금 예정일 {kd(exp)} 지남"
    lo.parts.append(txt)


def _extras(lo, order, now):
    """배송 지역 · 연동 시각 — 구매확정 전 주문에만 (도착 예정 안내에 영향)"""
    region = (order.get("shipping_address") or {}).get("region_type")
    if region and region != "일반":
        lo.region = region
        lo.parts.append(f"배송 지역 {region}")
        lo.basis.append("orders.shipping_address.region_type")
    synced = _at((lo.shipment or {}).get("last_synced_at"))  # trace 에만 (고객에게 의미 없음 — 조정기록 C14)
    if synced:
        lo.basis.append(f"shipments.last_synced_at={kd(synced)}")
    if synced and now - synced > dt.timedelta(hours=STALE_HOURS):
        hours = int((now - synced).total_seconds() // 3600)
        lo.flags.append("연동 오래됨")
        lo.reasons.append(f"택배사 연동이 기준 시각보다 {hours}시간 전 ({kd(synced)}) — 그 사이 바뀌었을 수 있음")


# ------------------------------------------------------------------ 2) 대상 주문 확정
@dataclass
class Targets:
    orders: list                                   # 확정된 대상 주문 (원본)
    ambiguous: bool = False                        # 후보가 여럿 → 되묻기
    unowned: list = field(default_factory=list)    # 질문에 나왔지만 이 고객 주문이 아닌 번호 → 조회 불가 안내용
    reference: dict | None = None                  # 대상이 없을 때 참고로만 보여줄 주문 (최근 배송완료)
    note: str = ""                                 # 판단 이유
    checked: dict = field(default_factory=dict)    # 확정하며 만든 {주문번호: LiveOrder}
    basis: list = field(default_factory=list)      # 근거 (문서 ID · 데이터 필드) — 8번 trace 계약

    def line(self):
        flag = " (모호)" if self.ambiguous else ""
        return f"대상 주문: {[o['order_id'] for o in self.orders]}{flag} — {self.note}"

    def as_tuple(self):
        """8번(운영) 제안의 resolve_orders 반환 계약 (주문, 모호 여부, 이유, 근거)"""
        return self.orders, self.ambiguous, self.note, self.basis


def resolve_targets(orders, query, intents, picked, fetch, now, context=()):
    """대상 주문 확정. orders = 이 고객 주문(최신순), picked = LLM 이 고른 주문, fetch(주문번호) → 배송 원본 또는 오류 dict,
    context = 맥락으로만 언급된 의도 (2번 intent_v2 의 ir.context — 대상 찾기에만 참고)"""
    intents = set(intents)
    owned = {o["order_id"]: o for o in orders}
    said = list(dict.fromkeys(ORDER_ID.findall(query)))
    if said:
        other = [i for i in said if i not in owned]
        note = f"질문에 나온 주문번호 {said}" + (f" · {other} 는 이 고객 주문에 없음 → 다른 주문으로 대신하지 않음" if other else "")
        return Targets([owned[i] for i in said if i in owned], unowned=other, note=note, basis=["query", "orders.customer_id"])
    if picked:
        kept, dropped = dedupe_same_product(picked, query)
        note = "LLM 이 고객 주문 목록에서 고른 주문"
        if dropped:
            note += f" · 같은 상품의 이전 주문 {[o['order_id'] for o in dropped]} 제외 (주문번호·날짜로 구분하지 않으면 최근 주문)"
        if len(kept) > MAX_TARGETS:
            note += f" · {len(kept)}건 중 최근 {MAX_TARGETS}건"
        return Targets(kept[:MAX_TARGETS], note=note, basis=["classify.order_ids"] + (["items[].product_id", "orders.ordered_at"] if dropped else []))
    if intents & SHIPPING:
        return _shipping_targets(orders, intents, fetch, now)
    if "환불조회" in intents:
        return _refund_targets(orders, now)
    if "쿠폰문의" in intents and ({"주문취소", "반품문의"} & set(context) or re.search("취소|환불|반품", query)):
        hits = [o for o in orders if o["status"] in {"취소완료", "환불완료"}][:3]
        return Targets(hits, note="쿠폰 복원 문의 → 취소·환불된 주문 (REF-017)", basis=["orders.status"])
    if intents and intents <= ACTION:
        return _action_targets(orders, intents, fetch, now)
    return Targets([], note="대상 주문이 필요 없는 문의")


def dedupe_same_product(picked, query):
    """같은 상품을 여러 번 산 경우, 고객이 '전부·둘 다'라고 하지 않았으면 최근 주문만 남김. 반환: (남긴 것, 뺀 것)"""
    if len(picked) < 2 or ALL_WORDS.search(query):
        return list(picked), []
    kept, dropped, seen = [], [], set()
    for o in sorted(picked, key=lambda o: o["ordered_at"], reverse=True):
        pids = {i["product_id"] for i in o["items"]}
        (dropped if pids & seen else kept).append(o)
        seen |= pids
    return kept, dropped


def check_live(orders, fetch, now, statuses=MUTABLE):
    """주문서 상태가 statuses 인 주문만 실시간 배송 확인 → {주문번호: LiveOrder}.
    구매확정·취소·클레임 주문은 배송 단계가 끝나 주문서로 충분 (불필요한 조회를 하지 않음)"""
    return {o["order_id"]: reconcile(o, fetch(o["order_id"]), now) for o in orders if o["status"] in statuses}


def _shipping_targets(orders, intents, fetch, now):
    live = check_live(orders, fetch, now, MUTABLE if RECHECK_DELIVERED else PRE_DELIVERY)
    pending = [o for o in orders if o["order_id"] in live and live[o["order_id"]].pending]
    base = f"실시간 확인 {len(live)}건 중 도착 전 {len(pending)}건"
    basis = ["SHIP-004 4항", "shipments.status", "orders.status"] + (["SHIP-009 1항"] if "배송사고" in intents else [])
    if "배송사고" in intents:
        recent = [o for o in orders if _delivered_within(live.get(o["order_id"]), now, LOST_REPORT_DAYS)]
        pick, why = (recent, f"배송완료 {LOST_REPORT_DAYS}일 이내 주문 (SHIP-009 1항 미수령 신고 기한)") if recent else (pending, "도착 전 주문 (운송 중 사고)")
    elif intents & {"배송지연", "보상요구"}:
        delayed = [o for o in pending if (live[o["order_id"]].shipment or {}).get("is_delayed")]
        pick, why = (delayed, "지연 표시된 도착 전 주문") if delayed else (pending, "도착 전 주문")
    elif "배송지변경" in intents:
        before = [o for o in pending if live[o["order_id"]].delivery == "출고전"]
        pick, why = (before, "출고 전 주문") if before else (pending, "도착 전 주문")
    else:
        pick, why = pending, "도착 전 주문 전부"
    if pick:
        return Targets(pick[:MAX_TARGETS], note=f"{base} → {why}", checked=live, basis=basis)
    ref = latest_delivered(orders, live)
    if ref and intents & {"배송지연", "보상요구"}:  # '늦게 왔다'는 이미 받은 주문 이야기
        return Targets([ref["order"]], note=f"{base} → 진행 중 배송 없음 · 지연·보상 문의라 최근 배송완료 주문을 대상으로", checked=live,
                       basis=basis + [ref["source"]])
    oid = ref["order"]["order_id"] if ref else ""
    note = f"{base} → 진행 중 배송 없음: 대상 없음" + (f" · 최근 배송완료 {oid}{_josa(oid, '은는')} 참고로만" if ref else "")
    return Targets([], reference=ref, note=note, checked=live, basis=basis + ([ref["source"]] if ref else []))


def _delivered_within(lo, now, days):
    at = _at(((lo and lo.shipment) or {}).get("delivered_at"))
    return bool(at) and now - at <= dt.timedelta(days=days)


def latest_delivered(orders, live):
    """가장 최근 배송완료 주문 — 실시간 확인한 주문은 shipments, 종결 주문(구매확정 등)은 주문 이력의 배송완료 시각"""
    for o in orders:
        lo = live.get(o["order_id"])
        if lo:
            if (lo.shipment or {}).get("delivered_at"):
                return {"order": o, "delivered_at": lo.shipment["delivered_at"], "source": "shipments.delivered_at"}
            continue
        at = next((h["at"] for h in reversed(o.get("status_history", [])) if h["status"] == "배송완료"), None)
        if at:
            return {"order": o, "delivered_at": at, "source": "orders.status_history"}
    return None


def _refund_pending(r, now):
    return not r.get("approved_at") or (r.get("expected_by") and _date(r["expected_by"]) >= now.date())


REFUND_BASIS = ["orders.claim.refund.approved_at", "orders.claim.refund.expected_by"]


def _refund_targets(orders, now):
    refunds = [o for o in orders if (o.get("claim") or {}).get("refund")]
    pending = [o for o in refunds if _refund_pending(o["claim"]["refund"], now)]
    if pending:
        return Targets(pending[:MAX_TARGETS], note="입금 전 환불 (승인 전이거나 입금 예정일 전)", basis=REFUND_BASIS)
    return Targets(refunds[:1], note="진행 중 환불 없음 → 가장 최근 환불" if refunds else "환불 내역 없음", basis=REFUND_BASIS)


def _action_targets(orders, intents, fetch, now):
    """취소·반품·교환인데 대상 언급이 없음 → 상태가 맞는 주문만 후보. 1건이면 대상, 여럿이면 되묻기"""
    live = check_live(orders, fetch, now, PRE_DELIVERY)
    if "주문취소" in intents:
        cands, why = [o for o in orders if o["order_id"] in live and live[o["order_id"]].pending], "도착 전 주문"
    else:
        cands, why = [o for o in orders if not o.get("claim") and _received(o, live)], "받은 주문(진행 중 클레임 없음)"
    basis = ["shipments.status", "orders.status"] + ([] if "주문취소" in intents else ["orders.claim"])
    if len(cands) == 1:
        return Targets(cands, note=f"{why} 후보 1건뿐 → 되묻지 않고 대상으로 확정 (실행 전 고객 확인은 규칙 단계, REF-003 6항)",
                       checked=live, basis=basis)
    return Targets((cands or orders)[:3], ambiguous=True, note=f"{why} {len(cands)}건 → 후보를 보여주고 되묻기", checked=live, basis=basis)


def _received(order, live):
    lo = live.get(order["order_id"])
    return lo.status == "배송완료" if lo else order["status"] in {"배송완료", "구매확정"}


def needs_shipment(order, intents):
    """이 주문에 배송 조회가 필요한가 — 배송 의도는 항상, 판단이 출고·도착에 달린 의도는 주문서상 도착 전일 때만"""
    if intents & SHIPPING:
        return True
    return bool(intents & NEEDS_LIVE) and order["status"] in PRE_DELIVERY


# ------------------------------------------------------------------ 3) 안전한 도구 호출
_POOL = cf.ThreadPoolExecutor(max_workers=4, thread_name_prefix="live-tool")
NO_RETRY = {"escalate_to_agent"}  # 호출 자체가 행동 — 재시도·캐시하면 중복 실행
LIST_TOOLS = {"list_orders", "list_coupons", "search_knowledge"}
REQUIRED = {"get_order": ("order_id", "status"), "get_shipment": ("status",), "get_return_conditions": ("product_id",)}
TOOL_LABEL = {"list_orders": "주문 목록", "get_order": "주문 상세", "get_shipment": "배송 조회", "get_return_conditions": "반품 조건",
              "search_knowledge": "정책 검색", "list_coupons": "쿠폰", "get_customer_profile": "회원 정보", "escalate_to_agent": "상담원 연결"}
FAULTS = {"ok", "timeout", "error", "malformed", "empty"}  # + 'slow:초', 'stale:시간'
TRANSIENT = {"TIMEOUT", "UNAVAILABLE", "SERVICE_UNAVAILABLE", "INTERNAL_ERROR", "TOOL_ERROR"}  # 오류 응답이지만 일시 장애


def invalid(name, raw):
    """응답 모양 검사. 업무 오류({'error': NOT_FOUND 등})는 정상 응답으로 본다 (재시도해도 같음)"""
    if name in LIST_TOOLS:
        return None if isinstance(raw, list) else "응답 형식 오류"
    if not isinstance(raw, dict):
        return "응답 형식 오류"
    if "error" in raw:  # 업무 오류는 정상 응답, 일시 장애 코드(TIMEOUT 등)만 재시도 대상
        return f"오류 응답 {raw['error']}" if raw["error"] in TRANSIENT else None
    missing = [k for k in REQUIRED.get(name, ()) if k not in raw]
    return f"응답 필드 누락 {missing}" if missing else None


def unavailable(name, why, tries):
    """실패를 '확인 불가' 사실로 — 답변 LLM 은 이 값을 보고 추측 대신 확인 불가를 안내 (verify.UNKNOWN_ERROR · MAN-001 E11)"""
    return {"error": "TOOL_UNAVAILABLE", "tool": name, "reason": why, "attempts": tries,
            "확인 불가": f"{TOOL_LABEL.get(name, name)} 시스템이 일시적으로 응답하지 않아 지금은 확인할 수 없습니다"}


def parse_faults(text):
    """'get_shipment=timeout,ok;get_order=error' → {'get_shipment': ['timeout', 'ok'], 'get_order': ['error']} (데모·테스트용)"""
    out = {}
    for part in filter(None, (p.strip() for p in (text or "").split(";"))):
        name, _, kinds = part.partition("=")
        kinds = [k.strip() for k in kinds.split(",") if k.strip()] or ["timeout"]
        bad = [k for k in kinds if k not in FAULTS and not re.fullmatch(r"(slow|stale):\d+(\.\d+)?", k)]
        if bad or name.strip() not in SPECS:
            raise ValueError(f"장애 주입 형식 오류: {part}")
        out[name.strip()] = kinds
    return out


def _arg(args):
    return ", ".join(str(v) for v in args.values())


class SafeCaller:
    """ToolBox 를 감싸는 호출 래퍼. call() → (원본, 표시용): 원본(ISO 날짜)은 코드 판단용, 표시용은 ToolBox 와 같은 규칙(korean_dates)

    - 타임아웃·예외·응답 형식 오류 → 1회 재시도 → 그래도 실패면 TOOL_UNAVAILABLE 사실 (문항 전체가 에러로 끝나지 않음)
    - 한 도구가 끝내 실패하면 같은 요청 안의 이후 호출은 바로 '확인 불가' (장애 중 지연 누적 방지)
    - 같은 도구·같은 인자는 요청 안에서 한 번만 실행 — 7번 MemoTools 흡수 (C3). 건너뛴 호출은 tool_calls 에 남기지 않고 trace_line() 한 줄로.
      escalate_to_agent 는 호출 자체가 행동이라 재시도·캐시하지 않음
    - customer_id 는 ToolBox 의 세션 값만 쓰인다 (도구 메서드가 self.customer_id 사용, 인자로 온 값은 무시)
    - faults = {'get_shipment': ['timeout', 'ok']}: 호출 시도마다 하나씩 소비, 마지막 값은 반복 (테스트·데모용 장애 주입)
    """

    def __init__(self, toolbox, timeout=TOOL_TIMEOUT, retries=RETRIES, faults=None):
        self.toolbox, self.timeout, self.retries = toolbox, timeout, retries
        faults = parse_faults(faults) if isinstance(faults, str) else (faults or {})
        self.faults = {k: list(v) if isinstance(v, (list, tuple)) else [v] for k, v in faults.items()}
        self.cache, self.down, self.lines, self.failures, self.skipped = {}, set(), [], [], []

    def call(self, name, args=None):
        args = dict(args or {})
        key = (name, json.dumps(args, sort_keys=True, ensure_ascii=False, default=str))
        if key in self.cache:
            self.skipped.append(f"{name}({_arg(args)})")
            return self.cache[key]
        prepare = getattr(self.toolbox, "prepare", None)  # ToolBox 와 같은 인자 정리 (v9: 상담원 요약 개인정보 가림)
        args = prepare(name, args) if prepare and name in SPECS else args
        raw, tries, why = self._attempts(name, args)
        if why:
            raw = unavailable(name, why, tries)
            self.failures.append((name, _arg(args), why))
        shown = self._log(name, args, raw, tries, why)
        if name not in NO_RETRY:
            self.cache[key] = (raw, shown)
        return raw, shown

    def shown(self, name, args=None):
        """workflow 의 toolbox.call(name, args) 자리에 그대로 넣을 수 있는 형태"""
        return self.call(name, args)[1]

    def shipment(self, order_id):
        """resolve_targets 의 fetch"""
        return self.call("get_shipment", {"order_id": order_id})[0]

    def call_json(self, name, args=None):
        """ToolBox.call_json 자리"""
        return json.dumps(self.shown(name, args), ensure_ascii=False, default=str)

    def take_lines(self):
        """아직 trace 에 옮기지 않은 재시도·실패 줄을 꺼냄 (같은 줄을 두 번 남기지 않게)"""
        lines, self.lines = self.lines, []
        return lines

    def trace_line(self):
        """MemoTools.trace_line 과 같은 형식"""
        return f"중복 조회 생략 {len(self.skipped)}회: {', '.join(self.skipped)}" if self.skipped else None

    def e11(self, intents):
        """지금까지의 실패 중 이 의도의 필수 조회가 있으면 E11 신호 (판단은 5번)"""
        return e11_signal(intents, self.failures)

    def _attempts(self, name, args):
        if name not in SPECS or not callable(getattr(self.toolbox, name, None)):
            return {"error": "UNKNOWN_TOOL"}, 1, None
        if name in self.down:
            return None, 0, "같은 요청에서 앞선 호출이 실패해 생략"
        tries, why = (1 if name in NO_RETRY else 1 + self.retries), None
        for n in range(1, tries + 1):
            try:
                raw = _POOL.submit(self._once, name, args).result(timeout=self.timeout)
                why = invalid(name, raw)
            except TimeoutError:
                why = "타임아웃"
            except Exception as e:  # 도구 내부 예외가 문항 전체를 죽이지 않게
                why = f"예외 {type(e).__name__}"
            if not why:
                if n > 1:
                    self.lines.append(f"도구 {name}({_arg(args)}): {n - 1}회 실패 후 재시도 성공")
                return raw, n, None
        self.down.add(name)
        self.lines.append(f"도구 {name}({_arg(args)}): {why} {tries}회 → '확인 불가'로 전달 (이 요청의 이후 {name} 호출은 생략)")
        return None, tries, why

    def _once(self, name, args):
        kind = self._next_fault(name)
        if kind == "timeout":
            raise TimeoutError("주입된 타임아웃")
        if kind == "error":
            raise ConnectionError("주입된 장애")
        if kind == "malformed":
            return "<html>502 Bad Gateway</html>"
        if kind == "empty":
            return {}
        if kind.startswith("slow:"):
            time.sleep(float(kind[5:]))
        raw = getattr(self.toolbox, name)(**args)
        if kind.startswith("stale:") and isinstance(raw, dict) and raw.get("last_synced_at"):
            raw = {**raw, "last_synced_at": (_at(raw["last_synced_at"]) - dt.timedelta(hours=float(kind[6:]))).isoformat()}
        return raw

    def _next_fault(self, name):
        queue = self.faults.get(name)
        if not queue:
            return "ok"
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def _log(self, name, args, raw, tries, why):
        """ToolBox.record 로 같은 형식 기록(평가 러너·트레이스가 그대로 읽음) → 표시용 결과. record 가 없는 가짜 ToolBox 는 직접"""
        extra = {**({"attempts": tries} if tries != 1 else {}), **({"failure": why} if why else {})}
        record = getattr(self.toolbox, "record", None)
        if record:
            return record(name, args, raw, **extra)
        shown = localize_dates(raw) if self.toolbox.opts.get("korean_dates") else raw
        logged = {**args, "customer_id": self.toolbox.customer_id} if name in SESSION_BOUND else args
        self.toolbox.res.tool_calls.append({"tool": name, "args": logged, "result": shown, **extra})
        return shown


# ------------------------------------------------------------------ 4) 사실 묶음
@dataclass
class LiveFacts:
    facts: dict                                   # workflow facts 에 합칠 것 (기존 키 '<주문> 배송'·'<주문> 주문 상세' 유지 + '<주문> 현재 상태')
    orders: dict = field(default_factory=dict)    # {주문번호: LiveOrder}
    lines: list = field(default_factory=list)     # trace
    unavailable: list = field(default_factory=list)  # [(도구, 인자, 이유)]
    e11: dict | None = None                       # 필수 조회 실패 신호 (MAN-001 E11) — 연결 판단은 5번
    tool_lines: list = field(default_factory=list)  # 도구 재시도·실패 줄 (span 의 note/warn)
    reference: dict | None = None                 # 대상이 없을 때 참고 주문

    def required(self, intents=()):
        """답변에 표기 그대로 나와야 할 이 영역의 사실 — 5번 required 의 입력 (조정기록 C2). v10 은 v8 검증 목록에 합침
        · 참고 주문의 배송완료일 · 주문서 캐시와 다른 현재 상태(예: 배송완료) · 배송 질문의 제주·도서산간 지역"""
        need = [kd(_at(self.reference["delivered_at"]).date())] if self.reference else []
        for lo in self.orders.values():
            if lo.status != lo.order_status and not lo.unavailable:
                need.append(lo.status)
            if lo.region and set(intents) & SHIPPING:
                need.append(lo.region)
        return list(dict.fromkeys(need))

    def decisions(self):
        """8번 span.decide_all 용 (무엇, 이유, 누가, 개입 여부, 근거). 주문서 값을 실시간 값으로 덮어쓰거나 확인 불가면 '개입'"""
        out = [(f"{oid} {lo.head}", " · ".join(lo.reasons) or "출처 일치", "code",
                lo.status != lo.order_status or lo.unavailable, lo.basis) for oid, lo in self.orders.items()]
        if self.reference:
            out.append(("진행 중 배송 없음", reference_text(self.reference), "code", False, [self.reference["source"]]))
        return out

    @property
    def shipments(self):
        """rules.decide(shipments=...) 에 넘길 기준 시각 배송 원본 (events 정규화됨). 조회 안 한 주문은 없음 → 규칙이 원본으로 대체"""
        return {oid: lo.shipment for oid, lo in self.orders.items() if lo.shipment}

    def effective(self, order):
        """4번 규칙용: 주문 상태를 현재 상태로 바꾼 사본"""
        return effective(order, self.orders)


def effective(order, live_orders):
    """주문 상태를 현재 상태로 바꾼 사본 — 규칙의 상태 기반 판단(취소·배송지 변경)이 주문서 캐시가 아니라 실시간 기준으로 돌게.
    live_orders = LiveFacts.orders 또는 Targets.checked (되묻기 후보)"""
    lo = live_orders.get(order["order_id"])
    return {**order, "status": lo.status, "status_source": lo.source} if lo and lo.status != order["status"] else order


# 의도별 필수 조회 — 재시도 후에도 실패하면 답할 근거가 없음 (MAN-001 E11 "정책·시스템 정보로 답변 근거를 찾을 수 없는 경우")
ESSENTIAL = {
    "list_orders": SHIPPING | DETAIL,
    "get_shipment": SHIPPING | {"주문취소"},   # 취소·주소 변경은 출고 여부가 판단 근거
    "get_order": DETAIL - {"쿠폰문의"},
    "get_return_conditions": {"반품문의", "교환문의"},
    "list_coupons": {"쿠폰문의"},
    "get_customer_profile": {"적립금문의", "회원등급"},
}


def e11_signal(intents, failures):
    """필수 조회 실패 → {"code": "E11", "reason", "basis", "tools"} 또는 None. 부가 조회(정책 검색 등) 실패는 신호 아님"""
    intents = set(intents)
    hit = [(name, arg, why) for name, arg, why in failures if intents & ESSENTIAL.get(name, set())]
    if not hit:
        return None
    name, arg, why = hit[0]
    return {"code": "E11", "reason": f"필수 조회 {TOOL_LABEL.get(name, name)}({arg}) 실패: {why} — 답변 근거 없음",
            "basis": "MAN-001 E11", "tools": list(dict.fromkeys(h[0] for h in hit))}


def current_states(facts):
    """facts 의 '<주문> 현재 상태' → {주문번호: 값} (5번 verify 가 캐시 상태 대신 읽을 값)"""
    return {k[:-len(FACT_KEY)]: v for k, v in facts.items() if k.endswith(FACT_KEY) and isinstance(v, dict)}


def build_facts(caller, targets, intents, now):
    """확정된 주문들의 사실 묶음 — 출처 우선순위 반영 + 판단 이유 trace + 도구 실패는 '확인 불가' 사실"""
    intents = set(intents)
    out = LiveFacts({}, lines=[targets.line()])
    for oid in targets.unowned:  # 소유자 검증 결과(FORBIDDEN·NOT_FOUND)를 그대로 사실로 — 다른 주문으로 대신하지 않음
        out.facts[f"{oid} 주문 상세"] = caller.shown("get_order", {"order_id": oid})
    for o in targets.orders:
        oid, ship = o["order_id"], None
        if intents & DETAIL:
            out.facts[f"{oid} 주문 상세"] = caller.shown("get_order", {"order_id": oid})
        if needs_shipment(o, intents):
            ship, shown = caller.call("get_shipment", {"order_id": oid})
            # 배송 원문은 배송 질문일 때만 사실로. 취소·반품 등은 '현재 상태' 한 줄로 충분 (택배사·예정일을 억지로 답에 넣게 하지 않음)
            if intents & (SHIPPING | {"배송비문의"}) or "error" in ship:
                out.facts[f"{oid} 배송"] = shown
        lo = reconcile(o, ship, now)
        out.orders[oid] = lo
        detail = bool(intents & (SHIPPING | {"배송비문의"})) or not lo.in_delivery  # 배송 질문이 아니면 배송 진행 세부는 뺌
        fact = lo.fact(detail)
        if len(fact) > 2 or lo.flags:  # 상태·출처뿐이면 주문 목록과 같은 정보 → 넣지 않음
            out.facts[oid + FACT_KEY] = fact
        out.lines.append(lo.line())
    if targets.reference:
        out.facts["진행 중 배송"] = reference_text(targets.reference)
        out.reference = targets.reference
    out.tool_lines = caller.take_lines()
    out.lines += out.tool_lines
    out.unavailable, out.e11 = list(caller.failures), caller.e11(intents)
    if out.e11:
        out.lines.append(f"E11 신호: {out.e11['reason']} (MAN-001 E11 — 연결 여부는 신뢰성 단계가 판단)")
    return out


def reference_text(ref):
    o = ref["order"]
    return f"없음 — 도착 전인 주문이 없습니다. 참고: 가장 최근 배송완료 주문은 {o['order_id']}({_names(o)}), {kd(ref['delivered_at'])} 배송완료"


def answer_facts(facts, live_orders=None):
    """답변 LLM 에 보여줄 조회 결과 — 주문 목록 상태는 현재 상태로, 장애 결과는 오류 코드 없이 '확인 불가' 문장만
    (SEC-016: 내부 오류 코드 비노출). 검증(5번)은 원본 facts 로 한다"""
    out = {}
    for key, val in facts.items():
        if isinstance(val, dict) and val.get("error") == "TOOL_UNAVAILABLE":
            val = {"확인 불가": val["확인 불가"]}
        elif key == "주문 목록" and live_orders:
            val = patch_rows(val, live_orders)
        out[key] = val
    return out


def patch_rows(rows, live_orders):
    """list_orders 줄의 주문서 상태를 현재 상태로 바꿈 (답변 컨텍스트용 — 검증용 원본 facts 는 그대로)"""
    if not isinstance(rows, list):
        return rows
    out = []
    for r in rows:
        lo = live_orders.get(r.get("order_id"))
        out.append({**r, "status": lo.status, "주문서 상태": r["status"]} if lo and lo.status != r.get("status") else r)
    return out


def audit(orders, shipments, now):
    """전체 데이터 정합성 점검 — 불일치·주의 유형별 건수와 예시 주문 (제안서 1절 표, 데이터 갱신 시 재실행)"""
    counts, examples = Counter(), {}
    for o in orders:
        for f in reconcile(o, shipments.get(o["order_id"]), now).flags:
            counts[f] += 1
            examples.setdefault(f, o["order_id"])
    return counts, examples
