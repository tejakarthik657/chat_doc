import os
os.environ["KMP_DUPLICATE_LIB_OK"] = "TRUE"

import pytest
from httpx import AsyncClient, ASGITransport
from unittest.mock import AsyncMock, patch, MagicMock
from app.main import app


# ── Image analysis tests ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_analyze_image_sends_image_to_vision_model():
    from app.core.security import get_current_user

    mock_client = MagicMock()
    mock_client.chat_completion.return_value = "## Overview\nA screenshot of a coding exercise."
    app.dependency_overrides[get_current_user] = lambda: "test-user"

    try:
        with patch("app.core.llm_groq._get_or_init_groq_client", return_value=mock_client):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.post(
                    "/api/features/analyze-image",
                    files={"file": ("screen.png", b"image-bytes", "image/png")},
                    data={"prompt": "What can you see?"},
                )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 200
    assert response.json()["description"] == "## Overview\nA screenshot of a coding exercise."
    messages = mock_client.chat_completion.call_args.kwargs["messages"]
    user_content = messages[1]["content"]
    assert user_content[0]["text"].endswith("Question: What can you see?")
    assert user_content[1]["type"] == "image_url"
    assert user_content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert mock_client.chat_completion.call_args.kwargs["model"] == "qwen/qwen3.8-27b"
    assert mock_client.chat_completion.call_args.kwargs["max_tokens"] == 1800


@pytest.mark.asyncio
async def test_analyze_image_returns_clear_error_when_vision_service_is_unavailable():
    from app.core.security import get_current_user

    app.dependency_overrides[get_current_user] = lambda: "test-user"
    try:
        with patch("app.core.llm_groq._get_or_init_groq_client", return_value=None):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.post(
                    "/api/features/analyze-image",
                    files={"file": ("screen.png", b"image-bytes", "image/png")},
                )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 503
    assert "no vision service is configured" in response.json()["detail"]


@pytest.mark.asyncio
async def test_analyze_image_reports_vision_provider_failure():
    from app.core.security import get_current_user

    mock_client = MagicMock()
    mock_client.chat_completion.side_effect = RuntimeError("provider unavailable")
    app.dependency_overrides[get_current_user] = lambda: "test-user"
    try:
        with patch("app.core.llm_groq._get_or_init_groq_client", return_value=mock_client):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.post(
                    "/api/features/analyze-image",
                    files={"file": ("screen.png", b"image-bytes", "image/png")},
                )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 502
    assert "vision service could not analyze" in response.json()["detail"]


@pytest.mark.asyncio
async def test_transcribe_rejects_audio_above_configured_limit():
    from app.core.security import get_current_user

    app.dependency_overrides[get_current_user] = lambda: "test-user"
    try:
        with patch("app.api.routes.features.MAX_AUDIO_UPLOAD_BYTES", 3):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.post(
                    "/api/features/transcribe",
                    files={"file": ("sample.wav", b"four", "audio/wav")},
                )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 413
    assert "25 MB or smaller" in response.json()["detail"]


@pytest.mark.asyncio
async def test_transcribe_accepts_video_file_and_returns_searchable_speech():
    from app.core.security import get_current_user

    mock_client = MagicMock()
    mock_client.transcribe_audio.return_value = "A transcript from the video."
    app.dependency_overrides[get_current_user] = lambda: "test-user"
    try:
        with patch("app.core.llm_groq._get_or_init_groq_client", return_value=mock_client):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.post(
                    "/api/features/transcribe",
                    files={"file": ("lesson.mp4", b"video-bytes", "video/mp4")},
                )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 200
    assert response.json() == {"transcript": "A transcript from the video."}
    mock_client.transcribe_audio.assert_called_once_with(("lesson.mp4", b"video-bytes"))


@pytest.mark.asyncio
async def test_transcribe_rejects_empty_media_file():
    from app.core.security import get_current_user

    app.dependency_overrides[get_current_user] = lambda: "test-user"
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                "/api/features/transcribe",
                files={"file": ("empty.mp3", b"", "audio/mpeg")},
            )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 400
    assert "file is empty" in response.json()["detail"]


