"""Idempotent queue publishing and ingestion retry/status worker behavior."""

import asyncio
import json
import unittest
from unittest.mock import patch

from app.core.config import settings
from app.documents.queue import enqueue_document_job
from app.documents import worker as document_worker


class FakeQueueRedis:
    instances = []

    def __init__(self):
        self.keys = set()
        self.queue = []
        self.set_calls = []
        self.rpush_calls = []
        self.delete_calls = []
        self.closed = False
        self.fail_rpush = False
        self.reservation_present_at_pop = []

    @classmethod
    def from_url(cls, *args, **kwargs):
        instance = cls()
        cls.instances.append(instance)
        return instance

    async def set(self, key, value, nx=False, ex=None):
        self.set_calls.append((key, value, nx, ex))
        if nx and key in self.keys:
            return None
        self.keys.add(key)
        return True

    async def rpush(self, queue, value):
        self.rpush_calls.append((queue, value))
        if self.fail_rpush:
            raise RuntimeError("synthetic Redis failure")
        self.queue.append((queue, value))

    async def delete(self, key):
        self.delete_calls.append(key)
        self.keys.discard(key)

    async def blpop(self, queue, timeout=0):
        for index, item in enumerate(self.queue):
            if item[0] == queue:
                _, value = self.queue.pop(index)
                try:
                    job = json.loads(value)
                    document_id = str(job.get("uuid") or job.get("id") or "")
                    if document_id:
                        self.reservation_present_at_pop.append(
                            f"document_ingest:queued:{document_id}" in self.keys
                        )
                except (TypeError, ValueError):
                    pass
                return queue, value
        await asyncio.sleep(0)
        return None

    async def lpush(self, queue, value):
        self.queue.insert(0, (queue, value))

    async def aclose(self):
        self.closed = True


class DocumentQueueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeQueueRedis.instances = []

    async def test_enqueue_uses_document_id_as_idempotency_key(self):
        redis_instance = FakeQueueRedis()
        with patch.object(settings, "redis_url", "redis://test"), \
             patch("app.documents.queue.Redis.from_url", return_value=redis_instance):
            first = await enqueue_document_job({"uuid": "doc-1", "file_name": "a.txt"})
            second = await enqueue_document_job({"uuid": "doc-1", "file_name": "a.txt"})
        self.assertTrue(first)
        self.assertFalse(second)
        self.assertEqual(len(redis_instance.rpush_calls), 1)
        self.assertEqual(redis_instance.set_calls[0][3], 7 * 24 * 60 * 60)
        self.assertTrue(redis_instance.closed)

    async def test_failed_queue_write_releases_idempotency_reservation(self):
        redis_instance = FakeQueueRedis()
        redis_instance.fail_rpush = True
        with patch.object(settings, "redis_url", "redis://test"), \
             patch("app.documents.queue.Redis.from_url", return_value=redis_instance):
            with self.assertRaises(RuntimeError):
                await enqueue_document_job({"uuid": "doc-rollback", "file_name": "a.txt"})
        self.assertEqual(redis_instance.delete_calls, ["document_ingest:queued:doc-rollback"])
        self.assertNotIn("document_ingest:queued:doc-rollback", redis_instance.keys)
        self.assertTrue(redis_instance.closed)

    async def test_invalid_job_is_rejected_before_redis_is_created(self):
        with patch("app.documents.queue.Redis", FakeQueueRedis):
            with self.assertRaises(ValueError):
                await enqueue_document_job({"file_name": "missing-id.txt"})
        self.assertEqual(FakeQueueRedis.instances, [])

    async def test_failed_ingestion_retries_then_marks_job_failed(self):
        stop = asyncio.Event()
        FakeQueueRedis.instances = []
        job = {"uuid": "doc-2", "attempt": 0, "storage_path": "school/a.txt", "file_name": "a.txt"}
        redis_instance = FakeQueueRedis()
        redis_instance.queue.append((document_worker.QUEUE, json.dumps(job)))
        redis_instance.keys.add("document_ingest:queued:doc-2")
        class FakeRepository:
            def __init__(self):
                self.statuses = []

            async def update_processing_status(self, document_id, status):
                self.statuses.append((document_id, status))
                if status == "failed":
                    stop.set()

        repository = FakeRepository()

        class AlwaysFailProcessor:
            def __init__(self, _repository, *, extractor):
                pass

            async def process(self, _job):
                raise RuntimeError("synthetic processor failure")

        async def no_wait(_delay):
            return None

        with patch.object(settings, "redis_url", "redis://test"), \
             patch.object(settings, "document_worker_max_retries", 2), \
             patch.object(document_worker.Redis, "from_url", return_value=redis_instance), \
             patch.object(document_worker, "SupabaseDocumentRepository", return_value=repository), \
             patch.object(document_worker, "DocumentIngestionProcessor", AlwaysFailProcessor), \
             patch.object(document_worker.asyncio, "sleep", no_wait):
            await document_worker.run_document_worker(stop)

        self.assertEqual(len(redis_instance.rpush_calls), 1)
        retry_payload = json.loads(redis_instance.rpush_calls[0][1])
        self.assertEqual(retry_payload["attempt"], 1)
        self.assertEqual(redis_instance.reservation_present_at_pop, [True, True])
        self.assertNotIn("document_ingest:queued:doc-2", redis_instance.keys)
        self.assertIn(("doc-2", "failed"), repository.statuses)
        self.assertTrue(redis_instance.closed)

    async def test_successful_ingestion_releases_reservation(self):
        stop = asyncio.Event()
        redis_instance = FakeQueueRedis()
        job = {"uuid": "doc-success", "attempt": 0,
               "storage_path": "school/a.txt", "file_name": "a.txt"}
        redis_instance.queue.append((document_worker.QUEUE, json.dumps(job)))
        reservation_key = "document_ingest:queued:doc-success"
        redis_instance.keys.add(reservation_key)

        class FakeRepository:
            async def update_processing_status(self, _document_id, _status):
                return None

        class SuccessfulProcessor:
            def __init__(self, _repository, *, extractor):
                pass

            async def process(self, _job):
                stop.set()
                return 3

        with patch.object(settings, "redis_url", "redis://test"), \
             patch.object(document_worker.Redis, "from_url", return_value=redis_instance), \
             patch.object(document_worker, "SupabaseDocumentRepository", return_value=FakeRepository()), \
             patch.object(document_worker, "DocumentIngestionProcessor", SuccessfulProcessor):
            await document_worker.run_document_worker(stop)

        self.assertNotIn(reservation_key, redis_instance.keys)
        self.assertEqual(redis_instance.reservation_present_at_pop, [True])
        self.assertTrue(redis_instance.closed)


if __name__ == "__main__":
    unittest.main()
