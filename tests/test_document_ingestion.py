"""Unit coverage for deterministic, provider-independent document utilities."""

import unittest

from app.documents.ingestion import LocalDocumentTextExtractor, split_text


class DocumentChunkingTests(unittest.TestCase):
    def test_empty_text_produces_no_chunks(self):
        self.assertEqual(split_text("  \n "), [])

    def test_chunks_respect_configured_limit_and_preserve_text(self):
        source = "Alpha sentence. " * 300
        chunks = split_text(source, max_chars=200, overlap_chars=20)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 200 for chunk in chunks))
        self.assertTrue(all(chunk.strip() for chunk in chunks))
        self.assertEqual(chunks[0][:40], source[:40])

    def test_plain_text_extraction_is_independent_of_external_services(self):
        extracted = LocalDocumentTextExtractor().extract("sample.txt", b"hello\nworld")
        self.assertEqual(extracted, [("hello\nworld", None)])

    def test_json_extraction_formats_valid_json(self):
        extracted = LocalDocumentTextExtractor().extract("sample.json", b'{"name":"KChat"}')
        self.assertEqual(extracted, [('{\n  "name": "KChat"\n}', None)])


if __name__ == "__main__":
    unittest.main()
