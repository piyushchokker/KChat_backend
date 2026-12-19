"""Document endpoint validation and authorization value tests."""

import unittest
import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from pydantic import ValidationError

from app.documents.api import (
    DocumentActor,
    UploadMetadata,
    _validate_file_signature,
    _repository,
    router as documents_router,
)
from app.services.auth_service import verify_supabase_user


class DocumentUploadValidationTests(unittest.TestCase):
    def test_valid_dates_and_no_expiry_are_accepted(self):
        data = {
            "title": "Academic policy", "documentType": "policy",
            "issuingAuthority": "Registrar", "effectiveFrom": "2026-01-01",
            "effectiveTill": "2026-12-31",
        }
        self.assertEqual(UploadMetadata.model_validate(data).effectiveTill, "2026-12-31")
        data.update(effectiveFrom="NOEXPIRY", effectiveTill="NOEXPIRY")
        self.assertEqual(UploadMetadata.model_validate(data).effectiveFrom, "NOEXPIRY")

    def test_invalid_date_order_and_partial_no_expiry_are_rejected(self):
        data = {
            "title": "Academic policy", "documentType": "policy",
            "issuingAuthority": "Registrar", "effectiveFrom": "2026-12-31",
            "effectiveTill": "2026-01-01",
        }
        with self.assertRaises(ValidationError):
            UploadMetadata.model_validate(data)
        data.update(effectiveFrom="NOEXPIRY", effectiveTill="2026-01-01")
        with self.assertRaises(ValidationError):
            UploadMetadata.model_validate(data)

    def test_magic_byte_checks_reject_mislabelled_binary(self):
        self.assertTrue(_validate_file_signature(".pdf", b"%PDF-1.7"))
        self.assertFalse(_validate_file_signature(".pdf", b"not a pdf"))
        self.assertFalse(_validate_file_signature(".txt", b"text\x00binary"))

    def test_only_enabled_registrar_and_admin_can_manage_documents(self):
        self.assertTrue(DocumentActor("a", "u", "registrar", True).can_manage_documents)
        self.assertTrue(DocumentActor("a", "u", "admin", True).can_manage_documents)
        self.assertFalse(DocumentActor("a", "u", "student", True).can_manage_documents)
        self.assertFalse(DocumentActor("a", "u", "admin", False).can_manage_documents)


class DocumentRouteTests(unittest.TestCase):
    def test_download_route_is_not_shadowed_by_document_id_route(self):
        class FakeRepository:
            async def current_actor(self, auth_id):
                return DocumentActor(auth_id, "app-user", "student", True)

            async def request(self, method, table, **kwargs):
                return ([{"id": "doc-1", "storage_path": "school/doc.pdf"}], httpx.Headers())

            async def signed_download_url(self, path, filename=None):
                return "https://storage.example/signed/document"

        app = FastAPI()
        app.include_router(documents_router, prefix="/api")
        app.dependency_overrides[verify_supabase_user] = lambda: {"sub": "auth-user"}
        app.dependency_overrides[_repository] = FakeRepository

        # TestClient follows redirects unless disabled; the 307 proves the static
        # download route matched instead of `/documents/{document_id}`.
        with TestClient(app, follow_redirects=False) as client:
            response = client.get(
                "/api/documents/download",
                params={"path": "school/doc.pdf"},
            )
        self.assertEqual(response.status_code, 307)
        self.assertEqual(response.headers["location"], "https://storage.example/signed/document")


if __name__ == "__main__":
    unittest.main()
