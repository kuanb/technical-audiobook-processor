from __future__ import annotations

import re
from decimal import Decimal

from audiobook.narration.mathml import speak_mathml
from audiobook.providers.contracts import (
    CostEstimate,
    EditorialDetail,
    EditorialRequest,
    EditorialResult,
    ProviderCapabilities,
    ProviderUsage,
)

NUMBER = re.compile(r"[+\-−]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?%?")


def _sentence(text: str) -> str:
    return text if text.endswith((".", "?", "!")) else f"{text}."


def _column_ranges(request: EditorialRequest) -> list[str]:
    if len(request.table_rows) < 2 or request.detail == EditorialDetail.CONCISE:
        return []
    width = len(request.table_rows[0])
    if not width or any(len(row) != width for row in request.table_rows):
        return []
    headers = [row for row in request.table_headers if len(row) == width]
    if not headers:
        return []
    limit = 1 if request.detail == EditorialDetail.BALANCED else 2
    statements = []
    for index, column in enumerate(zip(*request.table_rows, strict=True)):
        label = ", ".join(dict.fromkeys(row[index] for row in headers if row[index]))
        values = tuple(value.strip() for value in column)
        if (
            not label
            or not all(NUMBER.fullmatch(value) for value in values)
            or len({value.endswith("%") for value in values}) != 1
        ):
            continue
        numbers = [
            Decimal(value.rstrip("%").replace(",", "").replace("−", "-")) for value in values
        ]
        low = min(range(len(numbers)), key=numbers.__getitem__)
        high = max(range(len(numbers)), key=numbers.__getitem__)
        if numbers[low] == numbers[high]:
            continue
        low_text, high_text = [
            f"negative {value[1:]}" if value.startswith(("-", "−")) else value
            for value in (values[low], values[high])
        ]
        statements.append(f"{label} ranges from {low_text} to {high_text}.")
        if len(statements) == limit:
            break
    return statements


class SourceEditorialProvider:
    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider_id="source", models=("retained-source-v1",), local=True
        )

    def estimate_cost(self, request: EditorialRequest) -> CostEstimate:
        return CostEstimate(
            amount=0, estimated_units=len(request.source_text), unit_name="characters"
        )

    def describe(self, request: EditorialRequest) -> EditorialResult:
        label = request.source_label.strip()
        if request.source_kind == "equation" and label and label[0] in "(0123456789":
            label = f"Equation {label}"
        caption = request.source_text.strip()
        evidence = [request.source_block_id]
        narration = [_sentence(label)]
        if (
            caption
            and request.source_kind != "equation"
            and caption.rstrip(".").casefold() != label.rstrip(".").casefold()
        ):
            narration.append(_sentence(caption))
            evidence.append(caption)

        uncertainty = None
        match request.source_kind:
            case "figure":
                uncertainty = "This draft uses the source caption. Review the original for axes, trends, and plotted values."
            case "table":
                count = len(request.table_rows)
                if count:
                    unit = "data row" if count == 1 else "data rows"
                    narration.append(f"The source lists {count} {unit}.")
                    ranges = _column_ranges(request)
                    narration.extend(ranges)
                    evidence.extend(ranges)
                else:
                    uncertainty = "Structured rows were unavailable. Review the original table."
            case "pseudocode":
                if request.step_count:
                    unit = "step" if request.step_count == 1 else "steps"
                    narration.append(f"The source lists {request.step_count} {unit}.")
                uncertainty = "Review the source steps for implementation details."
            case "equation":
                spoken = speak_mathml(request.mathml)
                if spoken:
                    narration.append(_sentence(spoken))
                    if caption:
                        evidence.append(caption)
                else:
                    uncertainty = (
                        "This equation needs a spoken rendering reviewed against the original."
                    )

        if len(narration) == 1:
            narration.append("See the original in the companion guide.")
        return EditorialResult(
            request_id=request.request_id,
            narration=" ".join(narration),
            evidence=tuple(evidence),
            uncertainty=uncertainty,
            provider_id=self.capabilities.provider_id,
            model_id=self.capabilities.models[0],
            usage=ProviderUsage(input_units=len(request.source_text)),
        )
