import os
from io import TextIOBase

from pydantic import BaseModel

from literature_pipeline.protocol.writer import JsonlWriter


class ProtocolOutput:
    def __init__(self, stream: TextIOBase) -> None:
        self._stream = stream
        self._closed = False

    @classmethod
    def from_stdout_fd(cls) -> "ProtocolOutput":
        protocol_fd = os.dup(1)
        protocol_stream = os.fdopen(
            protocol_fd,
            "w",
            encoding="utf-8",
            newline="\n",
            buffering=1,
        )
        return cls(stream=protocol_stream)

    def _ensure_open(self) -> None:
        if self._closed:
            raise ValueError("protocol output is closed")

    def write_json(self, model: BaseModel) -> None:
        self._ensure_open()
        self._stream.write(model.model_dump_json(exclude_defaults=False) + "\n")
        self._stream.flush()

    def create_jsonl_writer(self, run_id: str) -> JsonlWriter:
        self._ensure_open()
        return JsonlWriter(self._stream, run_id)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._stream.close()

    def __enter__(self) -> "ProtocolOutput":
        self._ensure_open()
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.close()
