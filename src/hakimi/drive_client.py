"""Single-folder Drive writer: explicit SA or minimal-scope personal OAuth, never ADC."""

import asyncio
import hashlib
import json
import re
import time
import uuid
from datetime import date
from typing import Any

import httpx

from .config import Settings
from .gcp_auth import TOKEN_URI as TOKEN_URI
from .gcp_auth import GcpServiceAccountTokenCache, load_service_account_file
from .security import Rejected

SCOPE = "https://www.googleapis.com/auth/drive.file"
API = "https://www.googleapis.com/drive/v3/files"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
FILE_FIELDS = "id,name,parents,mimeType,trashed,appProperties"
VERSIONED_FILE_FIELDS = FILE_FIELDS + ",md5Checksum,version,headRevisionId"
MAX_DIARY_UPLOAD_BYTES = 4_500_000
MAX_AUTOMATION_JSON_BYTES = 262144
_AUTOMATION_FILENAME_RE = re.compile(r"^automation-[a-z0-9-]{1,40}\.json\Z")
_AUTOMATION_SLOT_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}\Z")


def _normalize_v3_meta(meta: dict[str, Any]) -> tuple[str, str, str]:
    md5 = ("" if meta.get("md5Checksum") is None else str(meta.get("md5Checksum"))).strip().lower()
    ver = ("" if meta.get("version") is None else str(meta.get("version"))).strip()
    rev = ("" if meta.get("headRevisionId") is None else str(meta.get("headRevisionId"))).strip()
    return md5, ver, rev


