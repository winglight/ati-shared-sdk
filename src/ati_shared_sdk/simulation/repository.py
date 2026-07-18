"""Database-backed persistence for the Simulation service."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any, Mapping

from ati_shared_sdk.common.simulation_model import build_asset_execution_calibration
from ati_shared_sdk.database import BaseRepository

from .schemas import (
    SimEstimateRequest,
    SimRunDetailResponse,
    SimEstimateResponse,
    SimRunResultResponse,
    SimRunStatusResponse,
    SimTemplatePayload,
)

__all__ = ["SimulationRepository"]


class SimulationRepository(BaseRepository):
    """Persist simulation runs, results, templates, and execution plans."""

    def __init__(self, session_factory, retry_policy=None) -> None:
        super().__init__(session_factory, retry_policy)
        self._table_columns: dict[str, set[str]] = {}
        self._columns_lock = asyncio.Lock()

    async def ensure_compat_schema(self) -> None:
        await self._ensure_base_tables()

        run_columns = await self._get_table_columns("sim_runs")
        run_alters: list[str] = []
        if "decision_trace_id" not in run_columns:
            run_alters.append("ALTER TABLE sim_runs ADD COLUMN decision_trace_id VARCHAR(191) NULL")
        if "exec_plan_id" not in run_columns:
            run_alters.append("ALTER TABLE sim_runs ADD COLUMN exec_plan_id VARCHAR(191) NULL")
        if "updated_at" not in run_columns:
            run_alters.append("ALTER TABLE sim_runs ADD COLUMN updated_at DATETIME NULL")
        for sql in run_alters:
            try:
                await self.execute(sql)
            except Exception:
                pass

        template_columns = await self._get_table_columns("sim_templates")
        template_alters: list[str] = []
        if "config_json" not in template_columns:
            template_alters.append("ALTER TABLE sim_templates ADD COLUMN config_json JSON NULL")
        if "updated_at" not in template_columns:
            template_alters.append("ALTER TABLE sim_templates ADD COLUMN updated_at DATETIME NULL")
        for sql in template_alters:
            try:
                await self.execute(sql)
            except Exception:
                pass

        result_columns = await self._get_table_columns("sim_results")
        result_alters: list[str] = []
        if "status" not in result_columns:
            result_alters.append("ALTER TABLE sim_results ADD COLUMN status VARCHAR(32) NULL")
        if "summary_json" not in result_columns:
            result_alters.append("ALTER TABLE sim_results ADD COLUMN summary_json JSON NULL")
        if "recommendations_json" not in result_columns:
            result_alters.append("ALTER TABLE sim_results ADD COLUMN recommendations_json JSON NULL")
        if "diagnostics_json" not in result_columns:
            result_alters.append("ALTER TABLE sim_results ADD COLUMN diagnostics_json JSON NULL")
        if "updated_at" not in result_columns:
            result_alters.append("ALTER TABLE sim_results ADD COLUMN updated_at DATETIME NULL")
        for sql in result_alters:
            try:
                await self.execute(sql)
            except Exception:
                pass

        self._table_columns.pop("sim_runs", None)
        self._table_columns.pop("sim_templates", None)
        self._table_columns.pop("sim_results", None)
        await self._get_table_columns("sim_runs")
        await self._get_table_columns("sim_templates")
        await self._get_table_columns("sim_results")
        await self._ensure_indexes()

    async def create_completed_run(
        self,
        *,
        request: SimEstimateRequest,
        result: SimEstimateResponse,
        priority: int = 0,
    ) -> None:
        now = self._utc_now_sql()
        exec_plan_id = self._clean_text(result.exec_plan_id)
        await self.execute(
            """
            INSERT INTO sim_runs (
                sim_run_id,
                correlation_id,
                decision_trace_id,
                run_mode,
                status,
                priority,
                timeout_ms,
                budget_json,
                model_version_map_json,
                trade_candidate_json,
                payoff_spec_json,
                exec_plan_id,
                created_at,
                started_at,
                finished_at,
                updated_at,
                error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                result.sim_run_id,
                self._clean_text(request.correlation_id),
                self._clean_text(request.decision_trace_id),
                self._clean_text(request.run_mode) or "sync",
                "completed",
                max(0, int(priority)),
                int(request.timeout_ms or 0) or None,
                self._dump_json(dict(request.budget)),
                self._dump_json(dict(request.model_versions)),
                self._dump_json(dict(request.trade_candidate)),
                self._dump_json(dict(request.payoff_spec)),
                exec_plan_id,
                now,
                now,
                now,
                now,
                None,
            ),
        )
        await self.execute(
            """
            INSERT INTO sim_results (
                sim_run_id,
                status,
                summary_json,
                recommendations_json,
                diagnostics_json,
                created_at,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE
                status = VALUES(status),
                summary_json = VALUES(summary_json),
                recommendations_json = VALUES(recommendations_json),
                diagnostics_json = VALUES(diagnostics_json),
                updated_at = VALUES(updated_at)
            """,
            (
                result.sim_run_id,
                "completed",
                self._dump_json(dict(result.summary)),
                self._dump_json(dict(result.recommendations)),
                self._dump_json(dict(result.diagnostics)),
                now,
                now,
            ),
        )
        plan = result.recommendations.get("suggested_exec_plan")
        if exec_plan_id and isinstance(plan, Mapping):
            trade_candidate = request.trade_candidate
            side = self._clean_text(trade_candidate.get("side"))
            symbol = self._clean_text(trade_candidate.get("symbol"))
            quantity = self._to_float(trade_candidate.get("quantity"))
            await self.execute(
                """
                INSERT INTO exec_plans (
                    exec_plan_id,
                    sim_run_id,
                    decision_trace_id,
                    symbol,
                    side,
                    quantity,
                    plan_json,
                    created_at,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON DUPLICATE KEY UPDATE
                    sim_run_id = VALUES(sim_run_id),
                    decision_trace_id = VALUES(decision_trace_id),
                    symbol = VALUES(symbol),
                    side = VALUES(side),
                    quantity = VALUES(quantity),
                    plan_json = VALUES(plan_json),
                    updated_at = VALUES(updated_at)
                """,
                (
                    exec_plan_id,
                    result.sim_run_id,
                    self._clean_text(request.decision_trace_id),
                    symbol,
                    side,
                    quantity,
                    self._dump_json(dict(plan)),
                    now,
                    now,
                ),
            )

    async def build_execution_calibration_profile(
        self,
        *,
        trade_candidate: Mapping[str, Any],
        min_samples: int = 20,
        limit: int = 500,
    ) -> dict[str, Any]:
        symbol = self._clean_text(trade_candidate.get("symbol"))
        strategy_id = self._clean_text(trade_candidate.get("strategy_id") or trade_candidate.get("strategy"))
        order_type = self._clean_text(trade_candidate.get("order_type"))
        if not symbol:
            return build_asset_execution_calibration([], min_samples=min_samples, source="orders.order_fills")
        bounded_limit = max(min_samples, min(int(limit or 500), 2000))
        filters = ["o.is_deleted = 0", "UPPER(o.symbol) = UPPER(?)"]
        params: list[Any] = [symbol]
        if strategy_id:
            filters.append("(o.strategy = ? OR o.metrics_owner_id = ?)")
            params.extend([strategy_id, strategy_id])
        if order_type:
            filters.append("UPPER(o.order_type) = UPPER(?)")
            params.append(order_type)
        where_sql = " AND ".join(filters)
        rows = await self.fetch_all(
            f"""
            SELECT
                o.quantity AS orderedQuantity,
                o.limit_price AS limit_price,
                o.price AS price,
                o.avg_fill_price AS avg_fill_price,
                o.fill_price AS order_fill_price,
                o.filled_quantity AS filledQuantity,
                o.realized_pnl AS realizedPnl,
                o.pnl AS pnl,
                f.price AS fillPrice,
                f.quantity AS fillQuantity,
                f.realized_pnl AS fillRealizedPnl
            FROM orders o
            LEFT JOIN order_fills f ON f.order_id = o.id
            WHERE {where_sql}
              AND COALESCE(o.filled_quantity, f.quantity, 0) > 0
            ORDER BY COALESCE(f.fill_time, o.executed_at, o.updated_at, o.created_at) DESC, o.id DESC
            LIMIT {bounded_limit}
            """,
            tuple(params),
        )
        samples: list[dict[str, Any]] = []
        for row in rows:
            samples.append(
                {
                    "requestedPrice": row.get("limit_price") or row.get("price"),
                    "fillPrice": row.get("fillPrice") or row.get("avg_fill_price") or row.get("order_fill_price"),
                    "filledQuantity": row.get("fillQuantity") or row.get("filledQuantity"),
                    "orderedQuantity": row.get("orderedQuantity"),
                    "realizedPnl": row.get("fillRealizedPnl") if row.get("fillRealizedPnl") is not None else row.get("realizedPnl") if row.get("realizedPnl") is not None else row.get("pnl"),
                }
            )
        return build_asset_execution_calibration(
            samples,
            min_samples=min_samples,
            source="orders.order_fills",
        )

    async def get_run(self, sim_run_id: str) -> SimRunStatusResponse | None:
        columns = await self._get_table_columns("sim_runs")
        updated_expr = "updated_at" if "updated_at" in columns else "created_at"
        row = await self.fetch_one(
            f"""
            SELECT sim_run_id, status, created_at, {updated_expr} AS updated_at
            FROM sim_runs
            WHERE sim_run_id = ?
            """,
            (sim_run_id,),
        )
        if row is None:
            return None
        return SimRunStatusResponse(
            sim_run_id=str(row.get("sim_run_id") or sim_run_id),
            status=str(row.get("status") or "failed"),
            created_at=self._parse_datetime(row.get("created_at")),
            updated_at=self._parse_datetime(row.get("updated_at")),
        )

    async def list_runs(
        self,
        *,
        limit: int = 20,
        sim_run_id: str | None = None,
        decision_trace_id: str | None = None,
        status: str | None = None,
        symbol: str | None = None,
        strategy_id: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
    ) -> list[SimRunStatusResponse]:
        bounded_limit = max(1, min(int(limit or 20), 100))
        columns = await self._get_table_columns("sim_runs")
        where_sql, params = self._build_run_filters(
            sim_runs_columns=columns,
            sim_run_id=sim_run_id,
            decision_trace_id=decision_trace_id,
            status=status,
            symbol=symbol,
            strategy_id=strategy_id,
            created_from=created_from,
            created_to=created_to,
        )
        updated_expr = "updated_at" if "updated_at" in columns else "created_at"
        rows = await self.fetch_all(
            f"""
            SELECT sim_run_id, status, created_at, {updated_expr} AS updated_at
            FROM sim_runs r
            {where_sql}
            ORDER BY created_at DESC, sim_run_id DESC
            LIMIT {bounded_limit}
            """,
            params,
        )
        return [
            SimRunStatusResponse(
                sim_run_id=str(row.get("sim_run_id") or ""),
                status=str(row.get("status") or "failed"),
                created_at=self._parse_datetime(row.get("created_at")),
                updated_at=self._parse_datetime(row.get("updated_at")),
            )
            for row in rows
        ]

    async def get_run_result(self, sim_run_id: str) -> SimRunResultResponse | None:
        result_columns = await self._get_table_columns("sim_results")
        summary_expr = (
            "s.summary_json" if "summary_json" in result_columns else "NULL AS summary_json"
        )
        recommendations_expr = (
            "s.recommendations_json"
            if "recommendations_json" in result_columns
            else "NULL AS recommendations_json"
        )
        diagnostics_expr = (
            "s.diagnostics_json" if "diagnostics_json" in result_columns else "NULL AS diagnostics_json"
        )
        row = await self.fetch_one(
            f"""
            SELECT
                r.sim_run_id,
                r.status,
                {summary_expr},
                {recommendations_expr},
                {diagnostics_expr}
            FROM sim_runs r
            LEFT JOIN sim_results s ON s.sim_run_id = r.sim_run_id
            WHERE r.sim_run_id = ?
            """,
            (sim_run_id,),
        )
        if row is None:
            return None
        status = str(row.get("status") or "failed")
        summary = self._load_json(row.get("summary_json"))
        recommendations = self._load_json(row.get("recommendations_json"))
        diagnostics = self._load_json(row.get("diagnostics_json"))
        result: SimEstimateResponse | None = None
        if isinstance(summary, Mapping) or isinstance(recommendations, Mapping) or isinstance(diagnostics, Mapping):
            exec_plan_id = await self._load_exec_plan_id(sim_run_id)
            result = SimEstimateResponse(
                status="ok" if status == "completed" else status,
                sim_run_id=str(row.get("sim_run_id") or sim_run_id),
                cache_hit=False,
                summary=dict(summary) if isinstance(summary, Mapping) else {},
                recommendations=dict(recommendations) if isinstance(recommendations, Mapping) else {},
                diagnostics=dict(diagnostics) if isinstance(diagnostics, Mapping) else {},
                exec_plan_id=exec_plan_id,
            )
        final_status = status if status in {"completed", "cancelled", "failed"} else "failed"
        return SimRunResultResponse(
            sim_run_id=str(row.get("sim_run_id") or sim_run_id),
            status=final_status,
            result=result,
        )

    async def list_run_details(
        self,
        *,
        limit: int = 20,
        sim_run_id: str | None = None,
        decision_trace_id: str | None = None,
        status: str | None = None,
        symbol: str | None = None,
        strategy_id: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
    ) -> list[SimRunDetailResponse]:
        bounded_limit = max(1, min(int(limit or 20), 100))
        run_columns = await self._get_table_columns("sim_runs")
        result_columns = await self._get_table_columns("sim_results")
        where_sql, params = self._build_run_filters(
            sim_runs_columns=run_columns,
            sim_run_id=sim_run_id,
            decision_trace_id=decision_trace_id,
            status=status,
            symbol=symbol,
            strategy_id=strategy_id,
            created_from=created_from,
            created_to=created_to,
        )
        decision_trace_expr = (
            "r.decision_trace_id"
            if "decision_trace_id" in run_columns
            else "NULL AS decision_trace_id"
        )
        exec_plan_expr = "r.exec_plan_id" if "exec_plan_id" in run_columns else "NULL AS exec_plan_id"
        trade_candidate_expr = (
            "r.trade_candidate_json"
            if "trade_candidate_json" in run_columns
            else "NULL AS trade_candidate_json"
        )
        updated_expr = "r.updated_at" if "updated_at" in run_columns else "r.created_at AS updated_at"
        summary_expr = (
            "s.summary_json" if "summary_json" in result_columns else "NULL AS summary_json"
        )
        recommendations_expr = (
            "s.recommendations_json"
            if "recommendations_json" in result_columns
            else "NULL AS recommendations_json"
        )
        diagnostics_expr = (
            "s.diagnostics_json" if "diagnostics_json" in result_columns else "NULL AS diagnostics_json"
        )
        rows = await self.fetch_all(
            f"""
            SELECT
                r.sim_run_id,
                r.status,
                {decision_trace_expr},
                {exec_plan_expr},
                {trade_candidate_expr},
                r.created_at,
                {updated_expr},
                {summary_expr},
                {recommendations_expr},
                {diagnostics_expr}
            FROM sim_runs r
            LEFT JOIN sim_results s ON s.sim_run_id = r.sim_run_id
            {where_sql}
            ORDER BY r.created_at DESC, r.sim_run_id DESC
            LIMIT {bounded_limit}
            """,
            params,
        )
        items: list[SimRunDetailResponse] = []
        for row in rows:
            sim_run_id = str(row.get("sim_run_id") or "")
            status = str(row.get("status") or "failed")
            exec_plan_id = self._clean_text(row.get("exec_plan_id"))
            trade_candidate = self._load_json(row.get("trade_candidate_json"))
            summary = self._load_json(row.get("summary_json"))
            recommendations = self._load_json(row.get("recommendations_json"))
            diagnostics = self._load_json(row.get("diagnostics_json"))
            result: SimEstimateResponse | None = None
            if isinstance(summary, Mapping) or isinstance(recommendations, Mapping) or isinstance(diagnostics, Mapping):
                if not exec_plan_id:
                    exec_plan_id = await self._load_exec_plan_id(sim_run_id)
                result = SimEstimateResponse(
                    status="ok" if status == "completed" else status,
                    sim_run_id=sim_run_id,
                    cache_hit=False,
                    summary=dict(summary) if isinstance(summary, Mapping) else {},
                    recommendations=dict(recommendations) if isinstance(recommendations, Mapping) else {},
                    diagnostics=dict(diagnostics) if isinstance(diagnostics, Mapping) else {},
                    exec_plan_id=exec_plan_id,
                )
            items.append(
                SimRunDetailResponse(
                    sim_run_id=sim_run_id,
                    status=status,
                    created_at=self._parse_datetime(row.get("created_at")),
                    updated_at=self._parse_datetime(row.get("updated_at")),
                    decision_trace_id=self._clean_text(row.get("decision_trace_id")),
                    exec_plan_id=exec_plan_id,
                    trade_candidate=dict(trade_candidate) if isinstance(trade_candidate, Mapping) else {},
                    result=result,
                )
            )
        return items

    async def cancel_run(self, sim_run_id: str) -> SimRunStatusResponse | None:
        existing = await self.get_run(sim_run_id)
        if existing is None:
            return None
        now = self._utc_now_sql()
        await self.execute(
            """
            UPDATE sim_runs
            SET status = ?, updated_at = ?, finished_at = ?
            WHERE sim_run_id = ?
            """,
            ("cancelled", now, now, sim_run_id),
        )
        await self.execute(
            """
            UPDATE sim_results
            SET status = ?, updated_at = ?
            WHERE sim_run_id = ?
            """,
            ("cancelled", now, sim_run_id),
        )
        return SimRunStatusResponse(
            sim_run_id=existing.sim_run_id,
            status="cancelled",
            created_at=existing.created_at,
            updated_at=self._parse_datetime(now),
        )

    async def list_templates(self) -> list[SimTemplatePayload]:
        columns = await self._get_table_columns("sim_templates")
        config_expr = (
            "config_json" if "config_json" in columns else "NULL AS config_json"
        )
        order_by = "updated_at DESC, template_id DESC" if "updated_at" in columns else "template_id DESC"
        rows = await self.fetch_all(
            f"""
            SELECT template_id, name, enabled, {config_expr}
            FROM sim_templates
            ORDER BY {order_by}
            """
        )
        items: list[SimTemplatePayload] = []
        for row in rows:
            config = self._load_json(row.get("config_json"))
            items.append(
                SimTemplatePayload(
                    template_id=str(row.get("template_id") or ""),
                    name=str(row.get("name") or ""),
                    enabled=bool(row.get("enabled")),
                    config=dict(config) if isinstance(config, Mapping) else {},
                )
            )
        return items

    async def upsert_template(self, payload: SimTemplatePayload) -> SimTemplatePayload:
        now = self._utc_now_sql()
        await self.execute(
            """
            INSERT INTO sim_templates (
                template_id,
                name,
                enabled,
                config_json,
                created_at,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE
                name = VALUES(name),
                enabled = VALUES(enabled),
                config_json = VALUES(config_json),
                updated_at = VALUES(updated_at)
            """,
            (
                payload.template_id,
                payload.name,
                int(bool(payload.enabled)),
                self._dump_json(dict(payload.config)),
                now,
                now,
            ),
        )
        return payload

    async def delete_template(self, template_id: str) -> bool:
        existing = await self.fetch_one(
            """
            SELECT template_id
            FROM sim_templates
            WHERE template_id = ?
            """,
            (template_id,),
        )
        if existing is None:
            return False
        await self.execute(
            """
            DELETE FROM sim_templates
            WHERE template_id = ?
            """,
            (template_id,),
        )
        return True

    async def _load_exec_plan_id(self, sim_run_id: str) -> str | None:
        columns = await self._get_table_columns("sim_runs")
        if "exec_plan_id" not in columns:
            return None
        row = await self.fetch_one(
            """
            SELECT exec_plan_id
            FROM sim_runs
            WHERE sim_run_id = ?
            """,
            (sim_run_id,),
        )
        if row is None:
            return None
        return self._clean_text(row.get("exec_plan_id"))

    async def _list_indexes(self, table_name: str) -> set[str]:
        try:
            rows = await self.fetch_all(f"SHOW INDEX FROM {table_name}")
        except Exception:
            return set()
        indexes: set[str] = set()
        for row in rows:
            key_name = row.get("Key_name") or row.get("key_name")
            if isinstance(key_name, str) and key_name:
                indexes.add(key_name)
        return indexes

    async def _ensure_index(
        self,
        table_name: str,
        index_name: str,
        definition: str,
    ) -> None:
        indexes = await self._list_indexes(table_name)
        if index_name in indexes:
            return
        try:
            await self.execute(
                f"CREATE INDEX {index_name} ON {table_name} ({definition})"
            )
        except Exception:
            return

    async def _ensure_indexes(self) -> None:
        await self._ensure_index(
            "sim_runs",
            "idx_sim_runs_created_run_id",
            "created_at, sim_run_id",
        )

    @staticmethod
    def _dump_json(value: Mapping[str, Any]) -> str:
        return json.dumps(value, default=str)

    @staticmethod
    def _load_json(value: Any) -> Any:
        if value in (None, "", b""):
            return None
        if isinstance(value, (dict, list)):
            return value
        try:
            return json.loads(value)
        except (TypeError, json.JSONDecodeError):
            return None

    @staticmethod
    def _clean_text(value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @staticmethod
    def _to_float(value: Any) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool):
            return float(int(value))
        if isinstance(value, (int, float)):
            return float(value)
        text = str(value).strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None

    @staticmethod
    def _utc_now_sql() -> str:
        return datetime.now(timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _parse_datetime(value: Any) -> datetime:
        if isinstance(value, datetime):
            return value
        text = str(value or "").strip()
        if not text:
            return datetime.now(timezone.utc)
        normalised = text.replace(" ", "T", 1)
        try:
            parsed = datetime.fromisoformat(normalised)
        except ValueError:
            parsed = datetime.now(timezone.utc)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        else:
            parsed = parsed.astimezone(timezone.utc)
        return parsed

    @staticmethod
    def _build_run_filters(
        *,
        sim_runs_columns: set[str],
        sim_run_id: str | None,
        decision_trace_id: str | None,
        status: str | None,
        symbol: str | None,
        strategy_id: str | None,
        created_from: str | None,
        created_to: str | None,
    ) -> tuple[str, tuple[Any, ...]]:
        clauses: list[str] = []
        params: list[Any] = []
        run_id_text = (sim_run_id or "").strip()
        if run_id_text:
            clauses.append("r.sim_run_id = ?")
            params.append(run_id_text)
        decision_trace_text = (decision_trace_id or "").strip()
        if decision_trace_text and "decision_trace_id" in sim_runs_columns:
            clauses.append("r.decision_trace_id = ?")
            params.append(decision_trace_text)
        status_text = (status or "").strip().lower()
        if status_text:
            clauses.append("LOWER(r.status) = ?")
            params.append(status_text)
        symbol_text = (symbol or "").strip().upper()
        if symbol_text and "trade_candidate_json" in sim_runs_columns:
            clauses.append(
                "UPPER(JSON_UNQUOTE(JSON_EXTRACT(r.trade_candidate_json, '$.symbol'))) = ?"
            )
            params.append(symbol_text)
        strategy_text = (strategy_id or "").strip()
        if strategy_text and "trade_candidate_json" in sim_runs_columns:
            clauses.append(
                "JSON_UNQUOTE(JSON_EXTRACT(r.trade_candidate_json, '$.strategy_id')) = ?"
            )
            params.append(strategy_text)
        from_text = (created_from or "").strip()
        if from_text:
            clauses.append("r.created_at >= ?")
            params.append(from_text)
        to_text = (created_to or "").strip()
        if to_text:
            clauses.append("r.created_at <= ?")
            params.append(to_text)
        if not clauses:
            return "", tuple()
        return f"WHERE {' AND '.join(clauses)}", tuple(params)

    async def _get_table_columns(self, table_name: str) -> set[str]:
        cached = self._table_columns.get(table_name)
        if cached is not None:
            return cached
        async with self._columns_lock:
            cached = self._table_columns.get(table_name)
            if cached is not None:
                return cached
            columns: set[str] = set()
            try:
                pragma_rows = await self.fetch_all(f"PRAGMA table_info({table_name})")
            except Exception:
                pragma_rows = []
            for row in pragma_rows or []:
                name = row.get("name")
                if isinstance(name, str) and name:
                    columns.add(name)
            if not columns:
                try:
                    describe_rows = await self.fetch_all(f"SHOW COLUMNS FROM {table_name}")
                except Exception:
                    describe_rows = []
                for row in describe_rows or []:
                    field = row.get("Field") or row.get("field")
                    if isinstance(field, str) and field:
                        columns.add(field)
            self._table_columns[table_name] = columns
            return columns

    async def _ensure_base_tables(self) -> None:
        create_sql = (
            """
            CREATE TABLE IF NOT EXISTS sim_runs (
                sim_run_id VARCHAR(191) NOT NULL PRIMARY KEY,
                correlation_id VARCHAR(191) NULL,
                decision_trace_id VARCHAR(191) NULL,
                run_mode VARCHAR(32) NULL,
                status VARCHAR(32) NOT NULL,
                priority INTEGER NULL,
                timeout_ms INTEGER NULL,
                budget_json JSON NULL,
                model_version_map_json JSON NULL,
                trade_candidate_json JSON NULL,
                payoff_spec_json JSON NULL,
                exec_plan_id VARCHAR(191) NULL,
                created_at DATETIME NULL,
                started_at DATETIME NULL,
                finished_at DATETIME NULL,
                updated_at DATETIME NULL,
                error TEXT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS sim_results (
                sim_run_id VARCHAR(191) NOT NULL PRIMARY KEY,
                status VARCHAR(32) NULL,
                summary_json JSON NULL,
                recommendations_json JSON NULL,
                diagnostics_json JSON NULL,
                created_at DATETIME NULL,
                updated_at DATETIME NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS sim_templates (
                template_id VARCHAR(191) NOT NULL PRIMARY KEY,
                name VARCHAR(255) NOT NULL,
                enabled TINYINT(1) NOT NULL DEFAULT 1,
                config_json JSON NULL,
                created_at DATETIME NULL,
                updated_at DATETIME NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS exec_plans (
                exec_plan_id VARCHAR(191) NOT NULL PRIMARY KEY,
                sim_run_id VARCHAR(191) NULL,
                decision_trace_id VARCHAR(191) NULL,
                symbol VARCHAR(64) NULL,
                side VARCHAR(16) NULL,
                quantity DOUBLE NULL,
                plan_json JSON NULL,
                created_at DATETIME NULL,
                updated_at DATETIME NULL
            )
            """,
        )
        for sql in create_sql:
            try:
                await self.execute(sql)
            except Exception:
                pass
