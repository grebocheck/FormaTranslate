"""Append paid batches before publishing individual results to project memory."""

from __future__ import annotations

import json
import os
import uuid
from contextlib import suppress

from forma.core.models import FormaError
from forma.persistence.files import atomic_bytes, atomic_json


def replay_batches(checkpoint, state):
    """Restore interrupted batches into the ordinary, still unvalidated checkpoint.

    Only the generation named by this exact checkpoint can contribute. Every
    candidate subsequently passes the normal markup, number and identity checks.
    """
    generation = state.pop("batch_generation", None)
    if not isinstance(generation, str) or not generation:
        return
    try:
        with checkpoint.with_suffix(".batches").open("rb") as stream:
            for line in stream:
                if not line.endswith(b"\n"):
                    break  # Interrupted append. Earlier complete records are durable.
                marker, stage, values = json.loads(line)
                if marker != generation:
                    continue
                if stage not in ("drafts", "translations") or not isinstance(values, dict):
                    raise ValueError
                if not isinstance(state.get(stage), dict):
                    state[stage] = {}
                state[stage].update(values)
    except FileNotFoundError:
        # The snapshot is installed before opening the first batch.
        return
    except (ValueError, OSError, TypeError, UnicodeError, RecursionError):
        raise FormaError(
            "Не вдалося прочитати дані відновлення перекладу. Збережені правки не змінено."
        ) from None


class BatchJournal:
    """One writer under the document lock. Compact after the workers drain."""

    def __init__(self, checkpoint, state):
        self.checkpoint = checkpoint
        self.path = checkpoint.with_suffix(".batches")
        self.generation = uuid.uuid4().hex
        if state is None:
            return  # Entirely cached run. Only the final snapshot is needed.
        # First make replayed values durable. If interrupted before truncation,
        # records from the previous generation are ignored on the next start.
        state["batch_generation"] = self.generation
        atomic_json(checkpoint, state)
        atomic_bytes(self.path, b"")

    def append(self, stage, values):
        record = json.dumps([self.generation, stage, values], ensure_ascii=False, separators=(",", ":"))
        with self.path.open("r+b", buffering=0) as stream:
            offset = stream.seek(0, os.SEEK_END)
            data = memoryview(record.encode() + b"\n")
            try:
                while data:
                    count = stream.write(data)
                    if not count:
                        raise OSError("Incomplete checkpoint write")
                    data = data[count:]
            except OSError:
                # Never append a sibling response to a partial JSON record.
                stream.truncate(offset)
                raise
            os.fsync(stream.fileno())

    def compact(self, state):
        state.pop("batch_generation", None)
        atomic_json(self.checkpoint, state)
        # A committed snapshot no longer references this private journal.
        with suppress(OSError):
            self.path.unlink()