def _synthesize_v3_etag(meta: dict[str, Any]) -> str:
    md5, ver, rev = _normalize_v3_meta(meta)
    md5_ok = bool(re.fullmatch(r"[a-f0-9]{32}", md5))
    ver_ok = bool(re.fullmatch(r"[0-9]{1,20}", ver))
    rev_ok = bool(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", rev))
    if not md5_ok or (ver and not ver_ok) or (rev and not rev_ok) or not (ver_ok or rev_ok):
        raise Rejected("drive_etag_required")
    return f"v3:{ver}:{rev}:{md5}"


class DriveAuth:
    scope = SCOPE

    def __init__(self, settings: Settings, client: httpx.AsyncClient):
        self.s, self.http = settings, client
        self.credentials = None
        self.token = ""
        self.expires = 0.0
        self._token_cache = GcpServiceAccountTokenCache()
        self.token_lock = self._token_cache._async_lock

    def _load_credentials(self):
        return load_service_account_file(
            self.s.gdrive_service_account_file,
            scopes=[self.scope],
            error_code="drive_credentials_invalid",
        )

    async def _access_token(self) -> str:
        async with self.token_lock:
            if self.token and time.monotonic() < self.expires:
                return self.token
            if self.credentials is None:
                self.credentials = await asyncio.to_thread(self._load_credentials)
            self.token, self.expires = await self._token_cache.mint_and_exchange_unlocked(
                self.http,
                scope=self.scope,
                credentials=self.credentials,
                cache_key=(self.scope, self.credentials.service_account_email),
                credentials_error_code="drive_credentials_invalid",
                token_error_code="drive_token_failed",
            )
            return self.token


class FolderDrive(DriveAuth):
    def __init__(self, settings: Settings, client: httpx.AsyncClient, marker: str):
        super().__init__(settings, client)
        self.folder = settings.gdrive_roaming_folder_id
        if not re.fullmatch(r"[A-Za-z0-9_-]{10,128}", self.folder) or self.folder == "root":
            raise Rejected("drive_folder_required")
        self.marker = marker
        self.oauth = None
        if settings.gdrive_auth_mode == "oauth":
            from .drive_oauth import OAuthDriveAuth

            self.oauth = OAuthDriveAuth(settings.gdrive_oauth_credentials_file, self.folder, client)

    async def _access_token(self) -> str:
        if self.oauth is not None:
            return await self.oauth.access_token()
        return await super()._access_token()

    async def _json(self, method: str, url: str, **kwargs) -> tuple[dict, str | None]:
        headers = {
            "Authorization": "Bearer " + await self._access_token(),
            **kwargs.pop("headers", {}),
        }
        async with self.http.stream(
            method, url, headers=headers, follow_redirects=False, **kwargs
        ) as response:
            if response.status_code == 412:
                raise Rejected("drive_etag_conflict")
            if response.status_code not in {200, 201}:
                raise Rejected("drive_request_failed")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > 65536:
                    raise Rejected("drive_response_too_large")
            value = json.loads(body)
            if not isinstance(value, dict):
                raise Rejected("drive_invalid_response")
            return value, response.headers.get("etag")

    def validate_owned_file(self, item, filename, mime_type, prop, marker) -> str:
        if not isinstance(item, dict):
            raise Rejected("drive_file_outside_scope")
        file_id = item.get("id", "")
        if (
            not isinstance(file_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", file_id)
            or item.get("parents") != [self.folder]
            or item.get("trashed", False)
            or item.get("name") != filename
            or item.get("mimeType") != mime_type
            or not isinstance(item.get("appProperties"), dict)
            or item["appProperties"].get(prop) != marker
        ):
            raise Rejected("drive_file_outside_scope")
        return file_id

    async def validate_folder(self):
        # The only unconditionally fetched object is the configured folder itself.
        folder, _ = await self._json(
            "GET",
            API + "/" + self.folder,
            params={
                "fields": "id,mimeType,trashed,driveId,appProperties,capabilities(canAddChildren)",
                "supportsAllDrives": "true",
            },
        )
        if (
            folder.get("id") != self.folder
            or folder.get("mimeType") != "application/vnd.google-apps.folder"
            or folder.get("trashed", False)
            or not folder.get("capabilities", {}).get("canAddChildren")
        ):
            raise Rejected("drive_folder_unavailable")
        if self.oauth is None and not folder.get("driveId"):
            # Service Accounts cannot own new My Drive files: do not fall back to personal OAuth.
            raise Rejected("drive_shared_folder_required")
        if self.oauth is not None and (
            self.oauth.info is None
            or folder.get("appProperties", {}).get("hakimi_roaming_folder")
            != self.oauth.info["folder_marker"]
        ):
            raise Rejected("drive_oauth_folder_mismatch")

    async def sync_day(self, day: str, markdown: str) -> str:
        if (
            date.fromisoformat(day).isoformat() != day
            or len(markdown.encode()) > MAX_DIARY_UPLOAD_BYTES
        ):
            raise Rejected("drive_invalid_diary")
        return await self.upsert(
            day + ".md", markdown.encode(), "text/markdown", "hakimi_roaming", self.marker
        )

    async def upsert(
        self, filename: str, content: bytes, mime_type: str, prop: str, marker: str
    ) -> str:
        """Write a single application-owned file in the configured folder."""
        if not re.fullmatch(r"[^\W_][\w.-]{0,159}", filename) or not all(
            re.fullmatch(r"[A-Za-z0-9_-]{1,128}", v) for v in (prop, marker)
        ):
            raise Rejected("drive_invalid_identity")
        query = f"'{self.folder}' in parents and trashed = false and name = '{filename}'"
        if prop != "hakimi_roaming":
            query += f" and appProperties has {{ key='{prop}' and value='{marker}' }}"
        await self.validate_folder()
        listing, _ = await self._json(
            "GET",
            API,
            params={
                "q": query,
                "fields": f"nextPageToken,incompleteSearch,files({FILE_FIELDS})",
                "pageSize": "2",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
                # Supports both My Drive and a shared subfolder granted to a non-member.
                "corpora": "user",
            },
        )
        files = listing.get("files")
        if (
            not isinstance(files, list)
            or listing.get("nextPageToken")
            or listing.get("incompleteSearch")
        ):
            raise Rejected("drive_ambiguous_file")
        return await self.write_listed(filename, content, mime_type, prop, marker, files)

    async def write_listed(self, filename, content, mime_type, prop, marker, files):
        """Complete a scoped upsert from the exact-name matches in a validated folder listing."""
        if len(files) > 1:
            raise Rejected("drive_ambiguous_file")
        content_type = mime_type + ("; charset=UTF-8" if mime_type.startswith("text/") else "")
        if files:
            file_id = self.validate_owned_file(files[0], filename, mime_type, prop, marker)
            # Only IDs returned by the folder-constrained listing may be read or updated.
            current, etag = await self._json(
                "GET",
                API + "/" + file_id,
                params={"fields": FILE_FIELDS, "supportsAllDrives": "true"},
            )
            if self.validate_owned_file(current, filename, mime_type, prop, marker) != file_id:
                raise Rejected("drive_file_outside_scope")
            etag = etag.strip() if isinstance(etag, str) else ""
            result, _ = await self._json(
                "PATCH",
                UPLOAD + "/" + file_id,
                params={"uploadType": "media", "supportsAllDrives": "true", "fields": FILE_FIELDS},
                headers={
                    "Content-Type": content_type,
                    **({"If-Match": etag} if etag else {}),
                },
                content=content,
            )
        else:
            metadata = {
                "name": filename,
                "mimeType": mime_type,
                "parents": [self.folder],
                "appProperties": {prop: marker},
            }
            boundary = "hakimi_" + uuid.uuid4().hex
            body = (
                (
                    f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
                    + json.dumps(metadata)
                    + f"\r\n--{boundary}\r\nContent-Type: {content_type}\r\n\r\n"
                ).encode()
                + content
                + f"\r\n--{boundary}--\r\n".encode()
            )
            result, _ = await self._json(
                "POST",
                UPLOAD,
                params={
                    "uploadType": "multipart",
                    "supportsAllDrives": "true",
                    "fields": FILE_FIELDS,
                },
                headers={"Content-Type": "multipart/related; boundary=" + boundary},
                content=body,
            )
        result_id = self.validate_owned_file(result, filename, mime_type, prop, marker)
        if files and result_id != file_id:
            raise Rejected("drive_file_outside_scope")
        return result_id

    def _memory_identity(self, scope):
        if not re.fullmatch(r"[a-f0-9]{64}", scope):
            raise Rejected("drive_memory_scope_invalid")
        return "group-memory-" + scope[:24] + ".md"

    def _validate_memory_file(self, item, scope):
        file_id = item.get("id", "")
        if (
            not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", file_id)
            or item.get("parents") != [self.folder]
            or item.get("trashed", False)
            or item.get("name") != self._memory_identity(scope)
            or item.get("mimeType") != "text/markdown"
            or item.get("appProperties", {}).get("hakimi_group_memory") != self.marker
            or item.get("appProperties", {}).get("hakimi_group_scope") != scope
        ):
            raise Rejected("drive_file_outside_scope")
        return file_id

    async def memory_head(self, scope):
        filename = self._memory_identity(scope)
        await self.validate_folder()
        # All discovery is explicitly parent AND dedicated-property constrained.
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", self.marker):
            raise Rejected("drive_memory_marker_invalid")
        listing, _ = await self._json(
            "GET",
            API,
            params={
                "q": f"'{self.folder}' in parents and trashed = false and name = '{filename}' "
                f"and appProperties has {{ key='hakimi_group_memory' and value='{self.marker}' }} "
                f"and appProperties has {{ key='hakimi_group_scope' and value='{scope}' }}",
                "fields": f"nextPageToken,incompleteSearch,files({FILE_FIELDS})",
                "pageSize": "2",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
                "corpora": "user",
            },
        )
        files = listing.get("files")
        if (
            not isinstance(files, list)
            or len(files) > 1
            or listing.get("nextPageToken")
            or listing.get("incompleteSearch")
        ):
            raise Rejected("drive_ambiguous_file")
        if not files:
            return None
        ident = self._validate_memory_file(files[0], scope)
        meta, etag = await self._json(
            "GET",
            API + "/" + ident,
            params={
                "fields": FILE_FIELDS + ",md5Checksum,size,version,headRevisionId",
                "supportsAllDrives": "true",
            },
        )
        self._validate_memory_file(meta, scope)
        etag = etag.strip() if isinstance(etag, str) else ""
        if not etag:
            etag = _synthesize_v3_etag(meta)
        return {
            "id": ident,
            "etag": etag,
            "md5": meta.get("md5Checksum"),
            "size": meta.get("size"),
        }

    async def read_memory(self, scope, head):
        # Revalidate against a fresh constrained listing, never accept an arbitrary file ID.
        fresh = await self.memory_head(scope)
        if not fresh or fresh["id"] != head["id"] or fresh["etag"] != head["etag"]:
            raise Rejected("drive_etag_conflict")
        try:
            if int(fresh.get("size") or 0) > 262144:
                raise Rejected("drive_memory_too_large")
        except (TypeError, ValueError):
            raise Rejected("drive_invalid_response") from None
        is_v3_etag = str(head["etag"]).startswith("v3:")
        headers = {"Authorization": "Bearer " + await self._access_token()}
        if not is_v3_etag:
            headers["If-Match"] = head["etag"]
        async with self.http.stream(
            "GET",
            API + "/" + head["id"],
            headers=headers,
            params={"alt": "media", "supportsAllDrives": "true"},
            follow_redirects=False,
        ) as response:
            if response.status_code != 200:
                raise Rejected("drive_memory_download_failed")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > 262144:
                    raise Rejected("drive_memory_too_large")
            if is_v3_etag and fresh.get("md5"):
                actual_md5 = hashlib.md5(data, usedforsecurity=False).hexdigest().lower()
                if actual_md5 != str(fresh["md5"]).strip().lower():
                    raise Rejected("drive_etag_conflict")
            try:
                return data.decode("utf-8")
            except UnicodeDecodeError:
                raise Rejected("drive_memory_not_text") from None

    async def write_memory(self, scope, markdown, head):
        filename = self._memory_identity(scope)
        if len(markdown.encode()) > 262144:
            raise Rejected("drive_memory_too_large")
        fresh = await self.memory_head(scope)
        if (fresh is None) != (head is None) or (
            fresh and (fresh["id"], fresh["etag"]) != (head["id"], head["etag"])
        ):
            raise Rejected("drive_etag_conflict")
        if head:
            headers = {"Content-Type": "text/markdown; charset=UTF-8"}
            if not str(head["etag"]).startswith("v3:"):
                headers["If-Match"] = head["etag"]
            result, _ = await self._json(
                "PATCH",
                UPLOAD + "/" + head["id"],
                params={"uploadType": "media", "supportsAllDrives": "true", "fields": FILE_FIELDS},
                headers=headers,
                content=markdown.encode(),
            )
        else:
            meta = {
                "name": filename,
                "parents": [self.folder],
                "mimeType": "text/markdown",
                "appProperties": {"hakimi_group_memory": self.marker, "hakimi_group_scope": scope},
            }
            boundary = "hakimi_" + uuid.uuid4().hex
            data = (
                f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
                + json.dumps(meta)
                + f"\r\n--{boundary}\r\nContent-Type: text/markdown; charset=UTF-8\r\n\r\n"
                + markdown
                + f"\r\n--{boundary}--\r\n"
            ).encode()
            result, _ = await self._json(
                "POST",
                UPLOAD,
                params={
                    "uploadType": "multipart",
                    "supportsAllDrives": "true",
                    "fields": FILE_FIELDS,
                },
                headers={"Content-Type": "multipart/related; boundary=" + boundary},
                content=data,
            )
        return self._validate_memory_file(result, scope)

    def _validate_automation_identity(self, slot: str, filename: str) -> tuple[str, str]:
        if (
            not isinstance(slot, str)
            or not _AUTOMATION_SLOT_RE.fullmatch(slot)
            or not isinstance(filename, str)
            or not _AUTOMATION_FILENAME_RE.fullmatch(filename)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", self.marker)
        ):
            raise Rejected("drive_invalid_identity")
        return slot, filename

    def _validate_automation_file(self, item: Any, slot: str, filename: str) -> str:
        if not isinstance(item, dict):
            raise Rejected("drive_file_outside_scope")
        file_id = item.get("id", "")
        props = item.get("appProperties")
        if (
            not isinstance(file_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", file_id)
            or item.get("parents") != [self.folder]
            or item.get("trashed", False)
            or item.get("name") != filename
            or item.get("mimeType") != "application/json"
            or not isinstance(props, dict)
            or props.get("hakimi_automation_bridge") != self.marker
            or props.get("hakimi_automation_slot") != slot
        ):
            raise Rejected("drive_file_outside_scope")
        return file_id

    async def automation_head(self, slot: str, filename: str) -> dict[str, Any] | None:
        self._validate_automation_identity(slot, filename)
        await self.validate_folder()
        listing, _ = await self._json(
            "GET",
            API,
            params={
                "q": (
                    f"'{self.folder}' in parents and trashed = false and name = '{filename}' "
                    f"and appProperties has {{ key='hakimi_automation_bridge' "
                    f"and value='{self.marker}' }} "
                    f"and appProperties has {{ key='hakimi_automation_slot' and value='{slot}' }}"
                ),
                "fields": f"nextPageToken,incompleteSearch,files({FILE_FIELDS})",
                "pageSize": "2",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
                "corpora": "user",
            },
        )
        files = listing.get("files")
        if (
            not isinstance(files, list)
            or len(files) > 1
            or listing.get("nextPageToken")
            or listing.get("incompleteSearch")
        ):
            raise Rejected("drive_ambiguous_file")
        if not files:
            return None
        ident = self._validate_automation_file(files[0], slot, filename)
        meta, etag = await self._json(
            "GET",
            API + "/" + ident,
            params={
                "fields": FILE_FIELDS + ",md5Checksum,size,version,headRevisionId",
                "supportsAllDrives": "true",
            },
        )
        if self._validate_automation_file(meta, slot, filename) != ident:
            raise Rejected("drive_file_outside_scope")
        etag = etag.strip() if isinstance(etag, str) else ""
        if not etag:
            etag = _synthesize_v3_etag(meta)
        return {
            "id": ident,
            "etag": etag,
            "md5": meta.get("md5Checksum"),
            "size": meta.get("size"),
        }

    async def read_automation_json(self, slot: str, filename: str, head: dict[str, Any]) -> bytes:
        self._validate_automation_identity(slot, filename)
        if (
            not isinstance(head, dict)
            or not isinstance(head.get("id"), str)
            or not isinstance(head.get("etag"), str)
            or not head["etag"].strip()
        ):
            raise Rejected("drive_etag_conflict")
        # Always revalidate against a fresh constrained listing; never fetch arbitrary file IDs.
        fresh = await self.automation_head(slot, filename)
        if not fresh or fresh["id"] != head["id"] or fresh["etag"] != head["etag"]:
            raise Rejected("drive_etag_conflict")
        try:
            if int(fresh.get("size") or 0) > MAX_AUTOMATION_JSON_BYTES:
                raise Rejected("drive_response_too_large")
        except (TypeError, ValueError):
            raise Rejected("drive_invalid_response") from None
        is_v3_etag = str(head["etag"]).startswith("v3:")
        headers = {"Authorization": "Bearer " + await self._access_token()}
        if not is_v3_etag:
            headers["If-Match"] = head["etag"]
        async with self.http.stream(
            "GET",
            API + "/" + head["id"],
            headers=headers,
            params={"alt": "media", "supportsAllDrives": "true"},
            follow_redirects=False,
        ) as response:
            if response.status_code == 412:
                raise Rejected("drive_etag_conflict")
            if response.status_code != 200:
                raise Rejected("drive_request_failed")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > MAX_AUTOMATION_JSON_BYTES:
                    raise Rejected("drive_response_too_large")
            expected_md5 = str(fresh.get("md5") or "").strip().lower()
            if is_v3_etag or re.fullmatch(r"[a-f0-9]{32}", expected_md5):
                actual_md5 = hashlib.md5(data, usedforsecurity=False).hexdigest().lower()
                if not expected_md5 or actual_md5 != expected_md5:
                    raise Rejected("drive_etag_conflict")
            raw_bytes = bytes(data)
            try:
                raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                raise Rejected("drive_invalid_response") from None
            return raw_bytes

    async def write_automation_json(
        self, slot: str, filename: str, data: bytes, head: dict[str, Any] | None
    ) -> str:
        self._validate_automation_identity(slot, filename)
        if not isinstance(data, (bytes, bytearray)):
            raise Rejected("drive_invalid_response")
        payload_bytes = bytes(data)
        if len(payload_bytes) > MAX_AUTOMATION_JSON_BYTES:
            raise Rejected("drive_response_too_large")
        fresh = await self.automation_head(slot, filename)
        if (fresh is None) != (head is None) or (
            fresh is not None
            and (
                not isinstance(head, dict)
                or (fresh["id"], fresh["etag"]) != (head.get("id"), head.get("etag"))
            )
        ):
            raise Rejected("drive_etag_conflict")
        if head is not None:
            headers = {"Content-Type": "application/json; charset=UTF-8"}
            if not str(head["etag"]).startswith("v3:"):
                headers["If-Match"] = head["etag"]
            result, _ = await self._json(
                "PATCH",
                UPLOAD + "/" + head["id"],
                params={"uploadType": "media", "supportsAllDrives": "true", "fields": FILE_FIELDS},
                headers=headers,
                content=payload_bytes,
            )
            result_id = self._validate_automation_file(result, slot, filename)
            if result_id != head["id"]:
                raise Rejected("drive_file_outside_scope")
            return result_id
        meta = {
            "name": filename,
            "parents": [self.folder],
            "mimeType": "application/json",
            "appProperties": {
                "hakimi_automation_bridge": self.marker,
                "hakimi_automation_slot": slot,
            },
        }
        boundary = "hakimi_" + uuid.uuid4().hex
        body = (
            (
                f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
                + json.dumps(meta)
                + f"\r\n--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
            ).encode()
            + payload_bytes
            + f"\r\n--{boundary}--\r\n".encode()
        )
        result, _ = await self._json(
            "POST",
            UPLOAD,
            params={
                "uploadType": "multipart",
                "supportsAllDrives": "true",
                "fields": FILE_FIELDS,
            },
            headers={"Content-Type": "multipart/related; boundary=" + boundary},
            content=body,
        )
        return self._validate_automation_file(result, slot, filename)

    async def delete_owned_file(
        self,
        file_id: str,
        filename: str,
        mime_type: str,
        prop: str,
        marker: str,
        *,
        expected: dict[str, Any] | None = None,
    ) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", file_id):
            raise Rejected("drive_file_outside_scope")
        current, etag = await self._json(
            "GET",
            f"{API}/{file_id}",
            params={"fields": VERSIONED_FILE_FIELDS, "supportsAllDrives": "true"},
        )
        if self.validate_owned_file(current, filename, mime_type, prop, marker) != file_id:
            raise Rejected("drive_file_outside_scope")
        etag = etag.strip() if isinstance(etag, str) else ""
        if not etag:
            _synthesize_v3_etag(current)
            if expected is not None:
                exp_md5, exp_ver, exp_rev = _normalize_v3_meta(expected)
                cur_md5, cur_ver, cur_rev = _normalize_v3_meta(current)
                if (
                    (exp_md5 and exp_md5 != cur_md5)
                    or (exp_ver and exp_ver != cur_ver)
                    or (exp_rev and exp_rev != cur_rev)
                ):
                    raise Rejected("drive_etag_conflict")
        elif expected is not None:
            exp_md5, exp_ver, exp_rev = _normalize_v3_meta(expected)
            cur_md5, cur_ver, cur_rev = _normalize_v3_meta(current)
            if (
                (exp_md5 and cur_md5 and exp_md5 != cur_md5)
                or (exp_ver and cur_ver and exp_ver != cur_ver)
                or (exp_rev and cur_rev and exp_rev != cur_rev)
            ):
                raise Rejected("drive_etag_conflict")
        token = await self._access_token()
        headers = {"Authorization": f"Bearer {token}"}
        if etag:
            headers["If-Match"] = etag
        async with self.http.stream(
            "DELETE",
            f"{API}/{file_id}",
            headers=headers,
            params={"supportsAllDrives": "true"},
            follow_redirects=False,
        ) as response:
            if response.status_code == 412:
                raise Rejected("drive_etag_conflict")
            if response.status_code not in {200, 204, 404}:
                raise Rejected("drive_request_failed")


class BackupCollection:
    """Date-keyed, encrypted snapshots in one folder and namespace."""

    property_name = "hakimi_db_backup"
    names = re.compile(r"^db-backup-(\d{4}-\d{2}-\d{2})\.sqlite3\.gz\.enc$")

    def __init__(self, drive: FolderDrive, marker: str):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", marker):
            raise Rejected("drive_backup_marker_invalid")
        self._drive, self.marker = drive, marker

    async def _delete(
        self, file_id: str, filename: str, expected: dict[str, Any] | None = None
    ) -> None:
        if not self.names.fullmatch(filename):
            raise Rejected("drive_file_outside_scope")
        await self._drive.delete_owned_file(
            file_id,
            filename,
            "application/octet-stream",
            self.property_name,
            self.marker,
            expected=expected,
        )

    async def _list(self) -> list[dict[str, Any]]:
        query = (
            f"'{self._drive.folder}' in parents and trashed = false "
            f"and appProperties has {{ key='{self.property_name}' and value='{self.marker}' }}"
        )
        items: list[dict[str, Any]] = []
        page_token: str | None = None
        for _ in range(20):
            params: dict[str, str] = {
                "q": query,
                "fields": f"nextPageToken,incompleteSearch,files({VERSIONED_FILE_FIELDS})",
                "pageSize": "100",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
                "corpora": "user",
            }
            if page_token:
                params["pageToken"] = page_token
            listing, _ = await self._drive._json("GET", API, params=params)
            files = listing.get("files")
            if not isinstance(files, list) or listing.get("incompleteSearch"):
                raise Rejected("drive_ambiguous_file")
            for item in files:
                if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                    raise Rejected("drive_invalid_response")
                self._drive.validate_owned_file(
                    item,
                    item.get("name"),
                    "application/octet-stream",
                    self.property_name,
                    self.marker,
                )
                items.append(item)
            next_token = listing.get("nextPageToken")
            if not next_token:
                return items
            if not isinstance(next_token, str):
                raise Rejected("drive_invalid_response")
            page_token = next_token
        raise Rejected("drive_ambiguous_file")

    async def sync_day(
        self, day_str: str, cutoff_date: date, enc_bytes: bytes
    ) -> tuple[str, list[str]]:

        await self._drive.validate_folder()

        files = await self._list()
        remote_name = f"db-backup-{date.fromisoformat(day_str).isoformat()}.sqlite3.gz.enc"
        matches = [item for item in files if item.get("name") == remote_name]
        file_id = await self._drive.write_listed(
            remote_name,
            enc_bytes,
            "application/octet-stream",
            self.property_name,
            self.marker,
            matches,
        )

        pruned_drive: list[str] = []
        for item in files:
            item_id, item_name = item["id"], item["name"]
            match = self.names.fullmatch(item_name)
            if not match:
                continue
            try:
                item_date = date.fromisoformat(match.group(1))
            except ValueError:
                continue
            if item_date < cutoff_date and item_id != file_id:
                await self._delete(item_id, item_name, expected=item)
                pruned_drive.append(item_name)

        return file_id, pruned_drive
