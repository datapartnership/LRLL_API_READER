import asyncio
import base64
import json
import time
from pathlib import Path

import httpx
import pytest

from ddplrll_reader import Settings
from ddplrll_reader import downloader as downloader_module
from ddplrll_reader.client import merge_responses
from ddplrll_reader.downloader import download_files_and_rewrite, rebase_url
from ddplrll_reader.token_refresh import BearerAuth, TokenExpiredError, TokenProvider


def jwt(exp_offset: float, name: str = "u") -> str:
    claims = {"exp": int(time.time() + exp_offset), "name": name}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"e30.{payload}.sig"


def settings_with_token_file(tmp_path: Path, token: str) -> Settings:
    token_file = tmp_path / "tokens.json"
    token_file.write_text(json.dumps({"access_token": token}))
    return Settings(_env_file=None, api_token="", token_file=str(token_file))


def write_token(settings: Settings, token: str) -> None:
    Path(settings.token_file).write_text(json.dumps({"access_token": token}))


def api_accepting(token: str, seen: list[str]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization", "")
        seen.append(auth)
        return httpx.Response(200 if auth == f"Bearer {token}" else 401, text="ok")

    return httpx.MockTransport(handler)


def test_rejected_token_prompts_once_for_concurrent_requests_and_retries(tmp_path):
    old, fresh = jwt(3600, "old"), jwt(3600, "fresh")
    settings = settings_with_token_file(tmp_path, old)
    prompts = []

    def prompt(message):
        prompts.append(message)
        write_token(settings, fresh)

    auth = BearerAuth(TokenProvider(settings, interactive=True, prompt=prompt))
    seen: list[str] = []

    async def go():
        async with httpx.AsyncClient(transport=api_accepting(fresh, seen), auth=auth) as client:
            return await asyncio.gather(*(client.get(f"https://api.test/{i}") for i in range(3)))

    responses = asyncio.run(go())

    assert [r.status_code for r in responses] == [200, 200, 200]
    assert len(prompts) == 1


def test_expired_token_is_replaced_before_the_request_is_sent(tmp_path):
    fresh = jwt(3600, "fresh")
    settings = settings_with_token_file(tmp_path, jwt(-60, "expired"))
    auth = BearerAuth(
        TokenProvider(settings, interactive=True, prompt=lambda _: write_token(settings, fresh))
    )
    seen: list[str] = []

    async def go():
        async with httpx.AsyncClient(transport=api_accepting(fresh, seen), auth=auth) as client:
            return await client.get("https://api.test/")

    assert asyncio.run(go()).status_code == 200
    assert seen == [f"Bearer {fresh}"]


def test_non_interactive_run_fails_with_clear_error(tmp_path):
    settings = settings_with_token_file(tmp_path, jwt(3600))
    auth = BearerAuth(TokenProvider(settings, interactive=False))

    async def go():
        async with httpx.AsyncClient(transport=api_accepting("other", []), auth=auth) as client:
            await client.get("https://api.test/")

    with pytest.raises(TokenExpiredError, match="tokens.json"):
        asyncio.run(go())


def test_rebase_url_swaps_only_the_origin_of_api_urls():
    assert (
        rebase_url("https://internal.azurewebsites.net/api/files/file-1?x=1", "https://public.example/")
        == "https://public.example/api/files/file-1?x=1"
    )
    assert rebase_url("https://public.example/api/files/a", "https://public.example") == (
        "https://public.example/api/files/a"
    )
    assert rebase_url("https://cdn.example/other/a", "https://public.example") == "https://cdn.example/other/a"


def test_downloads_skip_recorded_files_and_use_the_configured_host(tmp_path, monkeypatch):
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(200, content=b"audio", headers={"content-type": "audio/wav"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        downloader_module.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )

    files_dir = tmp_path / "files"
    files_dir.mkdir()
    earlier = files_dir / "a.wav"
    earlier.write_bytes(b"old")
    data = {
        "@graph": [
            {
                "distribution": [
                    {"@id": f"file-{n}", "sc:name": f"{n}.wav", "sc:contentUrl": f"https://internal/api/files/file-{n}"}
                    for n in ("a", "b")
                ]
            }
        ]
    }
    manifest = {"file-a": str(earlier)}

    result = asyncio.run(
        download_files_and_rewrite(
            data, files_dir=files_dir, api_base_url="https://public.example", manifest=manifest
        )
    )

    assert requested == ["https://public.example/api/files/file-b"]
    urls = [fo["sc:contentUrl"] for fo in result["@graph"][0]["distribution"]]
    assert urls == [str(earlier), str(files_dir / "b.wav")]
    assert earlier.read_bytes() == b"old"
    assert set(manifest) == {"file-a", "file-b"}


def test_merge_responses_combines_batches_of_the_same_collection():
    def response(*ids):
        return {"@graph": [{"@id": "col-1", "distribution": [{"@id": i} for i in ids]}]}

    merged = merge_responses([response("f1", "f2"), {"message": "No files matched"}, response("f3")])

    assert [fo["@id"] for fo in merged["@graph"][0]["distribution"]] == ["f1", "f2", "f3"]
    assert merged["samplingInfo"]["returned"] == 3
