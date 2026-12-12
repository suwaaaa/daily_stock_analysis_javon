# -*- coding: utf-8 -*-
"""Import holdings from a broker position screenshot into the portfolio ledger.

Eastmoney (and most broker apps) expose no public API for a personal holding
list, so the supported path is a screenshot: the configured vision model reads
the position rows and the parsed result is written as *opening buy trades*.
Those synthetic trades carry a dedicated ``trade_uid`` prefix, so a later
import replaces exactly the rows a previous import created and never touches
trades the user entered by hand.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date
from typing import Any, Dict, Iterable, List, Optional

from data_provider.base import canonical_stock_code, normalize_stock_code
from src.core.trading_calendar import get_market_for_stock
from src.services.image_stock_extractor import call_vision_model

logger = logging.getLogger(__name__)

SCREENSHOT_TRADE_UID_PREFIX = "portfolio-screenshot:"
MAX_VISION_TOKENS = 4096
# Serverless (Vercel Hobby) caps a function at 60s: keep timeout * attempts
# plus the Telegram download inside that budget.
VISION_TIMEOUT_SECONDS = 22
VISION_ATTEMPTS = 2
# A trade screenshot is parsed only after the holdings pass came back empty, so
# the second call must stay inside whatever budget the first one left over.
TRADE_TIMEOUT_SECONDS = 14
TRADE_ATTEMPTS = 1

POSITION_IMPORT_PROMPT = """请分析这张持仓截图（例如东方财富 App 的「持仓」页面），提取其中每一只持仓的股票代码、名称、持仓数量与成本价。

输出格式：仅返回 JSON 数组，不要 markdown、不要解释。
每个元素为对象：{"code":"股票代码","name":"股票名称","quantity":持仓数量,"cost_price":成本价,"confidence":"high|medium|low"}

规则：
- code：必填。A 股 6 位（如 600519）、场内 ETF 6 位（如 510300）、港股 5 位（如 00700）、美股 1-5 字母（如 AAPL）。
- name：图中可见时填写（如 贵州茅台、券商ETF）。
- quantity：必填，持仓数量（股/份）。带千分位逗号或「万」单位时换算为数字：1,200 → 1200，1.2万 → 12000。
- cost_price：必填，成本价（元/港元/美元）。若图中只显示成本金额，请用成本金额 ÷ 数量计算；不要把现价当成本价。
- confidence：必填，识别置信度，high=确定、medium=较确定、low=不确定。
- 跳过汇总行（总资产、总市值、当日盈亏、持仓盈亏、可用资金、仓位占比等），只提取具体持仓。
- 若图片不是持仓截图或没有可识别的持仓，返回：[]

示例：[{"code":"600519","name":"贵州茅台","quantity":100,"cost_price":1450.5,"confidence":"high"}]"""

TRADE_IMPORT_PROMPT = """请分析这张成交记录截图（例如东方财富 App 的「成交记录」「历史成交」「交割单」页面），提取其中每一笔成交。

输出格式：仅返回 JSON 数组，不要 markdown、不要解释。
每个元素为对象：{"trade_date":"2026-12-08","side":"买入","code":"600515","name":"海南机场","quantity":300,"price":2.370,"amount":711,"fee":0.5}

规则：
- trade_date：必填，成交日期，写成 YYYY-MM-DD。图中只给月日时补当前年份。
- side：必填，「买入」或「卖出」。图中用「证券买入/证券卖出/买/卖/B/S」时换算成买入或卖出。
- code：必填。A 股 6 位（如 600519）、场内 ETF 6 位（如 560860）、港股 5 位（如 00700）、美股 1-5 字母（如 AAPL）。
- name：图中可见时填写（如 海南机场）。
- quantity：必填，成交数量（股/份）。带千分位逗号时换算为数字：1,200 → 1200。
- price：必填，成交均价（元/港元/美元）。不要把成交金额当成交价。
- amount：成交金额，可空；图上可见时填写。
- fee：手续费合计（佣金+印花税+过户费），可空；图上可见时填写。
- 跳过汇总行（总成交额、总手续费、合计等），一笔成交一个元素。
- 若图片不是成交记录，或没有可识别的成交，返回：[]

