"""데이터 로딩 — data/ 의 파일을 한 번만 읽어 모듈 상수로 제공"""
import datetime as dt
import json
import pathlib
import re

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
KST = dt.timezone(dt.timedelta(hours=9))
DEFAULT_NOW = dt.datetime(2026, 11, 28, 14, 0, tzinfo=KST)  # 평가셋 now_window(11/28 10~17시) 안의 시각


def load_json(rel):
    return json.loads((DATA / rel).read_text(encoding="utf-8"))


def load_policy_docs():
    """정책 문서(.md)를 '## [DOC_ID] 제목' 단위로 나누고 yaml 메타데이터를 읽음"""
    docs = []
    for f in sorted((DATA / "knowledge").glob("*.md")):
        for chunk in re.split(r"\n(?=## \[)", f.read_text(encoding="utf-8"))[1:]:
            meta = yaml.safe_load(re.search(r"```yaml\n(.*?)```", chunk, re.S).group(1))
            body = re.sub(r"```yaml\n.*?```", "", chunk, flags=re.S).strip().removesuffix("---").strip()
            docs.append({"meta": meta, "text": body})
    return docs


def load_eval(rel="eval/eval_public.jsonl"):
    return [json.loads(line) for line in (DATA / rel).read_text(encoding="utf-8").splitlines() if line.strip()]


def session_now(session):
    """세션의 now (없으면 기본 시각)"""
    now = (session or {}).get("now")
    return dt.datetime.fromisoformat(now) if now else DEFAULT_NOW


CUSTOMERS = {c["customer_id"]: c for c in load_json("system/customers.json")}
ORDER_LIST = load_json("system/orders.json")
ORDERS = {o["order_id"]: o for o in ORDER_LIST}
SHIPMENTS = {s["order_id"]: s for s in load_json("system/shipments.json")}
RETURNS = {r["product_id"]: r for r in load_json("system/product_return_conditions.json")}
PRODUCTS = {p["product_id"]: p for p in load_json("system/products.json")}
COUPONS = load_json("system/coupons.json")
POLICY_DOCS = load_policy_docs()