# ── Universal capture tests ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_capture_text_creates_searchable_document_and_schedules_indexing():
    from fastapi import BackgroundTasks
    from app.api.routes.documents import capture_text
    from app.models.schemas import TextCaptureRequest

    documents = MagicMock()
    documents.count_documents = AsyncMock(return_value=0)
    documents.insert_one = AsyncMock()
    users = MagicMock()
    users.find_one = AsyncMock(return_value={"_id": "test-user", "storage_used_mb": 0})
    users.update_one = AsyncMock()
    background_tasks = BackgroundTasks()

    with patch("app.api.routes.documents.documents_col", return_value=documents), \
         patch("app.api.routes.documents.users_col", return_value=users):
        response = await capture_text(
            TextCaptureRequest(title="  Notes  ", content="  A short note to save.  "),
            background_tasks,
            "test-user",
        )

    assert response.status == "processing"
    assert response.filename == "Notes"
    assert documents.insert_one.await_args.args[0]["source_type"] == "text"
    assert users.update_one.await_args.args[1]["$inc"]["storage_used_mb"] >= 0
    assert len(background_tasks.tasks) == 1
    assert background_tasks.tasks[0].args[0] == "A short note to save."


@pytest.mark.asyncio
async def test_capture_text_http_endpoint_accepts_title_and_content_json():
    from app.core.security import get_current_user

    documents = MagicMock()
    documents.count_documents = AsyncMock(return_value=0)
    documents.insert_one = AsyncMock()
    users = MagicMock()
    users.find_one = AsyncMock(return_value={"_id": "test-user", "storage_used_mb": 0})
    users.update_one = AsyncMock()
    app.dependency_overrides[get_current_user] = lambda: "test-user"
    try:
        with patch("app.api.routes.documents.documents_col", return_value=documents), \
             patch("app.api.routes.documents.users_col", return_value=users), \
             patch("app.ingestion.pipeline.ingest_text_document", new=AsyncMock()):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.post(
                    "/api/documents/capture/text",
                    json={"title": "Notes", "content": "A searchable note."},
                )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 202
    assert response.json()["filename"] == "Notes"
    assert response.json()["status"] == "processing"


@pytest.mark.parametrize(
    ("url", "expected_id"),
    [
        ("https://www.youtube.com/watch?v=abcdefghijk", "abcdefghijk"),
        ("https://youtu.be/abcdefghijk?t=30", "abcdefghijk"),
        ("https://youtube.com/shorts/abcdefghijk", "abcdefghijk"),
        ("https://youtube.com/embed/abcdefghijk", "abcdefghijk"),
    ],
)
def test_youtube_capture_extracts_supported_video_ids(url, expected_id):
    from app.api.routes.documents import _youtube_video_id

    assert _youtube_video_id(url) == expected_id


def test_youtube_capture_rejects_non_video_or_untrusted_urls():
    from fastapi import HTTPException
    from app.api.routes.documents import _youtube_video_id

    with pytest.raises(HTTPException) as error:
        _youtube_video_id("https://example.com/watch?v=abcdefghijk")
    assert error.value.status_code == 400


def test_youtube_video_links_are_not_treated_as_website_projects():
    from app.api.routes.project import _is_youtube_video_url

    assert _is_youtube_video_url("https://www.youtube.com/watch?v=abcdefghijk")
    assert not _is_youtube_video_url("https://www.youtube.com/@channel")
    assert not _is_youtube_video_url("https://example.com/watch?v=abcdefghijk")


def test_youtube_caption_selection_uses_available_language_when_english_is_missing():
    from types import SimpleNamespace
    from app.api.routes.documents import _select_youtube_transcript

    spanish_transcript = SimpleNamespace(language_code="es")

    assert _select_youtube_transcript([spanish_transcript]) is spanish_transcript


@pytest.mark.asyncio
async def test_youtube_capture_saves_transcript_as_a_searchable_document():
    from fastapi import BackgroundTasks
    from types import SimpleNamespace
    from app.api.routes.documents import capture_youtube
    from app.models.schemas import YouTubeCaptureRequest

    documents = MagicMock()
    documents.count_documents = AsyncMock(return_value=0)
    documents.insert_one = AsyncMock()
    users = MagicMock()
    users.find_one = AsyncMock(return_value={"_id": "test-user", "storage_used_mb": 0})
    users.update_one = AsyncMock()
    transcript_api = MagicMock()
    english_transcript = MagicMock()
    english_transcript.language_code = "en"
    english_transcript.fetch.return_value = SimpleNamespace(
        snippets=[SimpleNamespace(text="First caption."), SimpleNamespace(text="Second caption.")]
    )
    translated_transcript = MagicMock()
    translated_transcript.language_code = "fr"
    transcript_api.list.return_value = [translated_transcript, english_transcript]
    background_tasks = BackgroundTasks()

    with patch("youtube_transcript_api.YouTubeTranscriptApi", return_value=transcript_api), \
         patch("app.api.routes.documents.documents_col", return_value=documents), \
         patch("app.api.routes.documents.users_col", return_value=users):
        response = await capture_youtube(
            YouTubeCaptureRequest(url="https://youtu.be/abcdefghijk"),
            background_tasks,
            "test-user",
        )

    assert response.status == "processing"
    assert response.filename == "YouTube video abcdefghijk"
    transcript_api.list.assert_called_once_with("abcdefghijk")
    english_transcript.fetch.assert_called_once_with()
    translated_transcript.fetch.assert_not_called()
    assert documents.insert_one.await_args.args[0]["source_url"] == "https://youtu.be/abcdefghijk"
    assert background_tasks.tasks[0].args[0] == "First caption. Second caption."


