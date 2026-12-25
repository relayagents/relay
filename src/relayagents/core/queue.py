"""Job-queue plumbing shared by relay-api (enqueue) and the workers (consume).

arq pickles jobs by default, which turns "can write to Redis" into "can run code in the workers".
Relay jobs only carry JSON-able arguments, so we serialize as JSON on both sides.
"""

from __future__ import annotations

import json
from typing import Any

from arq.connections import ArqRedis, RedisSettings, create_pool
from arq.constants import result_key_prefix


def job_serializer(data: Any) -> bytes:
    return json.dumps(data, default=str).encode()


def job_deserializer(raw: bytes) -> Any:
    return json.loads(raw)


async def connect(redis_url: str) -> ArqRedis:
    return await create_pool(
        RedisSettings.from_dsn(redis_url),
        job_serializer=job_serializer,
        job_deserializer=job_deserializer,
    )


# Name both queues explicitly. Inside an arq worker, ``ctx["redis"]`` defaults to that worker's
# own queue, so an unqualified enqueue from relay-ingest would land back on relay:ingest.
WORKER_QUEUE = "arq:queue"  # relay-workers (arq's default name)
INGEST_QUEUE = "relay:ingest"  # relay-ingest, wherever the GPU is
MEETING_JOBS = ("transcribe_meeting", "extract_meeting")


def next_meeting_job(transcript_path: str | None) -> str:
    """The job a ``queued`` meeting needs. A saved transcript means transcription is over."""
    return "extract_meeting" if transcript_path else "transcribe_meeting"


async def enqueue_meeting_job(redis: ArqRedis, function: str, meeting_id: str) -> bool:
    """Enqueue a meeting's next job under a fixed id, ``<function>:<meeting_id>``.

    arq treats ``_job_id`` as unique: while that job is queued or running, the enqueue is a no-op.
    That makes this safe to call from the upload route, the ingest worker, and the stale-meeting
    sweeper at once. Returns False when arq already held the job.

    arq also refuses the id for an hour after the job ends, while it keeps the job's result. Nobody
    reads a meeting job's result, and it would block a retry, so it is dropped first. arq writes it
    in the transaction that removes the job, so a live job never has one.
    """
    if function not in MEETING_JOBS:
        raise ValueError(f"not a meeting job: {function}")
    queue = INGEST_QUEUE if function == "transcribe_meeting" else WORKER_QUEUE
    job_id = f"{function}:{meeting_id}"
    await redis.delete(result_key_prefix + job_id)
    job = await redis.enqueue_job(function, meeting_id, _job_id=job_id, _queue_name=queue)
    return job is not None
