# -*- coding: utf-8 -*-
"""Parse free-form Telegram messages into portfolio ledger writes.

The Telegram webhook on Vercel can only persist a holdings *snapshot* into KV;
the real ledger (accounts / trades / cash) lives in the backend database. This
module turns ordinary chat text into deterministic ledger commands, so the
backend bot can accept "买入 600519 100股 1500" without any AI call.

Supported shapes (full-width punctuation is normalised first):

* ``买入 600519 100股 1500`` / ``买入600519 100@1500`` / ``600519 买入 100 1500``
* ``卖出 601991 200股 4.41``
* ``入金 5000`` / ``出金 2000``
* ``持仓`` / ``资产`` / ``/holdings`` -> read-only snapshot query
"""

from __future__ import annotations

import inspect
import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, Optional

BUY_WORDS = ("买入", "买进", "加仓", "补仓", "建仓", "买")
SELL_WORDS = ("卖出", "清仓", "减仓", "止盈", "止损", "卖")
CASH_IN_WORDS = ("入金", "转入", "银证转入", "充值")
CASH_OUT_WORDS = ("出金", "转出", "银证转出", "提现")
QUERY_WORDS = ("持仓", "资产", "资金", "快照")

_SIDE_BY_WORD = {word: "buy" for word in BUY_WORDS}
_SIDE_BY_WORD.update({word: "sell" for word in SELL_WORDS})
_CASH_DIRECTION_BY_WORD = {word: "in" for word in CASH_IN_WORDS}
_CASH_DIRECTION_BY_WORD.update({word: "out" for word in CASH_OUT_WORDS})

_VERB = "|".join(sorted(_SIDE_BY_WORD, key=len, reverse=True))
_CASH_VERB = "|".join(sorted(_CASH_DIRECTION_BY_WORD, key=len, reverse=True))
# A-share / ETF (6 digits), HK (5 digits) and US tickers (letters).
_CODE = r"(?P<code>[A-Za-z]{0,2}\d{3,6}|[A-Za-z]{1,5})"
_QTY = r"(?P<qty>\d+(?:\.\d+)?)\s*(?P<unit>股|份|手)?"
_PRICE = r"(?P<price>\d+(?:\.\d+)?)"

# verb first: "买入 600519 100股 1500"
_VERB_FIRST = re.compile(rf"(?P<verb>{_VERB})\s*{_CODE}\s*{_QTY}(?:\s*[@＠价价格平均:：]?\s*{_PRICE})?")
# code first: "600519 买入 100 1500"
_CODE_FIRST = re.compile(rf"{_CODE}\s*(?P<verb>{_VERB})\s*{_QTY}(?:\s*[@＠价价格平均:：]?\s*{_PRICE})?")
_CASH = re.compile(rf"(?P<verb>{_CASH_VERB})\s*(?:[:：]?\s*)?(?P<amount>\d+(?:\.\d+)?)\s*(?:元|块)?")


@dataclass
class LedgerCommand:
    """One parsed ledger command."""

    kind: str  # trade | cash | query
    side: Optional[str] = None
    direction: Optional[str] = None
    symbol: Optional[str] = None
    quantity: Optional[float] = None
    price: Optional[float] = None
    amount: Optional[float] = None

    def describe(self) -> str:
        if self.kind == "trade":
            label = "买入" if self.side == "buy" else "卖出"
            return f"{label} {self.symbol} {self.quantity:g}股 @ {self.price:g}"
        if self.kind == "cash":
            label = "入金" if self.direction == "in" else "出金"
            return f"{label} {self.amount:.2f}"
        return "查询持仓"


def normalize_text(text: str) -> str:
    """Normalise width and strip markdown noise so regexes stay simple."""

    folded = unicodedata.normalize("NFKC", text or "")
    return folded.replace("*", " ").replace("`", " ").strip()


def parse_text_command(text: str) -> Optional[LedgerCommand]:
    """Return the first ledger command found in ``text`` (or ``None``)."""

    normalized = normalize_text(text)
    if not normalized:
        return None

    lowered = normalized.lower()
    if lowered in {"/holdings", "/positions", "/持仓", "/portfolio", "holdings"}:
        return LedgerCommand(kind="query")
    if any(word in normalized for word in QUERY_WORDS) and not re.search(_VERB, normalized):
        return LedgerCommand(kind="query")

    cash_match = _CASH.search(normalized)
    if cash_match:
        amount = float(cash_match.group("amount"))
        if amount > 0:
            return LedgerCommand(
                kind="cash",
                direction=_CASH_DIRECTION_BY_WORD[cash_match.group("verb")],
                amount=amount,
            )

    # Try both word orders; a partial first match (e.g. verb found but the
    # following number is a price rather than a code) must not win over the
    # other order's complete match.
    match = None
    for candidate in (_VERB_FIRST.search(normalized), _CODE_FIRST.search(normalized)):
        if candidate and candidate.group("qty") and candidate.group("price"):
            match = candidate
            break
    if match is None:
        return None

    quantity = match.group("qty")
    price = match.group("price")
    quantity_value = float(quantity)
    if (match.group("unit") or "") == "手":
        quantity_value *= 100
    price_value = float(price)
    if quantity_value <= 0 or price_value <= 0:
        return None
    return LedgerCommand(
        kind="trade",
        side=_SIDE_BY_WORD[match.group("verb")],
        symbol=match.group("code").upper(),
        quantity=quantity_value,
        price=price_value,
    )