@pytest.mark.asyncio
async def test_youtube_capture_falls_back_to_ai_briefing_when_captions_blocked():
    from fastapi import BackgroundTasks
    from app.api.routes.documents import capture_youtube
    from app.models.schemas import YouTubeCaptureRequest

    documents = MagicMock()
    documents.count_documents = AsyncMock(return_value=0)
    documents.insert_one = AsyncMock()
    users = MagicMock()
    users.find_one = AsyncMock(return_value={"_id": "test-user", "storage_used_mb": 0})
    users.update_one = AsyncMock()
    background_tasks = BackgroundTasks()

    # Simulate YouTube API raising exception (IP block or captions disabled)
    transcript_api = MagicMock()
    transcript_api.list.side_effect = Exception("IpBlocked: YouTube has blocked cloud requests")

    mock_metadata = {
        "title": "how can i out shine in 2027",
        "author": "Tech Leader",
        "thumbnail_url": "https://example.com/thumb.jpg"
    }
    mock_briefing = "Comprehensive executive analysis covering career strategy, technology shifts, and 2027 leadership."

    with patch("youtube_transcript_api.YouTubeTranscriptApi", return_value=transcript_api), \
         patch("app.core.youtube_service.fetch_youtube_metadata", return_value=mock_metadata), \
         patch("app.core.youtube_service.synthesize_video_briefing", return_value=mock_briefing), \
         patch("app.api.routes.documents.documents_col", return_value=documents), \
         patch("app.api.routes.documents.users_col", return_value=users):
        response = await capture_youtube(
            YouTubeCaptureRequest(url="https://www.youtube.com/watch?v=eOTFaLuqtUY"),
            background_tasks,
            "test-user",
        )

    assert response.status == "processing"
    assert response.filename == "how can i out shine in 2027"
    assert "Comprehensive executive analysis" in background_tasks.tasks[0].args[0]


@pytest.mark.asyncio
async def test_pdf_ingestion_extracts_and_marks_document_ready():
    import fitz
    from app.ingestion.pipeline import ingest_document

    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((50, 50), "VeriDoc Clinical Protocol NB-204: Serum creatinine cutoff is 1.5 mg/dL.")
    pdf_bytes = doc.tobytes()
    doc.close()

    documents = MagicMock()
    documents.find_one_and_update = AsyncMock(return_value={"_id": "pdf-doc-1"})
    documents.update_one = AsyncMock()
    chunks = MagicMock()
    chunks.insert_many = AsyncMock()

    with patch("app.ingestion.pipeline.documents_col", return_value=documents), \
         patch("app.ingestion.pipeline.chunks_col", return_value=chunks), \
         patch("app.ingestion.pipeline.build_index", new=AsyncMock()):
        result = await ingest_document(
            file_path="nonexistent_ephemeral_path.pdf",
            filename="protocol.pdf",
            doc_id="pdf-doc-1",
            user_id="test-user",
            file_bytes=pdf_bytes,
        )

    assert result["status"] == "ready"
    assert result["pages"] == 1
    assert result["chunks"] >= 1
    update_fields = documents.update_one.await_args.args[1]["$set"]
    assert update_fields["status"] == "ready"
    assert "NB-204" in update_fields["summary"]



