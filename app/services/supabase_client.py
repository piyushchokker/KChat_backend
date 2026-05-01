import os
from supabase import create_client, Client
from dotenv import load_dotenv

# Load environment variables from .env
load_dotenv(dotenv_path=os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), ".env"), override=False)


class Document:
    def __init__(self, **kwargs):
        for key, value in kwargs.items():
            setattr(self, key, value)

    def __repr__(self):
        return f"<Document {self.__dict__}>"


class SupabaseClient:
    def __init__(self):
        SUPABASE_URL = os.getenv("SUPABASE_URL")
        SUPABASE_KEY = os.getenv("SUPABASE_KEY")

        if not SUPABASE_URL or not SUPABASE_KEY:
            raise ValueError("Supabase URL or Key not set in environment variables.")

        self.client: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

    # -------------------------
    # INTERNAL RESPONSE HANDLER
    # -------------------------
    def _handle_response(self, response):
        # postgrest-py/supabase-py newer versions return APIResponse without
        # an `error` attribute and raise exceptions on request failures.
        if response is None:
            return []

        error = getattr(response, "error", None)
        if error is not None:
            message = getattr(error, "message", str(error))
            raise Exception(f"Supabase error: {message}")

        data = getattr(response, "data", None)
        if data is None:
            return []

        return data

    # -------------------------
    # READ ALL
    # -------------------------
    def fetch_all(self, table: str, order_by: str = None, desc: bool = True):
        query = self.client.table(table).select("*")

        if order_by:
            query = query.order(order_by, desc=desc)

        response = query.execute()
        return self._handle_response(response)

    # -------------------------
    # UPDATE
    # -------------------------
    def update(self, table: str, match_column: str, match_value, update_data: dict):
        response = (
            self.client.table(table)
            .update(update_data)
            .eq(match_column, match_value)
            .execute()
        )
        return self._handle_response(response)

    # -------------------------
    # DOMAIN HELPERS
    # -------------------------
    def fetch_all_documents(self):
        data = self.fetch_all("documents", order_by="created_at", desc=True)
        return [Document(**doc) for doc in data]

    def update_document_status(self, document_id: str, status: str):
        return self.update(
            table="file_job",
            match_column="id",
            match_value=document_id,
            update_data={"status": status}
        )