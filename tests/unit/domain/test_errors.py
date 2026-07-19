import pytest
from pydantic import ValidationError

from literature_pipeline.domain.errors import (
    ErrorCode,
    ErrorProblem,
    PipelineError,
    WarningCode,
    WarningProblem,
)


def test_frozen_warning_problem_has_required_wire_fields() -> None:
    warning = WarningProblem(
        code=WarningCode.LOG_WRITE_WARNING,
        message="日志目录不可写",
        suggestion="检查日志目录权限",
    )

    assert warning.model_dump(exclude_defaults=False) == {
        "code": WarningCode.LOG_WRITE_WARNING,
        "message": "日志目录不可写",
        "suggestion": "检查日志目录权限",
        "retryable": False,
    }


def test_error_problem_and_pipeline_error_preserve_problem() -> None:
    problem = ErrorProblem(
        code=ErrorCode.OUTPUT_ROOT_NOT_WRITABLE,
        message="output unavailable",
        suggestion="choose another output root",
        retryable=False,
    )

    error = PipelineError(problem)

    assert error.problem is problem
    assert str(error) == problem.message


def test_problem_models_forbid_unknown_wire_fields() -> None:
    with pytest.raises(ValidationError):
        WarningProblem(
            code=WarningCode.LOG_WRITE_WARNING,
            message="m",
            suggestion="s",
            retryable=False,
            detail="private path",  # type: ignore[call-arg]
        )


def test_protocol_v1_codes_include_logging_and_internal_error() -> None:
    assert WarningCode.LOG_WRITE_WARNING.value == "LOG_WRITE_WARNING"
    assert ErrorCode.INTERNAL_ERROR.value == "INTERNAL_ERROR"