示例：[{"trade_date":"2026-12-08","side":"卖出","code":"600515","name":"海南机场","quantity":300,"price":2.370,"amount":711,"fee":0.5}]"""


class PositionImportError(ValueError):
    """Raised when a screenshot cannot be parsed into holdings."""


def _to_number(value: Any) -> Optional[float]:
    """Parse a holding number that may carry separators, currency or 万 units."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if number == number else None

    text = str(value).strip()
    if not text:
        return None
    text = text.replace(",", "").replace("，", "").replace(" ", "")
    text = re.sub(r"[¥￥$%]", "", text)
    text = re.sub(r"(元|股|份|港元|美元|USD|HKD|CNY)$", "", text, flags=re.IGNORECASE)

    multiplier = 1.0
    if text.endswith("万"):
        multiplier = 10000.0
        text = text[:-1]
    elif text.endswith("亿"):
        multiplier = 100000000.0
        text = text[:-1]

    try:
        return float(text) * multiplier
    except (TypeError, ValueError):
        return None


def _extract_json_array(raw_text: str) -> List[Any]:
    """Pull the JSON array out of a model response wrapped in fences or prose."""
    text = (raw_text or "").strip()
    if not text:
        raise PositionImportError("Vision 模型返回为空")

    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)

    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1 or end < start:
        raise PositionImportError(f"未找到 JSON 数组：{text[:120]}")

    try:
        payload = json.loads(text[start : end + 1])
    except json.JSONDecodeError as exc:
        raise PositionImportError(f"无法解析 JSON 数组：{text[:120]}") from exc

    if not isinstance(payload, list):
        raise PositionImportError("模型返回不是数组")
    return payload


def normalize_positions(raw_text: str) -> List[Dict[str, Any]]:
    """Normalize a raw model response into holding rows.

    Rows without a usable code, a positive quantity and a positive cost are
    dropped; duplicate codes keep the last occurrence. Never raises for a
    single bad row — the caller reports the kept rows.
    """
    rows: List[Dict[str, Any]] = []
    seen: Dict[str, int] = {}

    for item in _extract_json_array(raw_text):
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or item.get("symbol") or "").strip()
        if not code:
            continue
        symbol = canonical_stock_code(code)
        if not symbol:
            continue

        quantity = _to_number(item.get("quantity") or item.get("qty") or item.get("持仓数量"))
        cost_price = _to_number(
            item.get("cost_price")
            or item.get("cost")
            or item.get("avg_cost")
            or item.get("成本价")
        )
        if quantity is None or quantity <= 0 or cost_price is None or cost_price <= 0:
            logger.info("[PortfolioScreenshot] skip %s: incomplete quantity/cost", symbol)
            continue

        row = {
            "symbol": symbol,
            "name": (str(item.get("name") or "").strip() or None),
            "quantity": round(float(quantity), 6),
            "cost_price": round(float(cost_price), 6),
            "confidence": str(item.get("confidence") or "medium").strip().lower(),
        }
        if symbol in seen:
            rows[seen[symbol]] = row
        else:
            seen[symbol] = len(rows)
            rows.append(row)

    return rows


def extract_positions_from_image(image_bytes: bytes, mime_type: str) -> List[Dict[str, Any]]:
    """Read a holdings screenshot with the configured vision model."""
    raw_text = call_vision_model(
        POSITION_IMPORT_PROMPT,
        image_bytes,
        mime_type,
        max_tokens=MAX_VISION_TOKENS,
        timeout=VISION_TIMEOUT_SECONDS,
        attempts=VISION_ATTEMPTS,
    )
    logger.debug("[PortfolioScreenshot] raw LLM response:\n%s", raw_text)
    rows = normalize_positions(raw_text)
    logger.info("[PortfolioScreenshot] parsed %d holding(s)", len(rows))
    return rows


def _parse_trade_date(value: Any, today: Optional[date] = None) -> Optional[date]:
    """Parse the many date shapes a broker trade list can show."""
    text = str(value or "").strip()
    if not text:
        return None
    text = text.replace("年", "-").replace("月", "-").replace("日", "")
    text = text.replace("/", "-").replace(".", "-").replace(" ", "")
    parts = [part for part in text.split("-") if part]
    try:
        numbers = [int(part) for part in parts]
    except (TypeError, ValueError):
        return None
    current = today or date.today()
    try:
        if len(numbers) >= 3 and numbers[0] > 31:
            return date(numbers[0], numbers[1], numbers[2])
        if len(numbers) == 2:
            parsed = date(current.year, numbers[0], numbers[1])
            return parsed if parsed <= current else date(current.year - 1, numbers[0], numbers[1])
        if len(numbers) == 1 and len(str(numbers[0])) == 8:
            raw = str(numbers[0])
            return date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
    except ValueError:
        return None
    return None


