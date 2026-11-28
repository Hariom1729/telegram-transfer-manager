"""Lightweight asynchronous HTTP health check server for Hugging Face Spaces and cloud monitoring.

Hugging Face Spaces expects an HTTP service listening on port 7860 (or $PORT).
This module serves /health and / endpoints to keep the Space awake and report live status.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Optional

logger = logging.getLogger(__name__)

_START_TIME = time.time()
_server: Optional[asyncio.Server] = None


from pathlib import Path
from urllib.parse import parse_qs, urlparse
from sqlalchemy import select, desc
from telethon.tl.types import InputMessagesFilterVideo
from app.database import get_session
from app.models.transfer_job import TransferJob, JobStatus
from app.models.telegram_account import TelegramAccount
from app.telegram.discovery import ChatDiscovery
from app.telegram.topics import TopicManager
from app.telegram.user_client import user_client_manager
from app.transfer.copier import MessageCopier
from app.transfer.manager import transfer_manager
from app.transfer.worker import transfer_worker
from app.utils.paths import get_download_directory

HTML_FILE = Path(__file__).parent / "web" / "index.html"


async def _handle_http_request(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """Handle incoming HTTP requests for web UI, health checks, and REST APIs."""
    try:
        raw_buf = await reader.read(65536)
        if not raw_buf:
            writer.close()
            await writer.wait_closed()
            return

        while b"\r\n\r\n" not in raw_buf and len(raw_buf) < 65536:
            chunk = await reader.read(4096)
            if not chunk:
                break
            raw_buf += chunk

        header_bytes, _, body_bytes = raw_buf.partition(b"\r\n\r\n")
        headers_part = header_bytes.decode("utf-8", errors="ignore")
        req_lines = headers_part.split("\r\n")

        content_length = 0
        for hline in req_lines[1:]:
            if hline.lower().startswith("content-length:"):
                try:
                    content_length = int(hline.split(":", 1)[1].strip())
                except ValueError:
                    pass
                break

        while len(body_bytes) < content_length:
            chunk = await reader.read(min(65536, content_length - len(body_bytes)))
            if not chunk:
                break
            body_bytes += chunk

        body_parts = [body_bytes.decode("utf-8", errors="ignore")]
        request_line = req_lines[0] if req_lines else ""
        parts = request_line.split(" ")
        method = parts[0] if len(parts) > 0 else "GET"
        path = parts[1] if len(parts) > 1 else "/"

        parsed_url = urlparse(path)
        clean_path = parsed_url.path
        query_params = parse_qs(parsed_url.query)
        elapsed = int(time.time() - _START_TIME)

        content_type = "application/json; charset=utf-8"
        status_line = "HTTP/1.1 200 OK\r\n"

        if method == "OPTIONS":
            body = ""
            status_line = "HTTP/1.1 204 No Content\r\n"

        # 1. Health check endpoints (for Hugging Face Spaces & Render)
        elif clean_path in ("/health", "/ping"):
            payload = {
                "status": "ok",
                "service": "telegram-transfer-manager",
                "healthy": True,
                "uptime_seconds": elapsed,
            }
            body = json.dumps(payload, indent=2) + "\n"

        # 2. Modern Web Dashboard / Telegram Mini App UI
        elif clean_path in ("/", "/app", "/index.html", "/dashboard", "/ui"):
            if HTML_FILE.exists():
                body = HTML_FILE.read_text(encoding="utf-8")
            else:
                body = "<h1>Telegram Transfer Manager Web App</h1><p>Running.</p>"
            content_type = "text/html; charset=utf-8"

        # 3. Active Transfers API
        elif clean_path == "/api/status":
            active_jobs = await transfer_manager.get_active_jobs()
            jobs_data = []
            for j in active_jobs:
                tracker = transfer_worker.get_tracker(j.id)
                speed_str = f"{tracker.speed:.1f} msg/s" if tracker and tracker.speed > 0 else None
                file_prog = None
                if tracker and tracker.current_download_info:
                    info = tracker.current_download_info
                    file_prog = {
                        "file_name": info.file_name,
                        "percent": round(info.percent, 1),
                        "speed_mb": round(info.current_speed / (1024 * 1024), 2),
                        "eta_seconds": int(info.eta_seconds),
                        "is_upload": bool(getattr(info, "is_upload", False)),
                    }
                jobs_data.append({
                    "id": j.id,
                    "source_title": j.source_chat_title or str(j.source_chat_id),
                    "destination_title": j.destination_chat_title or str(j.destination_chat_id),
                    "topic_name": j.topic_name,
                    "status": j.status,
                    "total": j.total_messages,
                    "processed": j.processed_messages,
                    "success": j.successful_messages,
                    "skipped": j.skipped_messages,
                    "failed": j.failed_messages,
                    "speed": speed_str,
                    "file_progress": file_prog,
                })
            body = json.dumps({
                "status": "ok",
                "jobs": jobs_data,
                "download_dir": str(get_download_directory()),
            }) + "\n"

        # 4. History API
        elif clean_path == "/api/history":
            async with get_session() as session:
                stmt = select(TransferJob).order_by(desc(TransferJob.id)).limit(20)
                res = await session.execute(stmt)
                history_jobs = list(res.scalars().all())

            history_data = []
            for j in history_jobs:
                history_data.append({
                    "id": j.id,
                    "source_title": j.source_chat_title or str(j.source_chat_id),
                    "destination_title": j.destination_chat_title or str(j.destination_chat_id),
                    "status": j.status,
                    "total": j.total_messages,
                    "processed": j.processed_messages,
                    "success": j.successful_messages,
                    "skipped": j.skipped_messages,
                    "failed": j.failed_messages,
                })
            body = json.dumps({"status": "ok", "history": history_data}) + "\n"

        # 5. Connected Accounts API
        elif clean_path == "/api/accounts":
            async with get_session() as session:
                stmt = select(TelegramAccount).where(TelegramAccount.is_active == True)
                res = await session.execute(stmt)
                accounts = list(res.scalars().all())

            acc_data = []
            for acc in accounts:
                name = acc.first_name or acc.username or f"Account #{acc.id}"
                acc_data.append({"id": acc.id, "name": name, "is_active": acc.is_active})
            body = json.dumps({"status": "ok", "accounts": acc_data}) + "\n"

        # 5b. Accessible Chats / Channels API
        elif clean_path == "/api/chats":
            acc_id_param = query_params.get("account_id", [None])[0]
            account_id = int(acc_id_param) if acc_id_param and str(acc_id_param).isdigit() else None
            if not account_id:
                async with get_session() as session:
                    res = await session.execute(
                        select(TelegramAccount).where(TelegramAccount.is_active == True).limit(1)
                    )
                    first_acc = res.scalar_one_or_none()
                    account_id = first_acc.id if first_acc else None

            if not account_id:
                body = json.dumps({"status": "error", "message": "No connected Telegram account found.", "chats": []}) + "\n"
            else:
                client = await user_client_manager.get_active_client(account_id)
                if not client or not client.is_connected():
                    body = json.dumps({"status": "error", "message": "Telegram client is disconnected.", "chats": []}) + "\n"
                else:
                    force_refresh = query_params.get("refresh", ["false"])[0].lower() == "true"
                    chats = await ChatDiscovery.load_dialogs(account_id, client, force_refresh=force_refresh)
                    chats_data = [
                        {
                            "id": c.id,
                            "title": c.title,
                            "chat_type": c.chat_type,
                            "can_post": c.can_post,
                            "is_forum": c.is_forum,
                        }
                        for c in chats
                    ]
                    body = json.dumps({"status": "ok", "account_id": account_id, "chats": chats_data}) + "\n"

        # 5c. Forum Topics API
        elif clean_path == "/api/topics":
            chat_id_param = query_params.get("chat_id", [None])[0]
            acc_id_param = query_params.get("account_id", [None])[0]
            account_id = int(acc_id_param) if acc_id_param and str(acc_id_param).lstrip("-").isdigit() else None
            if not account_id:
                async with get_session() as session:
                    res = await session.execute(select(TelegramAccount).where(TelegramAccount.is_active == True).limit(1))
                    first_acc = res.scalar_one_or_none()
                    account_id = first_acc.id if first_acc else None

            if not account_id or not chat_id_param:
                body = json.dumps({"status": "ok", "topics": []}) + "\n"
            else:
                client = await user_client_manager.get_active_client(account_id)
                if not client or not client.is_connected():
                    body = json.dumps({"status": "error", "message": "Client disconnected", "topics": []}) + "\n"
                else:
                    try:
                        topics = await TopicManager.get_topics(client, int(chat_id_param))
                        topics_data = [{"id": t.id, "title": t.title} for t in topics]
                        body = json.dumps({"status": "ok", "topics": topics_data}) + "\n"
                    except Exception as te:
                        body = json.dumps({"status": "ok", "topics": [], "note": str(te)}) + "\n"

        # 5c-2. Create Forum Topic in Telegram API
        elif clean_path == "/api/topics/create" and method == "POST":
            req_body = body_parts[0] if body_parts else "{}"
            try:
                body_json = json.loads(req_body) if req_body else {}
            except Exception:
                body_json = {}

            chat_id = body_json.get("chat_id")
            title = str(body_json.get("title") or "").strip()
            acc_id = body_json.get("account_id")
            account_id = int(acc_id) if acc_id not in (None, "", 0, "0") else None
            if not account_id:
                async with get_session() as session:
                    res = await session.execute(select(TelegramAccount).where(TelegramAccount.is_active == True).limit(1))
                    first_acc = res.scalar_one_or_none()
                    account_id = first_acc.id if first_acc else None

            if not account_id or not chat_id or not title:
                body = json.dumps({"status": "error", "message": "account_id, chat_id, and topic title are required"}) + "\n"
            else:
                client = await user_client_manager.get_active_client(account_id)
                if not client or not client.is_connected():
                    body = json.dumps({"status": "error", "message": "Telegram client disconnected"}) + "\n"
                else:
                    try:
                        topic = await TopicManager.create_topic(
                            client=client,
                            chat_id=int(chat_id),
                            title=title,
                            account_id=account_id,
                        )
                        body = json.dumps({
                            "status": "ok",
                            "topic": {"id": topic.id, "title": topic.title},
                        }) + "\n"
                    except Exception as ce:
                        body = json.dumps({"status": "error", "message": str(ce)}) + "\n"

        # 5d. Message Browser API (Browse channel/group messages directly in Web UI)
        elif clean_path == "/api/messages":
            chat_id_param = query_params.get("chat_id", [None])[0]
            acc_id_param = query_params.get("account_id", [None])[0]
            account_id = int(acc_id_param) if acc_id_param and str(acc_id_param).isdigit() else None
            if not account_id:
                async with get_session() as session:
                    res = await session.execute(select(TelegramAccount).where(TelegramAccount.is_active == True).limit(1))
                    first_acc = res.scalar_one_or_none()
                    account_id = first_acc.id if first_acc else None

            if not account_id or not chat_id_param:
                body = json.dumps({"status": "error", "message": "account_id and chat_id required", "messages": []}) + "\n"
            else:
                client = await user_client_manager.get_active_client(account_id)
                if not client or not client.is_connected():
                    body = json.dumps({"status": "error", "message": "Telegram client disconnected", "messages": []}) + "\n"
                else:
                    try:
                        chat_id = int(chat_id_param)
                        offset_id = int(query_params.get("offset_id", ["0"])[0] or 0)
                        order = query_params.get("order", ["asc"])[0]
                        video_only = query_params.get("video_only", ["false"])[0].lower() == "true"
                        search_q = query_params.get("search", [""])[0].strip()
                        thread_param = query_params.get("thread_id", [None])[0]
                        thread_id = int(thread_param) if thread_param and str(thread_param).isdigit() else None
                        limit = min(50, max(1, int(query_params.get("limit", ["25"])[0] or 25)))

                        source_entity = await client.get_entity(chat_id)
                        is_reverse = (order == "asc")
                        get_kwargs = {"limit": limit, "offset_id": offset_id, "reverse": is_reverse}
                        if video_only:
                            get_kwargs["filter"] = InputMessagesFilterVideo()
                        if search_q:
                            get_kwargs["search"] = search_q
                        if thread_id:
                            get_kwargs["reply_to"] = thread_id

                        try:
                            fetched = await client.get_messages(source_entity, **get_kwargs)
                            raw_msgs = list(fetched) if fetched else []
                        except Exception:
                            get_kwargs.pop("filter", None)
                            if video_only:
                                get_kwargs["limit"] = limit * 3
                            fetched = await client.get_messages(source_entity, **get_kwargs)
                            raw_msgs = list(fetched) if fetched else []
                            if video_only:
                                raw_msgs = [m for m in raw_msgs if MessageCopier.classify_message_content(m) == "video"][:limit]

                        msgs_data = []
                        for m in raw_msgs:
                            if not m or not getattr(m, "id", None) or getattr(m, "empty", False):
                                continue
                            m_type = MessageCopier.classify_message_content(m)
                            filename = None
                            size_mb = None
                            if getattr(m, "file", None):
                                filename = getattr(m.file, "name", None)
                                if getattr(m.file, "size", None):
                                    size_mb = round(m.file.size / (1024 * 1024), 2)
                            if not filename and getattr(m, "document", None):
                                for attr in getattr(m.document, "attributes", []):
                                    if getattr(attr, "file_name", None):
                                        filename = attr.file_name
                                        break
                                if size_mb is None and getattr(m.document, "size", None):
                                    size_mb = round(m.document.size / (1024 * 1024), 2)
                            caption = " ".join(((getattr(m, "message", None) or "").strip()).split())
                            if len(caption) > 100:
                                caption = caption[:97] + "..."
                            msgs_data.append({
                                "id": m.id,
                                "type": m_type,
                                "filename": filename,
                                "size_mb": size_mb,
                                "date": m.date.strftime("%Y-%m-%d %H:%M") if getattr(m, "date", None) else "",
                                "caption": caption,
                            })
                        if order == "asc":
                            msgs_data.sort(key=lambda x: x["id"])
                        else:
                            msgs_data.sort(key=lambda x: x["id"], reverse=True)
                        body = json.dumps({"status": "ok", "messages": msgs_data}) + "\n"
                    except Exception as me:
                        body = json.dumps({"status": "error", "message": str(me), "messages": []}) + "\n"

        # 5e. Local Downloads Explorer API
        elif clean_path == "/api/downloads":
            base_dir = get_download_directory()
            folders_data = []
            try:
                if base_dir.exists():
                    entries = sorted(base_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
                    for entry in entries:
                        if entry.is_dir() and not entry.name.startswith("."):
                            files = []
                            total_bytes = 0
                            for f in sorted(entry.rglob("*"), key=lambda x: x.stat().st_mtime if x.is_file() else 0, reverse=True):
                                if f.is_file() and not f.name.startswith(".") and not f.name.endswith(".dlmeta"):
                                    sz = f.stat().st_size
                                    total_bytes += sz
                                    files.append({
                                        "name": f.name,
                                        "rel": str(f.relative_to(base_dir)),
                                        "size_mb": round(sz / (1024 * 1024), 2),
                                        "ext": f.suffix.lower(),
                                    })
                            if files:
                                folders_data.append({
                                    "name": entry.name,
                                    "path": str(entry),
                                    "file_count": len(files),
                                    "total_mb": round(total_bytes / (1024 * 1024), 2),
                                    "files": files[:50],
                                })
            except Exception as de:
                logger.debug("Error listing downloads: %s", de)
            body = json.dumps({
                "status": "ok",
                "base_dir": str(base_dir),
                "folders": folders_data,
            }) + "\n"

        # 5f. Stream Downloaded File to Local Browser (Chunked, low-RAM)
        elif clean_path == "/api/downloads/file":
            rel = query_params.get("rel", [""])[0]
            base_dir = get_download_directory().resolve()
            target_file = (base_dir / rel).resolve() if rel else None
            if not target_file or not target_file.is_relative_to(base_dir) or not target_file.is_file():
                body = json.dumps({"status": "error", "message": "File not found"}) + "\n"
                status_line = "HTTP/1.1 404 Not Found\r\n"
            else:
                file_size = target_file.stat().st_size
                safe_name = target_file.name.replace('"', "")
                dl_headers = (
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: application/octet-stream\r\n"
                    f'Content-Disposition: attachment; filename="{safe_name}"\r\n'
                    f"Content-Length: {file_size}\r\n"
                    "Access-Control-Allow-Origin: *\r\n"
                    "Connection: close\r\n\r\n"
                )
                writer.write(dl_headers.encode("utf-8"))
                await writer.drain()
                if method != "HEAD":
                    with open(target_file, "rb") as fh:
                        while True:
                            chunk = await asyncio.to_thread(fh.read, 1048576)
                            if not chunk:
                                break
                            writer.write(chunk)
                            await writer.drain()
                return

        # 5g. Delete Downloaded File from Server to Free Space
        elif clean_path == "/api/downloads/delete" and method == "POST":
            req_body = body_parts[0] if body_parts else "{}"
            try:
                body_json = json.loads(req_body) if req_body else {}
            except Exception:
                body_json = {}
            rel = str(body_json.get("rel", ""))
            base_dir = get_download_directory().resolve()
            target_file = (base_dir / rel).resolve() if rel else None
            if target_file and target_file.is_relative_to(base_dir) and target_file.is_file():
                target_file.unlink()
                body = json.dumps({"status": "ok"}) + "\n"
            else:
                body = json.dumps({"status": "error", "message": "File not found"}) + "\n"
                status_line = "HTTP/1.1 404 Not Found\r\n"

        # 6. Job Control & Creation Actions (POST)
        elif clean_path.startswith("/api/jobs/") and method == "POST":
            action = clean_path.replace("/api/jobs/", "").strip()
            req_body = body_parts[0] if body_parts else "{}"
            try:
                body_json = json.loads(req_body) if req_body else {}
            except Exception:
                body_json = {}

            if action == "create":
                account_id = body_json.get("account_id")
                source_chat_id = body_json.get("source_chat_id")
                if not source_chat_id:
                    body = json.dumps({"status": "error", "message": "source_chat_id is required"}) + "\n"
                else:
                    async with get_session() as session:
                        if account_id:
                            res = await session.execute(select(TelegramAccount).where(TelegramAccount.id == int(account_id)))
                        else:
                            res = await session.execute(select(TelegramAccount).where(TelegramAccount.is_active == True).limit(1))
                        acc = res.scalar_one_or_none()

                    if not acc:
                        body = json.dumps({"status": "error", "message": "No active Telegram account available."}) + "\n"
                    else:
                        dest_id = int(body_json.get("destination_chat_id", 0))
                        dest_title = body_json.get("destination_chat_title") or ("💾 Downloads Folder" if dest_id == 0 else str(dest_id))
                        start_id = body_json.get("start_message_id")
                        end_id = body_json.get("end_message_id")
                        s_id = int(start_id) if start_id not in (None, "", 0, "0") else None
                        e_id = int(end_id) if end_id not in (None, "", 0, "0") else None
                        specific_ids = body_json.get("specific_message_ids")
                        src_thread = body_json.get("source_thread_id")
                        dst_thread = body_json.get("destination_thread_id")
                        if specific_ids:
                            total_msgs = len([x for x in str(specific_ids).split(",") if x.strip().isdigit()])
                        else:
                            total_msgs = (e_id - s_id + 1) if (s_id and e_id and e_id >= s_id) else 0

                        def _clean_text(val: object) -> Optional[str]:
                            if val is None:
                                return None
                            return str(val).encode("utf-8", errors="ignore").decode("utf-8")

                        job = await transfer_manager.create_job(
                            owner_id=acc.user_id,
                            telegram_account_id=acc.id,
                            source_chat_id=int(source_chat_id),
                            source_chat_title=_clean_text(body_json.get("source_chat_title") or source_chat_id) or str(source_chat_id),
                            destination_chat_id=dest_id,
                            destination_chat_title=_clean_text(dest_title) or str(dest_id),
                            source_thread_id=int(src_thread) if src_thread not in (None, "", 0, "0") else None,
                            source_topic_name=_clean_text(body_json.get("source_topic_name")),
                            destination_thread_id=int(dst_thread) if dst_thread not in (None, "", 0, "0") else None,
                            topic_name=_clean_text(body_json.get("topic_name")),
                            content_types=str(body_json.get("content_types") or "all"),
                            duplicate_mode=str(body_json.get("duplicate_mode") or "skip"),
                            start_message_id=s_id,
                            end_message_id=e_id,
                            total_messages=total_msgs,
                            specific_message_ids=str(specific_ids) if specific_ids else None,
                        )
                        await transfer_manager.start_job(job.id)
                        body = json.dumps({"status": "ok", "job_id": job.id}) + "\n"
            elif action == "clear-queued":
                async with get_session() as session:
                    res = await session.execute(
                        select(TransferJob).where(TransferJob.status == JobStatus.QUEUED.value)
                    )
                    queued_jobs = list(res.scalars().all())
                    for qj in queued_jobs:
                        qj.status = JobStatus.CANCELLED.value
                    cleared = len(queued_jobs)
                body = json.dumps({"status": "ok", "cleared": cleared}) + "\n"
            else:
                job_id = int(body_json.get("job_id", 0))

                if action == "retry-failed":
                    retry_job = await transfer_manager.retry_failed_messages(job_id)
                    if retry_job:
                        await transfer_manager.start_job(retry_job.id)
                        body = json.dumps({"status": "ok", "retry_job_id": retry_job.id}) + "\n"
                    else:
                        body = json.dumps({"status": "error", "message": "No failed messages"}) + "\n"
                elif action == "pause":
                    await transfer_manager.pause_job(job_id)
                    body = json.dumps({"status": "ok"}) + "\n"
                elif action == "resume":
                    await transfer_manager.resume_job(job_id)
                    body = json.dumps({"status": "ok"}) + "\n"
                elif action == "cancel":
                    await transfer_manager.cancel_job(job_id)
                    body = json.dumps({"status": "ok"}) + "\n"
                else:
                    body = json.dumps({"status": "error", "message": "Unknown action"}) + "\n"

        else:
            payload = {"error": "Not Found", "healthy": True}
            body = json.dumps(payload) + "\n"
            status_line = "HTTP/1.1 404 Not Found\r\n"

        encoded_body = body.encode("utf-8")
        headers = (
            f"{status_line}"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(encoded_body)}\r\n"
            "Access-Control-Allow-Origin: *\r\n"
            "Access-Control-Allow-Methods: GET, POST, OPTIONS\r\n"
            "Access-Control-Allow-Headers: Content-Type\r\n"
            "Connection: close\r\n"
            "\r\n"
        )

        writer.write(headers.encode("utf-8"))
        if method != "HEAD":
            writer.write(encoded_body)
        await writer.drain()
    except Exception as e:
        logger.error("HTTP server error: %s", e, exc_info=True)
        try:
            err_body = json.dumps({"status": "error", "message": str(e)}).encode("utf-8")
            err_headers = (
                "HTTP/1.1 500 Internal Server Error\r\n"
                "Content-Type: application/json; charset=utf-8\r\n"
                f"Content-Length: {len(err_body)}\r\n"
                "Access-Control-Allow-Origin: *\r\n"
                "Connection: close\r\n\r\n"
            ).encode("utf-8")
            writer.write(err_headers + err_body)
            await writer.drain()
        except Exception:
            pass
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass


async def start_health_server(host: str = "0.0.0.0", port: Optional[int] = None) -> Optional[asyncio.Server]:
    """Start the background HTTP server for Hugging Face Spaces."""
    global _server
    if port is None:
        port = int(os.getenv("PORT", os.getenv("HEALTH_PORT", "10000")))

    try:
        _server = await asyncio.start_server(_handle_http_request, host, port)
        logger.info("HTTP Health Check server started on http://%s:%d/health (Hugging Face ready)", host, port)
        return _server
    except Exception as e:
        logger.warning("Could not start HTTP health check server on port %s: %s", port, e)
        return None


async def stop_health_server() -> None:
    """Stop the background HTTP health server."""
    global _server
    if _server:
        logger.info("Stopping HTTP health check server...")
        _server.close()
        await _server.wait_closed()
        _server = None
