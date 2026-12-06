"""文档接口测试：上传校验、去重、用户隔离。

向量化部分用 monkeypatch 替换掉，这样测试不依赖 embedding 模型，
几毫秒就能跑完（真实模型加载要几十秒）。
"""

import pytest
from httpx import AsyncClient

from app.api.v1 import documents as documents_api


@pytest.fixture(autouse=True)
def _stub_ingest(monkeypatch: pytest.MonkeyPatch) -> None:
    """把后台入库任务换成空操作，只测接口层行为。"""

    async def _noop(document_id: int) -> None:
        return None

    monkeypatch.setattr(documents_api, "process_document", _noop)


async def test_upload_txt(auth_client: AsyncClient) -> None:
    r = await auth_client.post(
        "/api/v1/documents",
        files={"file": ("note.txt", b"hello world, this is a test document", "text/plain")},
    )
    assert r.status_code == 202
    body = r.json()
    assert body["status"] == "pending"
    assert body["deduplicated"] is False


async def test_upload_rejects_unsupported_type(auth_client: AsyncClient) -> None:
    r = await auth_client.post(
        "/api/v1/documents",
        files={"file": ("evil.exe", b"MZ\x90\x00", "application/octet-stream")},
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "unsupported_type"


async def test_upload_rejects_empty_file(auth_client: AsyncClient) -> None:
    r = await auth_client.post("/api/v1/documents", files={"file": ("e.txt", b"", "text/plain")})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "empty_file"


async def test_same_content_deduplicated(auth_client: AsyncClient) -> None:
    """内容相同的文件重复上传应复用记录，不重复向量化。"""
    content = b"same content for dedup test"
    first = await auth_client.post(
        "/api/v1/documents", files={"file": ("a.txt", content, "text/plain")}
    )
    second = await auth_client.post(
        "/api/v1/documents", files={"file": ("b.txt", content, "text/plain")}
    )
    assert second.status_code == 202
    assert second.json()["deduplicated"] is True
    assert second.json()["document_id"] == first.json()["document_id"]


async def test_list_and_get(auth_client: AsyncClient) -> None:
    await auth_client.post(
        "/api/v1/documents", files={"file": ("x.txt", b"content for listing", "text/plain")}
    )
    r = await auth_client.get("/api/v1/documents")
    assert r.status_code == 200
    docs = r.json()
    assert len(docs) == 1
    assert docs[0]["filename"] == "x.txt"

    doc_id = docs[0]["id"]
    assert (await auth_client.get(f"/api/v1/documents/{doc_id}")).status_code == 200
    assert (await auth_client.get(f"/api/v1/documents/{doc_id}/status")).status_code == 200


async def test_other_users_document_not_visible(
    auth_client: AsyncClient, client: AsyncClient
) -> None:
    """用户 A 的文档，用户 B 访问必须返回 404（不是 403，不泄露 id 存在）。"""
    r = await auth_client.post(
        "/api/v1/documents", files={"file": ("secret.txt", b"private content", "text/plain")}
    )
    doc_id = r.json()["document_id"]

    # 另起一个用户
    await client.post(
        "/api/v1/auth/register", json={"email": "other@example.com", "password": "test1234"}
    )
    login = await client.post(
        "/api/v1/auth/login", json={"email": "other@example.com", "password": "test1234"}
    )
    client.headers["Authorization"] = f"Bearer {login.json()['access_token']}"

    assert (await client.get(f"/api/v1/documents/{doc_id}")).status_code == 404
    assert (await client.delete(f"/api/v1/documents/{doc_id}")).status_code == 404
    assert (await client.get("/api/v1/documents")).json() == []


async def test_delete_document(auth_client: AsyncClient) -> None:
    r = await auth_client.post(
        "/api/v1/documents", files={"file": ("del.txt", b"to be deleted", "text/plain")}
    )
    doc_id = r.json()["document_id"]
    assert (await auth_client.delete(f"/api/v1/documents/{doc_id}")).status_code == 204
    assert (await auth_client.get(f"/api/v1/documents/{doc_id}")).status_code == 404


async def test_path_traversal_filename_sanitized(auth_client: AsyncClient) -> None:
    """文件名里的路径穿越部分必须被剥离，不能写到 uploads 目录之外。"""
    r = await auth_client.post(
        "/api/v1/documents",
        files={"file": ("../../etc/passwd.txt", b"traversal attempt", "text/plain")},
    )
    assert r.status_code == 202
    listed = (await auth_client.get("/api/v1/documents")).json()
    assert listed[0]["filename"] == "passwd.txt"