@pytest.mark.asyncio
async def test_text_ingestion_indexes_short_notes_and_marks_document_ready():
    from app.ingestion.pipeline import ingest_text_document

    documents = MagicMock()
    documents.find_one_and_update = AsyncMock(return_value={"_id": "short-note"})
    documents.update_one = AsyncMock()
    chunks = MagicMock()
    chunks.insert_many = AsyncMock()

    with patch("app.ingestion.pipeline.documents_col", return_value=documents), \
         patch("app.ingestion.pipeline.chunks_col", return_value=chunks), \
         patch("app.ingestion.pipeline.build_index", new=AsyncMock()):
        result = await ingest_text_document(
            "Short note.",
            "Note",
            "short-note",
            "test-user",
        )

    assert result["status"] == "ready"
    assert result["chunks"] == 1
    assert chunks.insert_many.await_args.args[0][0]["text"] == "Short note."
    assert documents.update_one.await_args.args[1]["$set"]["status"] == "ready"


def test_text_chunking_keeps_short_pasted_notes():
    from app.ingestion.pipeline import chunk_pages

    chunks = chunk_pages(
        [{"page": 1, "text": "Short note."}],
        "short-note-id",
        "Short note",
        min_chunk_length=1,
    )

    assert len(chunks) == 1
    assert chunks[0]["text"] == "Short note."


@pytest.mark.asyncio
async def test_space_chat_endpoint_uses_grounded_cross_source_rag():
    from datetime import datetime
    from app.core.security import get_current_user
    from app.models.schemas import ChatResponse, SourceCitation

    answer = ChatResponse(
        answer="Both sources mention the launch date.",
        sources=[
            SourceCitation(
                page=1,
                chunk_id="chunk-1",
                snippet="Launch is May 12.",
                source_name="Meeting notes",
                source_id="document-1",
                source_type="document",
            )
        ],
        grounded=True,
        doc_id="space",
        timestamp=datetime.utcnow(),
    )
    app.dependency_overrides[get_current_user] = lambda: "test-user"
    try:
        with patch("app.api.routes.chat.count_questions_today", new=AsyncMock(return_value=0)), \
             patch("app.rag.engine.answer_space_question", new=AsyncMock(return_value=answer)) as ask_space:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.post(
                    "/api/chat/space",
                    json={"question": "When is the launch?", "strict_mode": True},
                )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 200
    assert response.json()["doc_id"] == "space"
    assert response.json()["sources"][0]["source_id"] == "document-1"
    ask_space.assert_awaited_once_with(
        question="When is the launch?",
        user_id="test-user",
        strict_mode=True,
    )


@pytest.mark.asyncio
async def test_space_rag_combines_document_and_project_citations():
    from types import SimpleNamespace
    import numpy as np
    from app.rag.engine import answer_space_question

    class Cursor:
        def __init__(self, rows):
            self.rows = rows

        def sort(self, *args):
            return self

        async def to_list(self, length):
            return self.rows[:length]

    document_chunk = {
        "doc_id": "doc-1",
        "embedding_id": 0,
        "chunk_id": "doc-chunk",
        "text": "The project launches in May.",
        "page": 1,
        "source_name": "Planning notes",
        "url": "doc:doc-1",
    }
    project_chunk = {
        "doc_id": "project-1",
        "embedding_id": 0,
        "chunk_id": "project-chunk",
        "text": "The launch event is scheduled for May.",
        "page": 1,
        "source_name": "Launch website",
        "url": "https://example.org/launch",
    }
    documents = MagicMock()
    documents.find.return_value = Cursor([{
        "_id": "doc-1",
        "filename": "Planning notes",
        "source_url": None,
    }])
    projects = MagicMock()
    projects.find.return_value = Cursor([{"_id": "project-1", "name": "Launch website"}])
    chunks = MagicMock()
    chunks.find.side_effect = lambda query: Cursor(
        [document_chunk] if query["doc_id"] == "doc-1" else [project_chunk]
    )
    history = MagicMock()
    history.insert_one = AsyncMock()
    chat_response = {}

    async def record_history(record):
        chat_response.update(record)

    history.insert_one = record_history
    rerank = lambda question, found, top_k: [(chunk, 1.0) for chunk in found[:top_k]]

    with patch("app.rag.engine.documents_col", return_value=documents), \
         patch("app.db.mongodb.projects_col", return_value=projects), \
         patch("app.rag.engine.chunks_col", return_value=chunks), \
         patch("app.rag.engine.load_faiss_index", return_value=object()), \
         patch("app.rag.engine.hybrid_retrieve", new=AsyncMock(return_value=(
             [0],
             {"fusion": {"breakdown": [{"embedding_id": 0, "rrf_score": 0.04}]}},
         ))), \
         patch("app.db.qdrant.search_collection", return_value=[
             SimpleNamespace(
                 score=0.9,
                 payload={
                     "embedding_id": 0,
                     "chunk_id": "project-chunk",
                     "text": project_chunk["text"],
                     "source_name": project_chunk["source_name"],
                     "url": project_chunk["url"],
                     "page": 1,
                 },
             )
         ]), \
         patch("app.rag.engine.load_bm25_index", new=AsyncMock(return_value=None)), \
         patch("app.rag.engine.embed_texts", return_value=np.array([[1.0, 0.0]], dtype=np.float32)), \
         patch("app.rag.engine.rerank_chunks", side_effect=rerank), \
         patch("app.rag.engine.build_context_string", return_value="source context"), \
         patch("app.rag.engine.get_memory", new=AsyncMock(return_value="")), \
         patch("app.rag.engine.generate", return_value="Both sources mention May."), \
         patch("app.rag.engine.verify_answer_support", return_value={
             "label": "supported", "confidence": 0.9, "best_snippet": "May."
         }), \
         patch("app.rag.engine.chat_history_col", return_value=history), \
         patch("app.rag.engine.update_memory", new=AsyncMock()), \
         patch("app.rag.engine.log_question", new=AsyncMock()):
        response = await answer_space_question("When is the launch?", "test-user")

    assert response.grounded is True
    assert {source.source_id for source in response.sources} == {"doc-1", "project-1"}
    assert {source.source_type for source in response.sources} == {"document", "project"}
    assert chat_response["doc_id"] == "space"


