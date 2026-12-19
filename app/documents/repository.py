"""Supabase REST and Storage adapter used by document use cases."""

from __future__ import annotations

from dataclasses import dataclass
import asyncio
from typing import Any
from urllib.parse import quote

import httpx

from app.core.config import settings


_shared_clients: dict[int, httpx.AsyncClient] = {}


def _shared_client() -> httpx.AsyncClient:
    loop_id = id(asyncio.get_running_loop())
    client = _shared_clients.get(loop_id)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(timeout=20, limits=httpx.Limits(max_connections=100, max_keepalive_connections=20))
        _shared_clients[loop_id] = client
    return client


async def close_repository_clients() -> None:
    clients = list(_shared_clients.values())
    _shared_clients.clear()
    for client in clients:
        await client.aclose()


class DocumentRepositoryError(RuntimeError):
    def __init__(self, message: str, *, status_code: int = 502, details: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.details = details


@dataclass(frozen=True)
class DocumentActor:
    auth_id: str
    id: str
    role: str
    is_allowed: bool
    name: str | None = None
    email: str | None = None
    roll_number: str | None = None
    school_code: str | None = None
    course_code: str | None = None

    @property
    def can_manage_documents(self) -> bool:
        return self.is_allowed and self.role in {"registrar", "admin"}


class SupabaseDocumentRepository:
    """Small async adapter; no route or domain rule depends on Supabase SDK types."""

    def __init__(self, *, base_url: str | None = None, service_key: str | None = None):
        self._use_shared_client = base_url is None and service_key is None
        self.database_url = settings.app_database_url
        self.use_postgres = settings.database_provider == "postgres" and bool(self.database_url)
        self.base_url = (base_url if base_url is not None else
                         (settings.supabase_url or settings.next_public_supabase_url or "")).rstrip("/")
        self.service_key = service_key if service_key is not None else settings.supabase_key
        if self.use_postgres:
            return
        if not self.base_url or not self.service_key:
            raise DocumentRepositoryError("Supabase service credentials are not configured", status_code=503)

    def _headers(self, *, prefer: str | None = None) -> dict[str, str]:
        headers = {
            "apikey": self.service_key,
            "Authorization": f"Bearer {self.service_key}",
            "Accept": "application/json",
        }
        if prefer:
            headers["Prefer"] = prefer
        return headers

    async def request(
        self,
        method: str,
        table: str,
        *,
        params: dict[str, str] | None = None,
        payload: Any = None,
        prefer: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[Any, httpx.Headers]:
        if self.use_postgres:
            return await self._postgres_request(method, table, params=params, payload=payload, prefer=prefer)
        url = f"{self.base_url}/rest/v1/{quote(table, safe='')}"
        merged_headers = self._headers(prefer=prefer)
        if headers:
            merged_headers.update(headers)
        try:
            if self._use_shared_client:
                response = await _shared_client().request(
                    method, url, params=params, json=payload, headers=merged_headers)
            else:
                async with httpx.AsyncClient(timeout=20) as client:
                    response = await client.request(method, url, params=params, json=payload,
                                                    headers=merged_headers)
        except httpx.HTTPError as error:
            raise DocumentRepositoryError("Supabase request failed") from error
        if response.is_error:
            body = response.json() if response.content else None
            message = body.get("message") if isinstance(body, dict) else None
            raise DocumentRepositoryError(
                str(message or "Supabase request rejected"),
                status_code=502 if response.status_code >= 500 else 400,
                details=body,
            )
        try:
            data = response.json() if response.content else None
        except ValueError:
            data = None
        return data, response.headers

    async def _postgres_request(self, method: str, table: str, *, params: dict[str, str] | None,
                                payload: Any, prefer: str | None) -> tuple[Any, httpx.Headers]:
        """Execute the small PostgREST subset used by backend routes on regular PostgreSQL."""
        import re
        import psycopg
        from psycopg import sql

        params = params or {}
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", table):
            raise DocumentRepositoryError("Invalid table name", status_code=400)
        fields_raw = params.get("select", "*")
        fields = [part.strip() for part in fields_raw.split(",")]
        if any(not re.fullmatch(r"\*|[a-z_][a-z0-9_]*", field) for field in fields):
            raise DocumentRepositoryError("Unsupported select expression for PostgreSQL mode", status_code=400)
        selected = sql.SQL(", ").join(sql.Identifier(field) if field != "*" else sql.SQL("*") for field in fields)
        where: list[Any] = []
        values: list[Any] = []
        for key, expression in params.items():
            if key in {"select", "order", "limit", "offset", "on_conflict"}:
                continue
            if not re.fullmatch(r"[a-z_][a-z0-9_]*", key):
                raise DocumentRepositoryError("Unsupported filter", status_code=400)
            operator, _, raw = expression.partition(".")
            column = sql.Identifier(key)
            if operator == "eq":
                where.append(sql.SQL("{} = %s").format(column)); values.append(raw)
            elif operator == "neq":
                where.append(sql.SQL("{} <> %s").format(column)); values.append(raw)
            elif operator in {"gt", "gte", "lt", "lte"}:
                op = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}[operator]
                where.append(sql.SQL("{} " + op + " %s").format(column)); values.append(raw)
            elif operator in {"like", "ilike"}:
                where.append(sql.SQL("{} " + ("LIKE" if operator == "like" else "ILIKE") + " %s").format(column)); values.append(raw)
            elif operator == "is" and raw in {"null", "true", "false"}:
                where.append(sql.SQL("{} IS " + {"null": "NULL", "true": "TRUE", "false": "FALSE"}[raw]).format(column))
            elif operator == "in" and raw.startswith("(") and raw.endswith(")"):
                items = [item.strip().strip('"') for item in raw[1:-1].split(",") if item.strip()]
                if items:
                    where.append(sql.SQL("{} IN ({})").format(column, sql.SQL(", ").join(sql.Placeholder() for _ in items)))
                    values.extend(items)
                else:
                    where.append(sql.SQL("FALSE"))
            else:
                raise DocumentRepositoryError(f"Unsupported filter operator: {operator}", status_code=400)
        where_sql = sql.SQL(" WHERE ").join([sql.SQL("")] + where) if where else sql.SQL("")
        if where:
            where_sql = sql.SQL(" WHERE ") + sql.SQL(" AND ").join(where)

        try:
            async with await psycopg.AsyncConnection.connect(self.database_url, connect_timeout=15) as conn:
                if method.upper() == "GET":
                    query = sql.SQL("SELECT {} FROM public.{}{}").format(selected, sql.Identifier(table), where_sql)
                    order = params.get("order")
                    if order:
                        parts = []
                        for term in order.split(","):
                            name, _, direction = term.partition(".")
                            if not re.fullmatch(r"[a-z_][a-z0-9_]*", name):
                                raise DocumentRepositoryError("Invalid order column", status_code=400)
                            parts.append(sql.SQL("{} {} ").format(sql.Identifier(name), sql.SQL("DESC" if direction.lower() == "desc" else "ASC")))
                        query += sql.SQL(" ORDER BY ") + sql.SQL(", ").join(parts)
                    if params.get("limit", "").isdigit():
                        query += sql.SQL(" LIMIT %s"); values.append(int(params["limit"]))
                    if params.get("offset", "").isdigit():
                        query += sql.SQL(" OFFSET %s"); values.append(int(params["offset"]))
                    cursor = await conn.execute(query, values)
                    rows = await cursor.fetchall()
                    columns = [desc.name for desc in cursor.description]
                    result = [dict(zip(columns, row)) for row in rows]
                elif method.upper() in {"POST", "PATCH"}:
                    rows_in = payload if isinstance(payload, list) else [payload or {}]
                    if not rows_in or any(not isinstance(row, dict) or not row for row in rows_in):
                        raise DocumentRepositoryError("A non-empty row object is required", status_code=400)
                    cols = list(rows_in[0])
                    if any(set(row) != set(cols) for row in rows_in):
                        raise DocumentRepositoryError("All inserted rows must have matching columns", status_code=400)
                    if any(not re.fullmatch(r"[a-z_][a-z0-9_]*", col) for col in cols):
                        raise DocumentRepositoryError("Invalid column name", status_code=400)
                    if method.upper() == "POST":
                        query = sql.SQL("INSERT INTO public.{} ({}) VALUES ({}) RETURNING {}").format(
                            sql.Identifier(table), sql.SQL(", ").join(map(sql.Identifier, cols)),
                            sql.SQL(", ").join(sql.Placeholder() for _ in cols), selected)
                        conflict_fields = [name.strip() for name in params.get("on_conflict", "").split(",") if name.strip()]
                        if conflict_fields:
                            if any(not re.fullmatch(r"[a-z_][a-z0-9_]*", name) for name in conflict_fields):
                                raise DocumentRepositoryError("Invalid conflict column", status_code=400)
                            action = "DO NOTHING" if "ignore-duplicates" in (prefer or "") else None
                            if action is None:
                                updates = [col for col in cols if col not in conflict_fields]
                                if updates:
                                    action = "DO UPDATE SET " + ", ".join(f'"{col}" = EXCLUDED."{col}"' for col in updates)
                                else:
                                    action = "DO NOTHING"
                            query += sql.SQL(" ON CONFLICT ({}) " + action).format(
                                sql.SQL(", ").join(map(sql.Identifier, conflict_fields)))
                        result = []
                        for row in rows_in:
                            cursor = await conn.execute(query, [row[col] for col in cols])
                            names = [desc.name for desc in cursor.description]
                            result.extend(dict(zip(names, value)) for value in await cursor.fetchall())
                    else:
                        setters = sql.SQL(", ").join(sql.SQL("{} = %s").format(sql.Identifier(col)) for col in cols)
                        query = sql.SQL("UPDATE public.{} SET {}{} RETURNING {}").format(sql.Identifier(table), setters, where_sql, selected)
                        cursor = await conn.execute(query, [rows_in[0][col] for col in cols] + values)
                        names = [desc.name for desc in cursor.description]
                        result = [dict(zip(names, value)) for value in await cursor.fetchall()]
                elif method.upper() == "DELETE":
                    query = sql.SQL("DELETE FROM public.{}{} RETURNING {}").format(sql.Identifier(table), where_sql, selected)
                    cursor = await conn.execute(query, values)
                    names = [desc.name for desc in cursor.description]
                    result = [dict(zip(names, value)) for value in await cursor.fetchall()]
                else:
                    raise DocumentRepositoryError(f"Unsupported database operation: {method}", status_code=405)
                await conn.commit()
                headers = httpx.Headers({"content-range": f"0-{max(0, len(result)-1)}/*"})
                return result, headers
        except DocumentRepositoryError:
            raise
        except Exception as error:
            raise DocumentRepositoryError("PostgreSQL query failed", status_code=502) from error

    async def current_actor(self, auth_id: str) -> DocumentActor:
        rows, _ = await self.request("GET", "users", params={
            "select": "id,auth_id,role,is_allowed,name,email,roll_number,school_code,course_code",
            "auth_id": f"eq.{auth_id}", "limit": "1",
        })
        if not rows:
            raise DocumentRepositoryError("User not found", status_code=404)
        row = rows[0]
        # Authorization must fail closed for NULL/missing approval flags.
        return DocumentActor(auth_id=auth_id, id=str(row["id"]), role=str(row.get("role") or ""),
                             is_allowed=row.get("is_allowed") is True,
                             name=row.get("name"), email=row.get("email"),
                             roll_number=row.get("roll_number"),
                             school_code=row.get("school_code"), course_code=row.get("course_code"))

    async def upload_object(self, path: str, contents: bytes, content_type: str) -> None:
        url = f"{self.base_url}/storage/v1/object/documents/{quote(path, safe='/')}"
        headers = self._headers()
        headers.update({"Content-Type": content_type or "application/octet-stream", "x-upsert": "false"})
        try:
            async with httpx.AsyncClient(timeout=60) as client:
                response = await client.post(url, content=contents, headers=headers)
        except httpx.HTTPError as error:
            raise DocumentRepositoryError("Supabase Storage upload failed") from error
        if response.is_error:
            body = response.json() if response.content else None
            message = body.get("message") if isinstance(body, dict) else None
            raise DocumentRepositoryError(str(message or "Supabase Storage upload failed"), status_code=502)

    async def delete_object(self, path: str) -> None:
        url = f"{self.base_url}/storage/v1/object/documents"
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                response = await client.request(
                    "DELETE",
                    url,
                    json={"prefixes": [path]},
                    headers=self._headers(),
                )
        except httpx.HTTPError as error:
            raise DocumentRepositoryError("Supabase Storage delete failed") from error
        if response.is_error:
            raise DocumentRepositoryError("Supabase Storage delete failed", status_code=502)

    async def download_object(self, path: str) -> bytes:
        url = f"{self.base_url}/storage/v1/object/documents/{quote(path, safe='/')}"
        try:
            async with httpx.AsyncClient(timeout=90) as client:
                response = await client.get(url, headers=self._headers())
        except httpx.HTTPError as error:
            raise DocumentRepositoryError("Supabase Storage download failed") from error
        if response.is_error:
            raise DocumentRepositoryError("Supabase Storage download failed", status_code=502)
        return response.content

    async def update_processing_status(self, document_id: str, status: str) -> None:
        await self.request("PATCH", "file_job", params={"id": f"eq.{document_id}"},
                           payload={"status": status}, prefer="return=minimal")

    async def signed_download_url(self, path: str, expires_in: int = 300,
                                  filename: str | None = None) -> str:
        url = f"{self.base_url}/storage/v1/object/sign/documents/{quote(path, safe='/')}"
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                response = await client.post(url, json={"expiresIn": expires_in}, headers=self._headers())
        except httpx.HTTPError as error:
            raise DocumentRepositoryError("Supabase Storage signing failed") from error
        if response.is_error:
            raise DocumentRepositoryError("Supabase Storage signing failed", status_code=502)
        signed_path = response.json().get("signedURL")
        if not signed_path:
            raise DocumentRepositoryError("Supabase Storage returned no signed URL")
        signed_url = signed_path if signed_path.startswith("http") else f"{self.base_url}/storage/v1{signed_path}"
        if filename:
            signed_url = str(httpx.URL(signed_url).copy_add_param("download", filename))
        return signed_url