def _normalize_side(value: Any) -> Optional[str]:
    text = str(value or "").strip().lower()
    if not text:
        return None
    if text in {"买入", "买", "b", "buy", "证券买入", "申购", "买入成交"}:
        return "buy"
    if text in {"卖出", "卖", "s", "sell", "证券卖出", "赎回", "卖出成交"}:
        return "sell"
    if "买" in text or text.startswith("b"):
        return "buy"
    if "卖" in text or text.startswith("s"):
        return "sell"
    return None


def normalize_trades(raw_text: str, *, today: Optional[date] = None) -> List[Dict[str, Any]]:
    """Normalize a raw model response into trade rows.

    Rows without a usable code, side, positive quantity and price are dropped.
    ``trade_date`` falls back to ``None`` so the caller can decide the default.
    """
    rows: List[Dict[str, Any]] = []

    for item in _extract_json_array(raw_text):
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or item.get("symbol") or "").strip()
        symbol = canonical_stock_code(code) if code else None
        side = _normalize_side(item.get("side") or item.get("direction") or item.get("买卖"))
        quantity = _to_number(item.get("quantity") or item.get("qty") or item.get("成交数量"))
        price = _to_number(
            item.get("price") or item.get("trade_price") or item.get("成交价")
        )
        if not symbol or not side or quantity is None or quantity <= 0 or price is None or price <= 0:
            logger.info("[PortfolioScreenshot] skip trade row: incomplete %s", code or "-")
            continue

        rows.append(
            {
                "symbol": symbol,
                "name": (str(item.get("name") or "").strip() or None),
                "side": side,
                "quantity": round(float(quantity), 6),
                "price": round(float(price), 6),
                "trade_date": _parse_trade_date(
                    item.get("trade_date") or item.get("date") or item.get("成交日期"),
                    today=today,
                ),
                "amount": _to_number(item.get("amount") or item.get("成交金额")),
                "fee": _to_number(item.get("fee") or item.get("手续费")),
            }
        )

    logger.info("[PortfolioScreenshot] parsed %d trade(s)", len(rows))
    return rows


def extract_trades_from_image(image_bytes: bytes, mime_type: str) -> List[Dict[str, Any]]:
    """Read a trade-record screenshot with the configured vision model."""
    raw_text = call_vision_model(
        TRADE_IMPORT_PROMPT,
        image_bytes,
        mime_type,
        max_tokens=MAX_VISION_TOKENS,
        timeout=TRADE_TIMEOUT_SECONDS,
        attempts=TRADE_ATTEMPTS,
    )
    logger.debug("[PortfolioScreenshot] raw trade LLM response:\n%s", raw_text)
    return normalize_trades(raw_text)


def _existing_screenshot_trade_ids(service: Any, account_id: int) -> List[int]:
    """Collect ids of trades created by a previous screenshot import."""
    ids: List[int] = []
    page = 1
    page_size = 100  # portfolio pagination caps page_size at 100
    while True:
        data = service.list_trade_events(account_id=account_id, page=page, page_size=page_size)
        items = data.get("items") or []
        for item in items:
            if str(item.get("trade_uid") or "").startswith(SCREENSHOT_TRADE_UID_PREFIX):
                ids.append(int(item["id"]))
        total = int(data.get("total") or 0)
        if page * page_size >= total or not items:
            break
        page += 1
    return ids


def _resolve_account(service: Any, account_id: Optional[int]) -> tuple[int, bool]:
    """Return (account_id, created) — bootstrapping a default account when none exists."""
    accounts = service.list_accounts()
    if account_id is not None:
        if int(account_id) not in {int(account["id"]) for account in accounts}:
            raise ValueError(f"account_id {account_id} not found or archived")
        return int(account_id), False

    if accounts:
        return int(accounts[0]["id"]), False

    created = service.create_account(
        name="东方财富",
        broker="eastmoney",
        market="cn",
        base_currency="CNY",
    )
    return int(created["id"]), True


