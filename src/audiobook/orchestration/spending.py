from __future__ import annotations

import fcntl
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import TypeVar
from uuid import uuid4

from audiobook.orchestration.store import StateStore
from audiobook.providers.contracts import (
    DraftResult,
    LearningModuleResult,
    ProviderError,
    ProviderErrorCode,
    SpeechProvider,
    SpeechRequest,
    SpeechResult,
)

MICROS_PER_USD = 1_000_000
PaidResult = TypeVar("PaidResult", SpeechResult, DraftResult, LearningModuleResult)


def _micros(amount: float, *, rounding: str = ROUND_CEILING) -> int:
    dollars = Decimal(str(amount))
    if not dollars.is_finite() or dollars < 0:
        raise ValueError("Use a finite, nonnegative USD amount")
    return int((dollars * MICROS_PER_USD).to_integral_value(rounding=rounding))


def _total(connection: sqlite3.Connection, batch_id: str | None) -> int:
    return connection.execute(
        """SELECT COALESCE(SUM(COALESCE(actual_micros, estimate_micros)), 0)
        FROM speech_spending WHERE ? IS NULL OR batch_id = ?""",
        (batch_id, batch_id),
    ).fetchone()[0]


def _check_limit(total: int, maximum: int | None, label: str) -> None:
    if maximum is not None and total > maximum:
        raise ProviderError(
            f"Estimated or reported speech spending ${total / MICROS_PER_USD:.6f} "
            f"exceeds the {label} limit ${maximum / MICROS_PER_USD:.6f}",
            code=ProviderErrorCode.BUDGET_EXCEEDED,
            provider_id="orchestrator",
        )


class SpeechBudget:
    def __init__(self, store: StateStore, workspace_limit_usd: float | None) -> None:
        self.store = store
        self.workspace_limit = (
            _micros(workspace_limit_usd, rounding=ROUND_FLOOR)
            if workspace_limit_usd is not None
            else None
        )

    @contextmanager
    def reserve(
        self, provider_id: str, estimates: Mapping[str, float], run_limit_usd: float
    ) -> Iterator[SpeechReservation]:
        batch_id = uuid4().hex
        costs = {request_id: _micros(amount) for request_id, amount in estimates.items()}
        run_limit = _micros(run_limit_usd, rounding=ROUND_FLOOR)
        _check_limit(sum(costs.values()), run_limit, "run")
        with self.store.path.with_suffix(".speech.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError("Another paid speech run is active in this workspace") from exc
            with self.store.connect() as connection:
                # The workspace lock proves leftover reservations have no active owner.
                connection.execute("DELETE FROM speech_spending WHERE state = 'reserved'")
            with self.store.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                _check_limit(
                    _total(connection, None) + sum(costs.values()),
                    self.workspace_limit,
                    "workspace",
                )
                connection.executemany(
                    """INSERT INTO speech_spending
                    (batch_id, request_id, provider_id, state, estimate_micros)
                    VALUES (?, ?, ?, 'reserved', ?)""",
                    (
                        (batch_id, request_id, provider_id, estimate)
                        for request_id, estimate in costs.items()
                    ),
                )
            try:
                yield SpeechReservation(self.store, batch_id, run_limit, self.workspace_limit)
            finally:
                with self.store.connect() as connection:
                    connection.execute(
                        "DELETE FROM speech_spending WHERE batch_id = ? AND state = 'reserved'",
                        (batch_id,),
                    )

    def summary(self) -> dict:
        with self.store.connect() as connection:
            row = connection.execute(
                """SELECT
                    COALESCE(SUM(COALESCE(actual_micros, estimate_micros)), 0) AS total_micros,
                    COUNT(*) FILTER (WHERE state = 'reserved') AS reserved,
                    COUNT(*) FILTER (WHERE state = 'submitted') AS unconfirmed,
                    COUNT(*) FILTER (
                        WHERE state = 'completed' AND actual_micros IS NULL
                    ) AS estimated,
                    COUNT(actual_micros) AS reconciled
                FROM speech_spending"""
            ).fetchone()
        return dict(row)


class SpeechReservation:
    def __init__(
        self, store: StateStore, batch_id: str, run_limit: int, workspace_limit: int | None
    ) -> None:
        self.store = store
        self.batch_id = batch_id
        self.run_limit = run_limit
        self.workspace_limit = workspace_limit

    def synthesize(self, provider: SpeechProvider, request: SpeechRequest) -> SpeechResult:
        return self.submit(
            provider.capabilities.provider_id,
            request.request_id,
            lambda: provider.synthesize(request),
        )

    def reserve_additional(self, provider_id: str, estimates: Mapping[str, float]) -> None:
        if not estimates:
            return
        costs = {request_id: _micros(amount) for request_id, amount in estimates.items()}
        additional = sum(costs.values())
        with self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            _check_limit(_total(connection, self.batch_id) + additional, self.run_limit, "run")
            _check_limit(_total(connection, None) + additional, self.workspace_limit, "workspace")
            connection.executemany(
                """INSERT INTO speech_spending
                   (batch_id, request_id, provider_id, state, estimate_micros)
                   VALUES (?, ?, ?, 'reserved', ?)""",
                (
                    (self.batch_id, request_id, provider_id, cost)
                    for request_id, cost in costs.items()
                ),
            )

    def submit(
        self, provider_id: str, request_id: str, operation: Callable[[], PaidResult]
    ) -> PaidResult:
        keys = (self.batch_id, request_id, provider_id)
        with self.store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            _check_limit(_total(connection, self.batch_id), self.run_limit, "run")
            _check_limit(_total(connection, None), self.workspace_limit, "workspace")
            updated = connection.execute(
                """UPDATE speech_spending SET state = 'submitted'
                WHERE batch_id = ? AND request_id = ? AND provider_id = ? AND state = 'reserved'""",
                keys,
            )
            if updated.rowcount != 1:
                raise ValueError("This paid request has no unused reservation")

        result = operation()

        actual = result.usage.cost_usd
        with self.store.connect() as connection:
            connection.execute(
                """UPDATE speech_spending SET state = 'completed', actual_micros = ?
                WHERE batch_id = ? AND request_id = ? AND provider_id = ?""",
                (None if actual is None else _micros(actual), *keys),
            )
        return result