# ── Auth tests ────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_health_check():
    with patch("app.db.mongodb.get_client") as mock_get_client, \
         patch("app.db.qdrant.check_qdrant_health", return_value=True):
        mock_client = MagicMock()
        mock_client.admin.command = AsyncMock()
        mock_get_client.return_value = mock_client

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


@pytest.mark.asyncio
async def test_health_ready():
    with patch("app.db.mongodb.get_client") as mock_get_client, \
         patch("app.db.qdrant.check_qdrant_health", return_value=True):
        mock_client = MagicMock()
        mock_client.admin.command = AsyncMock()
        mock_get_client.return_value = mock_client

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/health/ready")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["checks"]["mongodb"] == "ok"
    assert data["checks"]["qdrant"] == "ok"


@pytest.mark.asyncio
async def test_register_and_login():
    """Test user registration and login flow."""
    mock_user = None

    async def mock_find_one(filter):
        return mock_user

    async def mock_insert_one(doc):
        nonlocal mock_user
        mock_user = doc
        return MagicMock(inserted_id=doc["_id"])

    async def mock_update_one(*args, **kwargs):
        return MagicMock()

    with patch("app.api.routes.auth.users_col") as mock_col:
        mock_col.return_value.find_one = mock_find_one
        mock_col.return_value.insert_one = mock_insert_one
        mock_col.return_value.update_one = mock_update_one

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Register
            r = await client.post("/api/auth/register", json={
                "email": "test@example.com",
                "password": "password123",
                "name": "Test User",
            })
            assert r.status_code == 201
            assert "access_token" in r.json()
            assert mock_user["name"] == "Test User"


@pytest.mark.asyncio
async def test_profile_update_persists_display_name():
    from app.core.security import get_current_user
    from datetime import datetime

    user = {
        "_id": "test-user",
        "email": "test@example.com",
        "name": "Before",
        "password_hash": "hashed-password",
        "plan": "FREE",
        "storage_used_mb": 1.0,
        "created_at": datetime.utcnow(),
    }
    users = MagicMock()
    users.find_one = AsyncMock(return_value=user)

    async def save_profile(_query, update):
        user.update(update["$set"])

    users.update_one = AsyncMock(side_effect=save_profile)
    app.dependency_overrides[get_current_user] = lambda: "test-user"
    try:
        with patch("app.api.routes.auth.users_col", return_value=users):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.patch("/api/auth/me", json={"name": "  New Name  "})
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 200
    assert response.json()["name"] == "New Name"
    users.update_one.assert_awaited_once_with(
        {"_id": "test-user"},
        {"$set": {"name": "New Name"}},
    )


@pytest.mark.asyncio
async def test_change_password_verifies_current_password_and_saves_new_hash():
    from app.core.security import get_current_user

    users = MagicMock()
    users.find_one = AsyncMock(return_value={"_id": "test-user", "password_hash": "old-hash"})
    users.update_one = AsyncMock()
    app.dependency_overrides[get_current_user] = lambda: "test-user"
    try:
        with patch("app.api.routes.auth.users_col", return_value=users), \
             patch("app.api.routes.auth.verify_password", side_effect=[True, False]), \
             patch("app.api.routes.auth.hash_password", return_value="new-hash"):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.post(
                    "/api/auth/change-password",
                    json={"current_password": "current-pass", "new_password": "new-password"},
                )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 200
    assert response.json()["status"] == "updated"
    update = users.update_one.await_args.args[1]["$set"]
    assert update["password_hash"] == "new-hash"
    assert "password_updated_at" in update


