from collections.abc import Iterable

from literature_pipeline.domain.errors import WarningCode, WarningProblem


def merge_warnings(*groups: Iterable[WarningProblem]) -> tuple[WarningProblem, ...]:
    merged: list[WarningProblem] = []
    seen: set[tuple[WarningCode, str, str]] = set()
    for group in groups:
        for warning in group:
            identity = (warning.code, warning.message, warning.suggestion)
            if identity not in seen:
                seen.add(identity)
                merged.append(warning)
    return tuple(merged)