def build_holdings_payload(
    rows: Iterable[Dict[str, Any]],
    *,
    source: str = "telegram",
    as_of: Optional[date] = None,
) -> Dict[str, Any]:
    """Build the compact holdings payload that travels to GitHub Actions."""
    holdings: List[Dict[str, Any]] = []
    for row in rows:
        symbol = str(row.get("symbol") or "").strip()
        if not symbol:
            continue
        holdings.append(
            {
                "symbol": symbol,
                "name": row.get("name"),
                "quantity": row["quantity"],
                "avg_cost": row["cost_price"],
                "market": get_market_for_stock(normalize_stock_code(symbol)),
            }
        )
    return {
        "as_of": (as_of or date.today()).isoformat(),
        "source": source,
        "holdings": holdings,
    }


def contexts_from_holdings_payload(raw: Any) -> Dict[str, Dict[str, Any]]:
    """Turn a holdings payload (JSON string or dict) into per-stock analysis contexts.

    Used by the dispatched daily run: the cloud entry passes holdings through
    the workflow input, and the analysis attaches them exactly like the local
    ledger path does. Invalid rows are skipped; a malformed payload raises
    ``ValueError`` so callers can fail open.
    """
    payload = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(payload, dict):
        raise ValueError("holdings payload must be an object")

    contexts: Dict[str, Dict[str, Any]] = {}
    for item in payload.get("holdings") or []:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol") or item.get("code") or "").strip()
        if not symbol:
            continue
        quantity = _to_number(item.get("quantity"))
        cost = _to_number(item.get("avg_cost") or item.get("cost_price") or item.get("cost"))
        if quantity is None or quantity <= 0 or cost is None or cost <= 0:
            continue
        market = str(item.get("market") or "").strip() or get_market_for_stock(
            normalize_stock_code(symbol)
        )
        contexts[symbol] = {
            "account_id": None,
            "account_name": f"{payload.get('source') or 'screenshot'} import",
            "symbol": symbol,
            "market": market,
            "currency": None,
            "quantity": quantity,
            "avg_cost": cost,
            "total_cost": round(quantity * cost, 6),
            "cost_method": "screenshot",
        }
    return contexts


def import_positions(
    service: Any,
    positions: List[Dict[str, Any]],
    *,
    account_id: Optional[int] = None,
    trade_date: Optional[date] = None,
    replace: bool = True,
) -> Dict[str, Any]:
    """Write parsed holdings as opening buy trades in the portfolio ledger.

    ``replace=True`` removes trades created by an earlier screenshot import
    (matched by ``trade_uid`` prefix) before writing the new snapshot, so a
    repeat import converges on the screenshot instead of stacking. Hand-entered
    trades are never deleted.
    """
    trade_date = trade_date or date.today()
    resolved_account_id, created_account = _resolve_account(service, account_id)

    replaced = 0
    if replace:
        for trade_id in _existing_screenshot_trade_ids(service, resolved_account_id):
            if service.delete_trade_event(trade_id):
                replaced += 1
        if replaced:
            logger.info("[PortfolioScreenshot] replaced %d previous screenshot trade(s)", replaced)

    imported: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []

    for row in positions:
        symbol = row["symbol"]
        market = get_market_for_stock(normalize_stock_code(symbol))
        trade_uid = f"{SCREENSHOT_TRADE_UID_PREFIX}{symbol}"
        try:
            service.record_trade(
                account_id=resolved_account_id,
                symbol=symbol,
                trade_date=trade_date,
                side="buy",
                quantity=float(row["quantity"]),
                price=float(row["cost_price"]),
                market=market,
                trade_uid=trade_uid,
                note="持仓截图导入（成本校准）",
            )
        except Exception as exc:  # fail-open per row: one bad row must not stop the batch
            logger.warning("[PortfolioScreenshot] failed to import %s: %s", symbol, exc)
            skipped.append({"symbol": symbol, "reason": str(exc)})
            continue
        imported.append(
            {
                "symbol": symbol,
                "name": row.get("name"),
                "quantity": row["quantity"],
                "cost_price": row["cost_price"],
                "market": market,
            }
        )

    return {
        "account_id": resolved_account_id,
        "created_account": created_account,
        "trade_date": trade_date.isoformat(),
        "replaced": replaced,
        "imported": imported,
        "skipped": skipped,
    }