@pytest.mark.asyncio
async def test_change_password_rejects_single_sign_on_accounts():
    from app.core.security import get_current_user

    users = MagicMock()
    users.find_one = AsyncMock(return_value={"_id": "test-user", "auth_provider": "google"})
    app.dependency_overrides[get_current_user] = lambda: "test-user"
    try:
        with patch("app.api.routes.auth.users_col", return_value=users):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.post(
                    "/api/auth/change-password",
                    json={"current_password": "current-pass", "new_password": "new-password"},
                )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 400
    assert "single sign-on" in response.json()["detail"]


# ── Ingestion tests ───────────────────────────────────────────────────────────

def test_chunking_preserves_page_numbers():
    from app.ingestion.pipeline import chunk_pages
    pages = [
        {"page": 1, "text": "This is page one content. " * 50},
        {"page": 2, "text": "This is page two content. " * 50},
    ]
    chunks = chunk_pages(pages, "test_doc_id", "test.pdf")
    assert len(chunks) > 0
    page_nums = {c["page"] for c in chunks}
    assert 1 in page_nums
    assert 2 in page_nums


def test_chunking_assigns_sequential_embedding_ids():
    from app.ingestion.pipeline import chunk_pages
    pages = [{"page": i, "text": "Content " * 100} for i in range(1, 4)]
    chunks = chunk_pages(pages, "test_doc_id", "test.pdf")
    embedding_ids = [c["embedding_id"] for c in chunks]
    assert embedding_ids == list(range(len(chunks)))


# ── RAG engine tests ──────────────────────────────────────────────────────────

def test_deduplicate_chunks():
    from app.rag.engine import deduplicate_chunks
    chunks = [
        {"page": 1, "text": "First chunk on page 1", "chunk_id": "a"},
        {"page": 1, "text": "Second chunk on page 1", "chunk_id": "b"},  # duplicate page
        {"page": 2, "text": "Chunk on page 2", "chunk_id": "c"},
    ]
    scores = [0.9, 0.7, 0.8]
    ranked = deduplicate_chunks(chunks, scores)
    # Should keep only the highest scoring chunk per page
    pages = [r[0]["page"] for r in ranked]
    assert len(set(pages)) == len(pages)  # no duplicate pages


def test_build_context_string():
    from app.rag.engine import build_context_string
    chunks = [
        {"page": 3, "text": "ACE inhibitors reduce blood pressure.", "chunk_id": "x"},
        {"page": 4, "text": "Lifestyle changes include diet and exercise.", "chunk_id": "y"},
    ]
    ranked = [(c, 0.9) for c in chunks]
    context = build_context_string(ranked)
    assert "Page 3" in context
    assert "Page 4" in context


# ── Analytics tests ───────────────────────────────────────────────────────────

def test_auto_label_cluster():
    from app.analytics.engine import _auto_label_cluster
    questions = ["What is the treatment?", "What medication should I take?", "What is the drug dosage?"]
    label = _auto_label_cluster(questions)
    assert label in ["treatment", "dosage"]


@pytest.mark.asyncio
async def test_analytics_summary_returns_live_storage_and_activity_metrics():
    from app.core.security import get_current_user

    users = MagicMock()
    users.find_one = AsyncMock(return_value={"_id": "test-user", "storage_used_mb": 12.5})
    analytics = {
        "total_documents": 3,
        "total_questions": 8,
        "questions_today": 2,
        "daily_limit": 50,
        "top_clusters": [],
        "questions_by_day": [{"day": "Mon", "count": 2, "isToday": True}],
        "questions_by_document": [{"name": "Notes", "count": 4}],
        "recent_activity": [],
    }
    app.dependency_overrides[get_current_user] = lambda: "test-user"
    try:
        with patch("app.api.routes.analytics.users_col", return_value=users), \
             patch("app.api.routes.analytics.get_user_analytics", new=AsyncMock(return_value=analytics)):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                response = await client.get("/api/analytics/summary")
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 200
    result = response.json()
    assert result["storage_used_mb"] == 12.5
    assert result["storage_limit_mb"] > 0
    assert result["questions_today"] == 2
    assert result["questions_by_day"] == analytics["questions_by_day"]
    assert result["questions_by_document"] == analytics["questions_by_document"]