def _resolve_account_id(service: Any, account_id: Optional[int]) -> int:
    if account_id:
        return int(account_id)
    accounts = service.list_accounts(include_inactive=False)
    if not accounts:
        raise ValueError("尚未创建持仓账户")
    return int(accounts[0]["id"])


HELP_TEXT = (
    "可直接发文字入账：\n"
    "· 买入 600519 100股 1500\n"
    "· 卖出 601991 200股 4.41\n"
    "· 入金 5000 / 出金 2000\n"
    "· 持仓（查看快照）\n"
    "也可以直接发券商持仓截图，我会识别后覆盖导入。"
)


def _fmt_money(value: Any) -> str:
    if value is None:
        return "-"
    return f"{float(value):,.2f}"


def _format_snapshot(snapshot: Dict[str, Any]) -> str:
    lines = [
        f"总权益 {_fmt_money(snapshot.get('total_equity'))}",
        f"总市值 {_fmt_money(snapshot.get('total_market_value'))}",
        f"总现金 {_fmt_money(snapshot.get('total_cash'))}",
    ]
    positions = [
        row
        for account in snapshot.get("accounts") or []
        for row in account.get("positions") or []
    ]
    for row in positions[:10]:
        lines.append(
            f"· {row.get('symbol')} {float(row.get('quantity') or 0):g}股"
            f" @ {float(row.get('avg_cost') or 0):.3f}"
        )
    return "\n".join(lines)


def apply_text_command(
    service: Any,
    command: LedgerCommand,
    *,
    account_id: Optional[int] = None,
    trade_date: Optional[date] = None,
    trade_uid: Optional[str] = None,
    event_uid: Optional[str] = None,
    note: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute a parsed command against ``PortfolioService``.

    Returns a small dict the bot can echo back. Duplicate ``trade_uid`` raises
    ``PortfolioConflictError`` upstream and is reported as ``duplicate`` so a
    retried Telegram update does not double-write.
    """

    resolved_account = _resolve_account_id(service, account_id)
    event_date = trade_date or date.today()

    if command.kind == "query":
        snapshot = service.get_portfolio_snapshot(
            account_id=resolved_account,
            as_of=event_date,
            read_only=True,
        )
        return {"status": "ok", "kind": "query", "reply": _format_snapshot(snapshot)}

    if command.kind == "cash":
        if command.direction not in {"in", "out"} or not command.amount:
            raise ValueError("资金指令缺少金额")
        cash_kwargs: Dict[str, Any] = {
            "account_id": resolved_account,
            "event_date": event_date,
            "direction": command.direction,
            "amount": float(command.amount),
            "note": note or "Telegram 文字入账",
        }
        if event_uid and "event_uid" in inspect.signature(
            service.record_cash_ledger
        ).parameters:
            cash_kwargs["event_uid"] = event_uid
        row = service.record_cash_ledger(**cash_kwargs)
        label = "入金" if command.direction == "in" else "出金"
        return {
            "status": "ok",
            "kind": "cash",
            "id": row.get("id"),
            "reply": f"已记录{label} {float(command.amount):,.2f} 元",
        }

    if command.side not in {"buy", "sell"} or not command.symbol:
        raise ValueError("交易指令不完整")
    row = service.record_trade(
        account_id=resolved_account,
        symbol=command.symbol,
        trade_date=event_date,
        side=command.side,
        quantity=float(command.quantity or 0),
        price=float(command.price or 0),
        trade_uid=trade_uid,
        note=note or "Telegram 文字入账",
    )
    label = "买入" if command.side == "buy" else "卖出"
    return {
        "status": "ok",
        "kind": "trade",
        "id": row.get("id"),
        "reply": (
            f"已记录{label} {command.symbol} {float(command.quantity or 0):g}股"
            f" @ {float(command.price or 0):.3f}"
        ),
    }
