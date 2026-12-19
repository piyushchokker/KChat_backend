"""Authorization and payload validation for admin-managed metadata options."""

import unittest

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.documents.api import _repository, router as documents_router
from app.documents.repository import DocumentActor
from app.services.auth_service import verify_supabase_user


class FakeMetadataRepository:
    def __init__(self, role):
        self.role = role
        self.calls = []

    async def current_actor(self, auth_id):
        return DocumentActor(auth_id, "app-user", self.role, True)

    async def request(self, method, table, **kwargs):
        self.calls.append((method, table, kwargs))
        rows = {
            "document_types": [{"code": "policy", "name": "Policy"}],
            "schools": [{"code": "soet", "name": "Engineering"}],
            "courses": [{"school_code": "soet", "code": "btech", "name": "B.Tech",
                         "academic_level": "UG", "max_semesters": 8}],
        }.get(table, [])
        return rows, httpx.Headers()


def make_client(repository):
    app = FastAPI()
    app.include_router(documents_router, prefix="/api")
    app.dependency_overrides[verify_supabase_user] = lambda: {"sub": "auth-user"}
    app.dependency_overrides[_repository] = lambda: repository
    return TestClient(app)


class AdminMetadataApiTests(unittest.TestCase):
    def test_metadata_read_is_admin_only_and_disables_caching(self):
        registrar_repo = FakeMetadataRepository("registrar")
        with make_client(registrar_repo) as client:
            denied = client.get("/api/admin/metadata-options")
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(registrar_repo.calls, [])

        admin_repo = FakeMetadataRepository("admin")
        with make_client(admin_repo) as client:
            response = client.get("/api/admin/metadata-options")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.json()["options"]["documentTypes"],
                         [{"key": "policy", "label": "Policy"}])

    def test_metadata_replacement_rejects_duplicate_codes(self):
        repository = FakeMetadataRepository("admin")
        invalid_payload = {
            "documentTypes": [
                {"key": "policy", "label": "Policy"},
                {"key": "policy", "label": "Duplicate"},
            ],
            "schools": [],
            "courses": [],
        }
        with make_client(repository) as client:
            response = client.put("/api/admin/metadata-options", json=invalid_payload)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(repository.calls, [])

    def test_metadata_replacement_rejects_course_with_unknown_school(self):
        repository = FakeMetadataRepository("admin")
        invalid_payload = {
            "documentTypes": [],
            "schools": [{"key": "soet", "label": "Engineering"}],
            "courses": [{"schoolKey": "unknown", "key": "btech", "label": "B.Tech",
                         "level": "UG", "maxSemesters": 8}],
        }
        with make_client(repository) as client:
            response = client.put("/api/admin/metadata-options", json=invalid_payload)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(repository.calls, [])


if __name__ == "__main__":
    unittest.main()