@pytest.mark.asyncio
async def test_user_analytics_aggregates_recent_questions_for_charts():
    from datetime import datetime, timedelta
    from app.analytics.engine import get_user_analytics

    now = datetime.utcnow()
    records = [
        {
            "_id": "question-today",
            "question": "What is in my notes?",
            "document_filename": "Notes",
            "timestamp": now,
            "sources": [{"chunk_id": "chunk-1"}],
        },
        {
            "_id": "question-yesterday",
            "question": "Summarize the report.",
            "document_filename": "Report",
            "timestamp": now - timedelta(days=1),
            "sources": [],
        },
    ]

    class Cursor:
        def sort(self, *_args):
            return self

        def limit(self, *_args):
            return self

        async def to_list(self, length):
            return records[:length]

    analytics = MagicMock()
    analytics.find.return_value = Cursor()
    documents = MagicMock()
    documents.count_documents = AsyncMock(return_value=2)

    with patch("app.analytics.engine.analytics_col", return_value=analytics), \
         patch("app.analytics.engine.documents_col", return_value=documents):
        result = await get_user_analytics("test-user")

    assert result["total_documents"] == 2
    assert result["total_questions"] == 2
    assert result["questions_today"] == 1
    assert result["questions_by_day"][-1]["count"] == 1
    assert result["questions_by_day"][-1]["isToday"] is True
    assert result["questions_by_document"] == [
        {"name": "Notes", "count": 1},
        {"name": "Report", "count": 1},
    ]
    assert result["recent_activity"][0]["citation_count"] == 1


# ── Ingestion error handling tests ────────────────────────────────────────────

@pytest.mark.asyncio
async def test_process_project_crawled_data_with_empty_pdf():
    from app.ingestion.pipeline import process_project_crawled_data
    
    mock_pages = [
        {
            "_id": "mock_page_id",
            "project_id": "test_proj",
            "url": "http://example.com/empty.pdf",
            "page_type": "pdf",
            "file_path": "dummy_path.pdf",
            "title": "Empty PDF"
        }
    ]
    
    # Mocking MongoDB collections
    mock_find_res = MagicMock()
    mock_find_res.to_list = AsyncMock(return_value=mock_pages)
    
    mock_crawled_pages = MagicMock()
    mock_crawled_pages.find.return_value = mock_find_res
    mock_crawled_pages.update_one = AsyncMock()
    
    mock_projects = MagicMock()
    mock_projects.update_one = AsyncMock()
    mock_projects.find_one = AsyncMock(return_value={"name": "Test Project"})
    
    with patch("app.ingestion.pipeline.crawled_pages_col", return_value=mock_crawled_pages), \
         patch("app.ingestion.pipeline.projects_col", return_value=mock_projects), \
         patch("app.ingestion.pipeline.extract_pages_with_docling", return_value=[]), \
         patch("app.ingestion.pipeline.extract_pages_with_ocr", return_value=[]), \
         patch("os.path.exists", return_value=True):
         
         # Execute
         await process_project_crawled_data("test_proj", "test_user")
         
         # Verify update_one was called to mark the page with "error" status
         mock_crawled_pages.update_one.assert_called_once()
         call_args = mock_crawled_pages.update_one.call_args[0]
         assert call_args[0] == {"_id": "mock_page_id"}
         update_fields = call_args[1]["$set"]
         assert update_fields["status"] == "error"
         assert "No extractable text found in PDF" in update_fields["error_message"]
         
         # Verify project status updated to active since no chunks were created
         mock_projects.update_one.assert_called_once_with(
             {"_id": "test_proj"},
             {"$set": {"status": "active"}}
         )


def test_parse_sitemap_urls():
    from app.ingestion.crawler import parse_sitemap_urls
    xml = """
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
        <url>
            <loc>https://example.com/page1</loc>
            <lastmod>2026-06-21</lastmod>
        </url>
        <url>
            <loc>https://example.com/page2</loc>
        </url>
    </urlset>
    """
    urls = parse_sitemap_urls(xml)
    assert "https://example.com/page1" in urls
    assert "https://example.com/page2" in urls


