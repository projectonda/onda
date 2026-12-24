"""M3 pages: projects and "Cosa so di te" (docs/v0.3-m3.md, 3.4)."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from onda.config import OndaSettings
from onda.interview import Interview
from onda.memory import MemoryStore
from onda.node import Node
from onda.profile import ProfileStore
from onda.projects import ProjectStore
from onda.web import WebUI
from onda.web.app import load_static
from onda.web.memory import MemoryService

from .test_web_chat import FAST, _client, _login, settings

API = "/api/memory"


@pytest.fixture
async def page(tmp_path: Path) -> AsyncIterator[tuple[httpx.AsyncClient, MemoryService]]:
    s = settings(tmp_path, web_enabled=True, llm_backend="echo")
    service = MemoryService(ProjectStore(s.memory_path), Interview(ProfileStore(s.profile_path)))
    web = WebUI(s, hasher=FAST, memory=service)
    async with _client(web) as c:
        await _login(c, web)
        yield c, service
    web.close()


async def _ok(c: httpx.AsyncClient, path: str, body: dict[str, Any] | None = None) -> Any:
    r = await (c.get(API + path) if body is None else c.post(API + path, json=body))
    assert r.status_code == 200, r.text
    return r.json()


ROUTES = [
    ("GET", "/projects"),
    ("POST", "/projects"),
    ("GET", "/projects/1"),
    ("POST", "/projects/1"),
    ("POST", "/projects/1/delete"),
    ("GET", "/about"),
    ("POST", "/entries"),
    ("POST", "/entries/1/correct"),
    ("POST", "/entries/1/move"),
    ("POST", "/entries/1/delete"),
    ("POST", "/notes/1/delete"),
    ("POST", "/answers/name/delete"),
]


@pytest.mark.trio
async def test_every_route_needs_login_and_a_service(tmp_path: Path) -> None:
    web = WebUI(settings(tmp_path, web_enabled=True, llm_backend="echo"), hasher=FAST)
    served = {(m, r.path) for r in web.app.app.routes for m in r.methods if r.path.startswith(API)}
    assert len(served - {("HEAD", p) for _, p in served}) == len(ROUTES)  # none forgotten here
    async with _client(web) as c:
        for status, error in ((401, "not_logged_in"), (503, "memory_unavailable")):
            for method, path in ROUTES:
                r = await c.request(method, API + path, json={} if method == "POST" else None)
                assert (r.status_code, r.json()["error"]) == (status, error), path
            if status == 401:
                await _login(c, web)
    web.close()


@pytest.mark.trio
async def test_another_site_cannot_change_anything(page: tuple[httpx.AsyncClient, MemoryService]) -> None:
    c, service = page
    p = service.store.add_project("Orto")
    evil = {"origin": "http://attacker.example", "content-type": "application/json"}
    assert (await c.post(f"{API}/projects/{p.id}/delete", content="{}", headers=evil)).status_code == 403
    form = {"content-type": "application/x-www-form-urlencoded"}
    assert (await c.post(f"{API}/projects/{p.id}/delete", content="", headers=form)).status_code == 415
    assert service.store.projects() == [p]


@pytest.mark.trio
async def test_a_project_from_the_page(page: tuple[httpx.AsyncClient, MemoryService]) -> None:
    c, _ = page
    assert await _ok(c, "/projects") == {"projects": []}
    orto = (await _ok(c, "/projects", {"name": " Orto ", "description": ""}))["id"]
    film = (await _ok(c, "/projects", {"name": "Film", "description": "porto"}))["id"]

    source = (await _ok(c, "/entries", {
        "project_id": orto, "kind": "web", "content": "Basilico all'ombra", "url": "https://a.example/b",
    }))["id"]
    await _ok(c, "/entries", {
        "project_id": orto, "kind": "tried", "content": "All'ombra", "outcome": "fails", "url": "ignored",
    })
    await _ok(c, f"/entries/{source}/correct", {"content": "Basilico al sole"})

    shown = await _ok(c, f"/projects/{orto}")
    assert shown["project"]["name"] == "Orto"
    new, tried, old = shown["entries"]  # newest first
    assert (new["kind"], new["links"]) == (
        "stated", [{"type": "contradicts", "of": True, "content": "Basilico all'ombra"}],
    )
    assert (tried["outcome"], tried["url"]) == ("fails", None)
    assert (old["state"], old["links"][0]["of"]) == ("corrected", False)

    await _ok(c, f"/entries/{new['id']}/move", {"project_id": film})
    await _ok(c, f"/projects/{orto}", {"name": "Orto", "description": "balcone", "status": "done"})
    listed = (await _ok(c, "/projects"))["projects"]
    assert [(p["name"], p["entries"], p["status"]) for p in listed] == [("Film", 1, "active"), ("Orto", 2, "done")]

    await _ok(c, f"/entries/{tried['id']}/delete", {})
    await _ok(c, f"/projects/{orto}/delete", {})
    assert [p["name"] for p in (await _ok(c, "/projects"))["projects"]] == ["Film"]


@pytest.mark.trio
@pytest.mark.parametrize(
    ("path", "body", "status", "error"),
    [
        ("/projects", {}, 400, "project_refused"),
        ("/projects", {"name": " ", "description": ""}, 400, "project_refused"),
        ("/projects", {"name": "x", "description": "y" * 501}, 400, "project_refused"),
        ("/projects", {"name": "ÒRTO", "description": ""}, 400, "project_exists"),
        ("/projects", {"name": "x\u0000", "description": ""}, 400, "project_refused"),
        ("/projects/1", {"name": "Orto", "description": "", "status": "lost"}, 400, "project_refused"),
        ("/projects/9", {"name": "x", "description": "", "status": "done"}, 404, "not_there"),
        ("/projects/9/delete", {}, 404, "not_there"),
        (f"/projects/{10**30}/delete", {}, 404, "not_there"),
        ("/entries", {"kind": "stated", "content": ""}, 400, "entry_text"),
        ("/entries", {"kind": "stated", "content": "x" * 501}, 400, "entry_text"),
        ("/entries", {"kind": "stated", "content": "\ud800"}, 400, "entry_text"),
        ("/entries", {"kind": "stated", "content": "x", "project_id": 9}, 404, "not_there"),
        ("/entries", {"kind": "stated", "content": "x", "project_id": True}, 400, "entry_refused"),
        ("/entries", {"kind": "tried", "content": "x"}, 400, "entry_refused"),
        ("/entries", {"kind": "web", "content": "x", "url": "javascript:alert(1)"}, 400, "bad_url"),
        ("/entries", {"kind": "web", "content": "x", "url": "https://a.example/ b"}, 400, "bad_url"),
        ("/entries/9/correct", {"content": "x"}, 404, "not_there"),
        ("/entries/9/move", {"project_id": None}, 404, "not_there"),
        ("/entries/9/delete", {}, 404, "not_there"),
        ("/notes/9/delete", {}, 404, "not_there"),
        ("/answers/nothing/delete", {}, 404, "not_there"),
    ],
)
async def test_refusals(
    page: tuple[httpx.AsyncClient, MemoryService], path: str, body: dict[str, Any], status: int, error: str
) -> None:
    c, service = page
    service.store.add_project("Orto")
    r = await c.post(API + path, content=json.dumps(body), headers={"content-type": "application/json"})
    assert (r.status_code, r.json()["error"]) == (status, error)
    assert service.store.entries() == []
    assert f"err.{error}" in json.loads(load_static()["i18n.json"])["it"]


@pytest.mark.trio
async def test_what_onda_knows_about_the_owner(page: tuple[httpx.AsyncClient, MemoryService]) -> None:
    c, service = page
    service.interview.answer("name", "Nomesegreto")
    notes = MemoryStore(service.store.path)
    note = notes.remember("Notasegreta sul treno")
    await _ok(c, "/entries", {"kind": "stated", "content": "Sono vegano"})

    about = await _ok(c, "/about")
    assert [(a["id"], a["value"]) for a in about["answers"]][:2] == [("name", "Nomesegreto"), ("address_as", None)]
    assert [e["content"] for e in about["entries"]] == ["Sono vegano"]
    assert [n["content"] for n in about["notes"]] == ["Notasegreta sul treno"]

    await _ok(c, "/answers/name/delete", {})
    await _ok(c, f"/notes/{note.id}/delete", {})
    about = await _ok(c, "/about")
    assert about["notes"] == [] and about["answers"][0]["value"] is None
    assert notes.context_for_prompt(8000) == ""  # nor for other nodes
    notes.close()
    # Overwritten in the files, not only hidden.
    assert b"segret" not in service.store.path.read_bytes()
    assert b"segret" not in service.interview.store.path.read_bytes()


@pytest.mark.trio
async def test_a_deleted_note_stays_out_of_the_prompt(page: tuple[httpx.AsyncClient, MemoryService]) -> None:
    _, service = page
    notes = MemoryStore(service.store.path)
    note = notes.remember("vado a Lisbona")
    notes.close()
    talk = service.store.start_conversation("x").id
    service.store.add_message(talk, "user", "A maggio vado a Lisbona.")
    service.delete_note(note.id)
    assert service.store.prompt_messages(talk) == []


@pytest.mark.trio
async def test_the_disk_is_read_in_a_worker_thread(
    page: tuple[httpx.AsyncClient, MemoryService], monkeypatch: pytest.MonkeyPatch
) -> None:
    c, service = page
    seen: list[int] = []
    monkeypatch.setattr(service, "projects", lambda: seen.append(threading.get_ident()) or {})
    await _ok(c, "/projects")
    assert seen != [threading.get_ident()]


def test_node_builds_the_pages_only_with_the_web_ui(tmp_path: Path) -> None:
    for i, (web, on) in enumerate([(True, True), (True, False), (False, True)]):
        s = OndaSettings(
            home_dir=tmp_path / str(i), name="n", web_enabled=web, web_memory_enabled=on, llm_backend="echo"
        )
        node = Node(s)
        assert (node.web is not None and node.web.memory is not None) is (web and on)
        # A node without the pages keeps the older file as it is.
        assert node.memory.schema_version() == (2 if web and on else 1)
        if node.web is not None:
            node.web.close()


def test_the_page_has_its_texts() -> None:
    static = load_static()
    texts = json.loads(static["i18n.json"])["it"]
    js = static["app.js"].decode()
    built = {
        "memory.kind_": ("web", "tried", "stated", "decision"),
        "memory.outcome_": ("works", "fails", "partial"),
        "memory.status_": ("active", "paused", "done"),
        "memory.link_": tuple(k + b for k in ("based_on", "contradicts", "leads_to") for b in ("", "_back")),
    }
    for prefix, values in built.items():
        assert f'"{prefix}"' in js
        assert {prefix + v for v in values} <= set(texts)
    used = set(re.findall(r'"(memory\.[a-z_]+[a-z])"', js))
    assert used <= set(texts), used - set(texts)
