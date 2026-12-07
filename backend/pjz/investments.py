"""Transactional investment facts and disposable position projections."""

from __future__ import annotations

import json
import re
import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import Connection, text

from pjz.accounting import Accounting, fetch_all, now
from pjz.domain import Entry, RuleError
from pjz.investment_domain import (
    Position,
    decimal_text,
    decimal_value,
    holding_share_bps,
    return_bps,
)


class Investments:
    def __init__(self, accounting: Accounting) -> None:
        self.accounting = accounting

    @staticmethod
    def replay_details(
        connection: Connection,
        as_of: str | None = None,
    ) -> tuple[dict[tuple[str, str], Position], dict[str, list[Entry]], dict[str, dict[str, Any]]]:
        version = connection.exec_driver_sql("PRAGMA user_version").scalar_one()
        if version < 6:
            return {}, {}, {}
        instruments = {r["id"]: r for r in fetch_all(connection, "SELECT * FROM instruments")}
        for item in instruments.values():
            if not re.fullmatch(r"[0-9]{6}", item["code"]) or not item["name"].strip():
                raise RuleError("INVESTMENT_INVALID_INSTRUMENT")
            if (item["market"] == "FUND") != (item["kind"] == "fund"):
                raise RuleError("INVESTMENT_INVALID_INSTRUMENT")
        for item in fetch_all(connection, "SELECT * FROM valuations"):
            decimal_value(item["price"])
            if date.fromisoformat(item["price_date"]) > date.today():
                raise RuleError("FUTURE_DATE")
        extra = (
            ",i.cash_account_id,i.split_from_quantity"
            if version >= 7
            else ",NULL AS cash_account_id,NULL AS split_from_quantity"
        )
        extra += ",i.nav_date,i.nav_date_source" if version >= 11 else ""
        accounts = {r["id"]: r for r in fetch_all(connection, "SELECT * FROM accounts")}
        rows = fetch_all(
            connection,
            "SELECT f.*,i.instrument_id,i.action,i.quantity,i.gross_fen,i.costs_fen,"
            "i.cost_basis_fen,a.kind AS account_kind" + extra + " FROM financial_events f "
            "JOIN investment_events i ON i.event_id=f.id JOIN accounts a ON a.id=f.account_id "
            "ORDER BY f.effective_date,f.sequence,f.id",
        )
        expected = {
            r["id"]
            for r in fetch_all(
                connection, "SELECT id FROM financial_events WHERE kind='investment'"
            )
        }
        if expected != {r["id"] for r in rows}:
            raise RuleError("INVESTMENT_INVALID_FACTS")
        positions: dict[tuple[str, str], Position] = {}
        cash: dict[str, list[Entry]] = {}
        effects: dict[str, dict[str, Any]] = {}
        for row in rows:
            if as_of is not None and row["effective_date"] > as_of:
                continue
            if row["kind"] != "investment" or row["account_kind"] in ("liability", "receivable"):
                raise RuleError("INVESTMENT_INVALID_FACTS")
            if any(
                row[k]
                for k in (
                    "amount_fen",
                    "fee_fen",
                    "target_account_id",
                    "category_id",
                    "original_event_id",
                )
            ):
                raise RuleError("INVESTMENT_INVALID_FACTS")
            if version >= 11:
                if row["action"] in ("buy", "sell"):
                    if (
                        not row["nav_date"]
                        or date.fromisoformat(row["nav_date"])
                        > date.fromisoformat(row["effective_date"])
                        or row["nav_date_source"]
                        not in ("manual", "recurring", "default_backfill", "default_date")
                    ):
                        raise RuleError("INVESTMENT_INVALID_FACTS")
                elif row["nav_date"] is not None or row["nav_date_source"] is not None:
                    raise RuleError("INVESTMENT_INVALID_FACTS")
            units = decimal_value(row["quantity"]) if row["quantity"] != "0" else Decimal(0)
            if row["action"] == "reinvest" and instruments[row["instrument_id"]]["kind"] != "fund":
                raise RuleError("INVESTMENT_REINVEST_FUND_ONLY")
            if row["action"] == "split" and not row["note"].strip():
                raise RuleError("INVESTMENT_SPLIT_EVIDENCE_REQUIRED")
            if (
                version < 10
                and row["cash_account_id"] is not None
                and row["action"] != "cash_dividend"
            ):
                raise RuleError("INVALID_EVENT_FIELDS")
            if row["cash_account_id"] is not None and row["action"] not in (
                "buy",
                "sell",
                "cash_dividend",
                "reinvest",
            ):
                raise RuleError("INVALID_EVENT_FIELDS")
            if (
                instruments[row["instrument_id"]]["kind"] != "fund"
                and units != units.to_integral_value()
            ):
                raise RuleError("INVESTMENT_WHOLE_SHARES_REQUIRED")
            if row["status"] != "active":
                continue
            key = (row["account_id"], row["instrument_id"])
            position = positions.setdefault(key, Position())
            try:
                before_cost = position.cost
                before_realized = position.realized
                delta = position.apply(
                    row["action"],
                    row["quantity"],
                    row["gross_fen"],
                    row["costs_fen"],
                    row["cost_basis_fen"],
                    row["split_from_quantity"],
                )
                receiving_id = row["cash_account_id"] or row["account_id"]
                receiving = accounts[receiving_id]
                if receiving["kind"] in ("liability", "receivable"):
                    raise RuleError("CASH_ACCOUNT_REQUIRED")
                if row["effective_date"] < receiving["opening_date"]:
                    raise RuleError("BEFORE_OPENING")
                cash[row["id"]] = [Entry(receiving_id, delta)]
                effects[row["id"]] = {
                    "cash_delta_fen": str(delta),
                    "cash_account_id": receiving_id,
                    "allocated_cost_fen": str(before_cost - position.cost)
                    if row["action"] == "sell"
                    and before_cost is not None
                    and position.cost is not None
                    else None,
                    "realized_fen": str(position.realized - before_realized),
                }
                # A share-only reinvestment can use the last available NAV, like a buy.
                if row["action"] in ("cash_dividend", "split") or (
                    row["action"] == "reinvest" and row["gross_fen"] > 0
                ):
                    position.valuation_required_at = (
                        max(position.valuation_required_at or "", row["updated_at"])
                        if position.valuation_required_from == row["effective_date"]
                        else row["updated_at"]
                    )
                    position.valuation_required_from = row["effective_date"]
            except RuleError as error:
                raise RuleError(
                    str(error), row["id"], row["effective_date"], row["sequence"]
                ) from error
        # A price or later quantity change must not commit an unrenderable valuation.
        latest_prices: dict[str, dict[str, Any]] = {}
        for valuation in fetch_all(
            connection,
            "SELECT * FROM valuations WHERE status='active' "
            "AND (:as_of IS NULL OR price_date<=:as_of) ORDER BY price_date DESC",
            {"as_of": as_of},
        ):
            latest_prices.setdefault(valuation["instrument_id"], valuation)
        for (_, instrument_id), position in positions.items():
            price = latest_prices.get(instrument_id)
            if price and position.price_is_usable(price["price_date"], price["updated_at"]):
                position.market_value(price["price"])
        return positions, cash, effects

    @staticmethod
    def replay(
        connection: Connection,
    ) -> tuple[dict[tuple[str, str], Position], dict[str, list[Entry]]]:
        positions, cash, _ = Investments.replay_details(connection)
        return positions, cash

    def instrument(self, payload: dict[str, Any], key: str) -> dict[str, Any]:
        def action(connection: Connection) -> dict[str, Any]:
            if (payload["market"] == "FUND") != (payload["kind"] == "fund"):
                raise RuleError("INVESTMENT_INVALID_INSTRUMENT")
            identifier = str(uuid.uuid4())
            connection.execute(
                text(
                    "INSERT INTO instruments "
                    "(id,ledger_id,market,code,name,kind,created_at,updated_at) "
                    "VALUES (:id,(SELECT id FROM ledger),:market,:code,:name,:kind,:at,:at)"
                ),
                {**payload, "id": identifier, "at": now()},
            )
            self.accounting.audit(connection, identifier, "create_instrument", None, payload)
            return {"id": identifier}

        return self.accounting.command(key, "instrument", payload, action)

    def ensure_receiving_writable(self, connection: Connection, payload: dict[str, Any]) -> None:
        if payload.get("cash_account_id"):
            self.accounting.ensure_writable_accounts(
                connection, {"account_id": payload["cash_account_id"]}
            )

    def save_trade(
        self, connection: Connection, payload: dict[str, Any], identifier: str | None = None
    ) -> dict[str, Any]:
        self.accounting.ensure_writable_accounts(connection, payload)
        self.ensure_receiving_writable(connection, payload)
        before = None
        if identifier:
            rows = fetch_all(
                connection,
                "SELECT f.*,i.* FROM financial_events f JOIN "
                "investment_events i ON i.event_id=f.id WHERE f.id=:id",
                {"id": identifier},
            )
            if (
                not rows
                or rows[0]["revision"] != payload["revision"]
                or rows[0]["status"] != "active"
            ):
                raise RuleError("REVISION_CONFLICT")
            before = rows[0]
            self.accounting.ensure_writable_accounts(connection, before)
            self.ensure_receiving_writable(connection, before)
            # Identity stays stable; correction changes amounts, date or note.
            if any(payload[k] != before[k] for k in ("account_id", "instrument_id", "action")):
                raise RuleError("INVESTMENT_IDENTITY_IMMUTABLE")
            event_id = identifier
            connection.execute(
                text(
                    "UPDATE financial_events SET "
                    "effective_date=:effective_date,note=:note,"
                    "revision=revision+1,updated_at=:at WHERE id=:id"
                ),
                {**payload, "at": now(), "id": identifier},
            )
            connection.execute(
                text("DELETE FROM investment_events WHERE event_id=:id"), {"id": identifier}
            )
        else:
            event_id = self.accounting.insert_event(
                connection,
                {
                    "kind": "investment",
                    "account_id": payload["account_id"],
                    "effective_date": payload["effective_date"],
                    "amount_fen": "0",
                    "fee_fen": "0",
                    "target_account_id": None,
                    "category_id": None,
                    "original_event_id": None,
                    "note": payload["note"],
                },
            )["id"]
        gross = int(payload["amount_fen"])
        fee = int(payload["costs_fen"])
        if payload["amount_mode"] == "net" and payload["action"] in ("buy", "sell"):
            gross += -fee if payload["action"] == "buy" else fee
        basis = payload["cost_basis_fen"]
        connection.execute(
            text(
                "INSERT INTO investment_events VALUES "
                "(:id,:instrument_id,:action,:quantity,:gross,:fee,:basis,:cash_account,:split_from,:nav_date,:nav_source)"
            ),
            {
                **payload,
                "id": event_id,
                "gross": gross,
                "fee": fee,
                "basis": None if basis is None else int(basis),
                "cash_account": payload.get("cash_account_id"),
                "split_from": payload.get("split_from_quantity"),
                "nav_date": (payload.get("nav_date") or payload["effective_date"])
                if payload["action"] in ("buy", "sell")
                else None,
                "nav_source": ("manual" if payload.get("nav_date") else "default_date")
                if payload["action"] in ("buy", "sell")
                else None,
            },
        )
        if identifier and payload["action"] == "buy":
            connection.execute(
                text("UPDATE investment_drafts SET nav_date=:nav WHERE event_id=:id"),
                {"nav": payload.get("nav_date") or payload["effective_date"], "id": event_id},
            )
        self.accounting.audit(
            connection,
            event_id,
            "update_investment" if identifier else "create_investment",
            before,
            payload,
        )
        return {"id": event_id}

    def trade(
        self, payload: dict[str, Any], key: str, identifier: str | None = None
    ) -> dict[str, Any]:
        return self.accounting.command(
            key,
            "trade:" + (identifier or "new"),
            payload,
            lambda connection: self.save_trade(connection, payload, identifier),
        )

    def receipt_batch(self, payload: dict[str, Any], key: str) -> dict[str, Any]:
        def action(connection: Connection) -> dict[str, Any]:
            identifiers = []
            for row in payload["rows"]:
                asset = fetch_all(
                    connection,
                    "SELECT kind FROM instruments WHERE id=:id",
                    {"id": row["instrument_id"]},
                )
                if not asset or asset[0]["kind"] != "fund":
                    raise RuleError("RECEIPT_FUND_REQUIRED")
                if not 0 <= int(row["costs_fen"]) < int(row["amount_fen"]):
                    raise RuleError("FEE_EXCEEDS_AMOUNT")
                existing = fetch_all(
                    connection,
                    "SELECT i.quantity,i.gross_fen,i.costs_fen FROM financial_events f "
                    "JOIN investment_events i ON i.event_id=f.id WHERE f.status='active' "
                    "AND f.account_id=:account_id AND i.instrument_id=:instrument_id "
                    "AND i.action='buy' AND f.effective_date=:effective_date",
                    row,
                )
                if not row["allow_possible_duplicate"] and any(
                    decimal_value(t["quantity"]) == decimal_value(row["quantity"])
                    and t["gross_fen"] + t["costs_fen"] == int(row["amount_fen"])
                    for t in existing
                ):
                    raise RuleError("RECEIPT_POSSIBLE_DUPLICATE")
                identifiers.append(self.save_trade(connection, row)["id"])
            return {"ids": identifiers}

        return self.accounting.command(key, "receipt_batch", payload, action)

    def void_trade(self, identifier: str, revision: int, key: str) -> dict[str, Any]:
        def action(connection: Connection) -> dict[str, Any]:
            rows = fetch_all(
                connection,
                "SELECT * FROM financial_events WHERE id=:id AND kind='investment'",
                {"id": identifier},
            )
            if not rows or rows[0]["status"] != "active" or rows[0]["revision"] != revision:
                raise RuleError("REVISION_CONFLICT")
            self.accounting.ensure_writable_accounts(connection, rows[0])
            child = fetch_all(
                connection, "SELECT * FROM investment_events WHERE event_id=:id", {"id": identifier}
            )[0]
            self.ensure_receiving_writable(connection, child)
            connection.execute(
                text(
                    "UPDATE financial_events SET "
                    "status='void',revision=revision+1,updated_at=:at WHERE id=:id"
                ),
                {"at": now(), "id": identifier},
            )
            self.accounting.audit(
                connection, identifier, "void_investment", rows[0], {"status": "void"}
            )
            return {"id": identifier}

        return self.accounting.command(
            key, "void_investment:" + identifier, {"revision": revision}, action
        )

    def price(self, payload: dict[str, Any], key: str) -> dict[str, Any]:
        def action(connection: Connection) -> dict[str, Any]:
            decimal_value(payload["price"])
            rows = fetch_all(
                connection,
                "SELECT * FROM valuations WHERE instrument_id=:instrument_id AND "
                "price_date=:price_date",
                payload,
            )
            before = rows[0] if rows else None
            if payload["revision"] != (before["revision"] if before else 0):
                raise RuleError("REVISION_CONFLICT")
            identifier = before["id"] if before else str(uuid.uuid4())
            if before:
                connection.execute(
                    text(
                        "UPDATE valuations SET "
                        "price=:price,status=:status,revision=revision+1,"
                        "updated_at=:at WHERE id=:id"
                    ),
                    {**payload, "id": identifier, "at": now()},
                )
            else:
                if payload["status"] != "active":
                    raise RuleError("REVISION_CONFLICT")
                connection.execute(
                    text(
                        "INSERT INTO valuations "
                        "(id,ledger_id,instrument_id,price_date,price,status,"
                        "created_at,updated_at) VALUES (:id,(SELECT id FROM "
                        "ledger),:instrument_id,:price_date,:price,:status,:at,:at)"
                    ),
                    {**payload, "id": identifier, "at": now()},
                )
            self.accounting.audit(connection, identifier, "save_valuation", before, payload)
            return {"id": identifier}

        return self.accounting.command(key, "valuation", payload, action)

    def sell_options(self, account_id: str, effective_date: str) -> list[dict[str, str]]:
        with self.accounting.engine.connect() as connection:
            connection.exec_driver_sql("BEGIN")
            positions, _, _ = self.replay_details(connection, effective_date)
            return [
                {"instrument_id": asset, "quantity": decimal_text(position.quantity)}
                for (account, asset), position in positions.items()
                if account == account_id and position.quantity > 0
            ]

    def page(self) -> dict[str, Any]:
        with self.accounting.engine.connect() as connection:
            connection.exec_driver_sql("BEGIN")
            return self.snapshot(connection)

    def snapshot(
        self,
        connection: Connection,
        positions: dict[tuple[str, str], Position] | None = None,
        as_of: str | None = None,
    ) -> dict[str, Any]:
        if positions is None:
            positions, _, _ = self.replay_details(connection, as_of)
        instruments = fetch_all(connection, "SELECT * FROM instruments ORDER BY kind,market,code")
        prices = fetch_all(
            connection,
            "SELECT * FROM valuations "
            "WHERE (:as_of IS NULL OR price_date<=:as_of) ORDER BY price_date DESC,id",
            {"as_of": as_of},
        )
        provenance: dict[str, dict[str, Any]] = {}
        for audit in fetch_all(
            connection,
            "SELECT r.entity_id,r.operation,r.after_json FROM operation_revisions r "
            "JOIN valuations v ON v.id=r.entity_id "
            "WHERE r.operation IN ('import_public_nav','save_valuation')",
        ):
            entry = provenance.setdefault(audit["entity_id"], {})
            payload = json.loads(audit["after_json"])
            if audit["operation"] == "import_public_nav":
                revision = payload.get("revision", 1)
                if revision >= entry.get("import_revision", 0):
                    entry["import"] = payload
                    entry["import_revision"] = revision
            else:
                entry["manual_revision"] = max(
                    entry.get("manual_revision", 0), payload.get("revision", 0) + 1
                )
        for valuation in prices:
            evidence = provenance.get(valuation["id"], {})
            imported = evidence.get("import")
            valuation["source_label"] = (
                "手动维护（原联网导入 · 天天基金）"
                if imported
                and evidence.get("manual_revision", 0) > evidence.get("import_revision", 0)
                else "联网导入 · 天天基金"
                if imported
                else "手动录入"
                if evidence.get("manual_revision")
                else "来源未知"
            )
            valuation["fetched_at"] = imported.get("fetched_at") if imported else None
        latest: dict[str, dict[str, Any]] = {}
        for valuation in prices:
            if valuation["status"] == "active":
                latest.setdefault(valuation["instrument_id"], valuation)
        items = []
        total = 0
        missing = 0
        unknown_cost = 0
        realized = 0
        unrealized = 0
        remaining_cost = 0
        invested_cost = 0
        unknown_invested = False
        cash_dividends = 0
        reinvested_dividends = 0
        for (account_id, instrument_id), position in positions.items():
            price = latest.get(instrument_id)
            usable = price is not None and position.price_is_usable(
                price["price_date"], price["updated_at"]
            )
            value = (
                0
                if not position.quantity
                else position.market_value(price["price"])
                if usable and price
                else None
            )
            profit = (
                value - position.cost if value is not None and position.cost is not None else None
            )
            total += value or 0
            missing += int(value is None)
            unknown_cost += int(position.cost is None)
            realized += position.realized
            cash_dividends += position.cash_dividends
            reinvested_dividends += position.reinvested_dividends
            unrealized += profit or 0
            remaining_cost += position.cost or 0
            invested_cost += position.invested_cost or 0
            unknown_invested |= position.invested_cost is None
            items.append(
                {
                    "account_id": account_id,
                    "instrument_id": instrument_id,
                    "quantity": decimal_text(position.quantity),
                    "cost_fen": None if position.cost is None else str(position.cost),
                    "realized_fen": str(position.realized),
                    "value_fen": None if value is None else str(value),
                    "unrealized_fen": None if profit is None else str(profit),
                    "holding_return_bps": return_bps(profit, position.cost),
                    "total_profit_fen": None
                    if profit is None
                    else str(
                        profit
                        + position.realized
                        + position.cash_dividends
                        + position.reinvested_dividends
                    ),
                    "total_return_bps": return_bps(
                        None
                        if profit is None
                        else profit
                        + position.realized
                        + position.cash_dividends
                        + position.reinvested_dividends,
                        position.invested_cost,
                    ),
                    "price": price["price"] if price else None,
                    "price_date": price["price_date"] if price else None,
                    "cash_dividends_fen": str(position.cash_dividends),
                    "reinvested_dividends_fen": str(position.reinvested_dividends),
                    "valuation_required_from": position.valuation_required_from,
                }
            )
        for item in items:
            item["share_bps"] = holding_share_bps(
                None if item["value_fen"] is None else int(item["value_fen"]),
                total,
                missing == 0,
            )
        accounts = self.accounting.account_rows(connection)
        net = sum(int(r["balance_fen"]) * (-1 if r["kind"] == "liability" else 1) for r in accounts)
        trades = fetch_all(
            connection,
            "SELECT "
            "f.id,f.account_id,f.effective_date,f.note,f.status,f.revision,"
            "f.sequence,i.*,EXISTS(SELECT 1 FROM investment_drafts d WHERE d.event_id=f.id) "
            "AS is_recurring FROM financial_events f JOIN investment_events i "
            "ON i.event_id=f.id ORDER BY f.effective_date DESC,f.sequence DESC",
        )
        for trade in trades:
            for field in ("gross_fen", "costs_fen", "cost_basis_fen"):
                if trade[field] is not None:
                    trade[field] = str(trade[field])
        return {
            "instruments": instruments,
            "positions": items,
            "trades": trades,
            "valuations": prices,
            "known_value_fen": str(total),
            "missing_price_count": missing,
            "unknown_cost_count": unknown_cost,
            "realized_fen": str(realized),
            "cash_dividends_fen": str(cash_dividends),
            "reinvested_dividends_fen": str(reinvested_dividends),
            "unrealized_fen": None if missing or unknown_cost else str(unrealized),
            "total_profit_fen": None
            if missing or unknown_cost
            else str(realized + cash_dividends + reinvested_dividends + unrealized),
            "holding_return_bps": return_bps(
                None if missing or unknown_cost else unrealized, remaining_cost
            ),
            "total_return_bps": return_bps(
                None
                if missing or unknown_cost
                else realized + cash_dividends + reinvested_dividends + unrealized,
                None if unknown_invested else invested_cost,
            ),
            "known_net_fen": str(net + total),
            "net_fen": None if missing else str(net + total),
        }