def test_crawler_domain_helpers():
    from app.ingestion.crawler import get_domain, is_same_domain
    assert get_domain("https://sub.kitsw.ac.in/path") == "sub.kitsw.ac.in"
    assert is_same_domain("https://sub.kitsw.ac.in/path", "kitsw.ac.in") is True
    assert is_same_domain("https://google.com/path", "kitsw.ac.in") is False


# ── Fallback & health connectivity tests ─────────────────────────────────────

@pytest.mark.asyncio
async def test_health_check_db_integration():
    """Test health check with mocked DB success."""
    with patch("app.db.mongodb.get_client") as mock_get_client, \
         patch("app.db.qdrant.check_qdrant_health", return_value=True):
        mock_client = MagicMock()
        mock_client.admin.command = AsyncMock()
        mock_get_client.return_value = mock_client

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/health")
        assert response.status_code == 200
        assert response.json()["status"] == "ok"


@pytest.mark.asyncio
async def test_health_check_db_failure():
    """Test health check with database failure (should return 503)."""
    with patch("app.db.mongodb.get_client") as mock_get_client, \
         patch("app.db.qdrant.check_qdrant_health", return_value=False):
        mock_client = MagicMock()
        mock_client.admin.command = AsyncMock(side_effect=Exception("Connection refused"))
        mock_get_client.return_value = mock_client

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/health/ready")
        assert response.status_code == 503
        assert response.json()["status"] == "degraded"


def test_crag_local_fallback():
    """Test CRAG grading falls back to local LLM on missing key."""
    from app.rag.crag import grade_chunk_relevance
    from app.core.config import get_settings
    
    settings = get_settings()
    with patch.object(settings, "groq_api_key", None), \
         patch("app.rag.crag._grade_chunk_relevance_local") as mock_local:
        mock_local.return_value = {"relevance": "high", "reason": "local mock response"}
        res = grade_chunk_relevance("test question", "test chunk content")
        assert res["relevance"] == "high"
        mock_local.assert_called_once_with("test question", "test chunk content")


def test_contextual_local_fallback():
    """Test contextual description batching falls back to local LLM on missing key."""
    from app.rag.contextual import generate_context_batch
    from app.core.config import get_settings
    
    settings = get_settings()
    with patch.object(settings, "groq_api_key", None), \
         patch("app.rag.contextual._generate_context_batch_local") as mock_local:
        mock_local.return_value = ["mock description"]
        res = generate_context_batch("source.pdf", ["chunk text"])
        assert res == ["mock description"]
        mock_local.assert_called_once_with("source.pdf", ["chunk text"])


def test_crag_batch_grading():
    """Test CRAG batch grading with mocked Groq client."""
    from app.rag.crag import grade_chunks_relevance_batch
    from app.core.config import get_settings
    
    settings = get_settings()
    
    mock_choices = [
        MagicMock(
            message=MagicMock(
                content='{"results": [{"index": 0, "relevance": "high", "reason": "direct answer"}, {"index": 1, "relevance": "low", "reason": "irrelevant"}]}'
            )
        )
    ]
    mock_response = MagicMock(choices=mock_choices)
    
    with patch.object(settings, "groq_api_key", "test_key"), \
         patch("app.rag.crag.Groq") as mock_groq:
        
        mock_client = MagicMock()
        mock_client.chat.completions.create.return_value = mock_response
        mock_groq.return_value = mock_client
        
        excerpts = ["excerpt 1 content", "excerpt 2 content"]
        res = grade_chunks_relevance_batch("test question", excerpts)
        
        assert len(res) == 2
        assert res[0]["relevance"] == "high"
        assert res[0]["reason"] == "direct answer"
        assert res[1]["relevance"] == "low"
        assert res[1]["reason"] == "irrelevant"


def test_crag_batch_local_fallback():
    """Test CRAG batch grading falls back to local when Groq key is absent."""
    from app.rag.crag import grade_chunks_relevance_batch
    from app.core.config import get_settings
    
    settings = get_settings()
    
    with patch.object(settings, "groq_api_key", None), \
         patch("app.rag.crag._grade_chunks_relevance_local_batch") as mock_local_batch:
        
        mock_local_batch.return_value = [
            {"relevance": "high", "reason": "local 1"},
            {"relevance": "medium", "reason": "local 2"}
        ]
        
        excerpts = ["chunk 1", "chunk 2"]
        res = grade_chunks_relevance_batch("test question", excerpts)
        
        assert len(res) == 2
        assert res[0]["relevance"] == "high"
        assert res[1]["relevance"] == "medium"
        mock_local_batch.assert_called_once_with("test question", excerpts)
