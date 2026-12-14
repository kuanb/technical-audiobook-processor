from __future__ import annotations

from audiobook.domain.models import EditorialReplacement, FigureBlock, PseudocodeBlock, TableBlock

POLICY_VERSION = "manual-plos-0362515-v1"


def initial_replacement(
    block: FigureBlock | TableBlock | PseudocodeBlock,
) -> EditorialReplacement | None:
    if isinstance(block, TableBlock) and block.source.source_format == "pdf":
        return EditorialReplacement(
            id=f"manual-{block.id}",
            source_block_id=block.id,
            source_label=block.label,
            text=f"See {block.label} in the source PDF.",
            provenance="manual",
            author="Audiobook Studio",
            policy_version=POLICY_VERSION,
            evidence=(block.original_identifier, block.caption),
        )
    narrations = {
        "pone.0362515.g003": (
            "Figure 3 has two panels. On the left, travel speed is constant within each time "
            "period but may step up or down at the period boundaries from h zero through h m. "
            "On the right, those speed levels are integrated into cumulative distance, so the "
            "line remains continuous while its slope changes at each boundary. A vehicle leaving "
            "at time i accumulates distance across successive traffic periods until it reaches "
            "the required path length."
        ),
        "pone.0362515.t001": (
            "Table 1 defines the notation used for time-dependent travel. The main groups are the "
            "path-specific congestion coefficient and network speed for each period; distance and "
            "remaining-distance terms for a chosen arc; the vehicle's departure and available "
            "travel time; and the breakpoints and travel-time values used in the later piecewise "
            "linear approximation."
        ),
        "pone.0362515.t002": (
            "Table 2 gives a twelve-step travel-time procedure. It first computes how far the "
            "vehicle can move before the current period ends. If that covers the path, travel time "
            "is returned immediately. Otherwise, it subtracts the distance already covered, moves "
            "to the next period, and repeats. In the final period it adds the fractional time "
            "needed for the remaining distance to the full periods already traversed."
        ),
        "pone.0362515.t014": (
            "The following unlabeled source table describes how the authors generate breakpoints "
            "for a piecewise linear travel-time function. They sample departure times at a chosen "
            "precision, calculate the corresponding travel times with Table 2, and retain a time "
            "as a breakpoint when the slope between adjacent samples changes."
        ),
    }
    text = narrations.get(block.original_identifier)
    if text is None:
        return None
    label = block.label if getattr(block, "label", None) else block.original_identifier
    return EditorialReplacement(
        id=f"manual-{block.original_identifier}",
        source_block_id=block.id,
        source_label=label,
        text=text,
        provenance="manual",
        author="initial engineering demonstration",
        policy_version=POLICY_VERSION,
        evidence=(block.original_identifier, block.caption),
        uncertainty=(
            "The source provides no label for this table; its identifier is retained verbatim."
            if block.original_identifier == "pone.0362515.t014"
            else None
        ),
    )
