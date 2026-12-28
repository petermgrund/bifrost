import asyncio
from dataclasses import replace
import copy
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from bifrost.core.clients.gramps import GrampsClient
from bifrost.core.clients.paperless import PaperlessError
from bifrost.core.config import TRANSLATION_MARKER as TRANSLATION_DELIMITER
from bifrost.core.config import GeminiConfig, SyncPaperlessConfig
from bifrost.modules import sync_paperless
from bifrost.modules.sync_paperless import (
    build_gramps_date,
    dates_equal,
    format_gramps_date,
    split_transcription,
)
from bifrost.web.routes import sync as sync_routes


def _doc(created="1947-03-12", doc_id=42):
    return {"id": doc_id, "created": created, "title": "Test doc"}


def test_date_optin_requires_qualifier():
    assert build_gramps_date(_doc(), None) is None


def test_date_exact():
    d = build_gramps_date(_doc(), "Exact")
    assert d["dateval"] == [12, 3, 1947, False]
    assert d["modifier"] == 0 and d["quality"] == 0
    assert format_gramps_date(d) == "1947-03-12"


def test_date_circa():
    d = build_gramps_date(_doc(), "Circa")
    assert d["modifier"] == 3
    assert d["dateval"] == [12, 3, 1947, False]
    assert format_gramps_date(d) == "About 1947-03-12"


def test_date_before_after():
    assert build_gramps_date(_doc(), "Before")["modifier"] == 1
    assert build_gramps_date(_doc(), "After")["modifier"] == 2


def test_date_year_only():
    d = build_gramps_date(_doc(), "Year only")
    assert d["dateval"] == [0, 0, 1947, False]
    assert format_gramps_date(d) == "1947"


def test_date_decade_rounds_down_and_estimates():
    d = build_gramps_date(_doc(), "Decade only")
    assert d["dateval"] == [0, 0, 1940, False]
    assert d["quality"] == 1
    assert format_gramps_date(d) == "Est. 1940"


def test_date_to_from_and_unknown_skip():
    assert build_gramps_date(_doc(), "To/from") is None
    assert build_gramps_date(_doc(), "Sometime") is None


def test_date_missing_created():
    assert build_gramps_date({"id": 1}, "Exact") is None


def test_dates_equal():
    a = {"dateval": [1, 2, 1900, False], "modifier": 0, "quality": 0}
    assert dates_equal(a, dict(a))
    assert not dates_equal(a, {**a, "modifier": 3})
    assert dates_equal(None, {})
    assert not dates_equal(a, None)


def test_split_transcription_no_delimiter():
    assert split_transcription("Kära Maria, ...", TRANSLATION_DELIMITER) == ("Kära Maria, ...", None)


def test_split_transcription_with_translation():
    content = f"Kära Maria\n\n{TRANSLATION_DELIMITER}\n\nDear Maria"
    tx, tl = split_transcription(content, TRANSLATION_DELIMITER)
    assert tx == "Kära Maria"
    assert tl == "Dear Maria"


def test_split_transcription_empty_translation():
    tx, tl = split_transcription(f"Text\n{TRANSLATION_DELIMITER}\n  ", TRANSLATION_DELIMITER)
    assert tx == "Text"
    assert tl is None


# ---- fakes

DOC_TAG, IMG_TAG, TX_TAG, OCR_TAG = 1, 2, 43, 5
CFG = SyncPaperlessConfig(sync_tags=("doc", "img"), gramps_id_field_id=12, gramps_url_field_id=14,
                          transcription_tag_id=TX_TAG, public_url="http://p",
                          gramps_public_url="http://g")
LOCAL_CFG = replace(CFG, local_url="http://gda.local:8010", gramps_local_url="http://gda.local:81",
                    local_url_field_id=32)


class Paperless:
    def __init__(self, docs, missing=()):
        self.docs = docs
        self.calls = []
        self.missing = set(missing)
        self.metadata = {}
        self.gate = None
        self.fields = {}
        self.content = {}
        self.tags = {}
        self.patches = []

    async def resolve_tag_id(self, name):
        return {"doc": DOC_TAG, "img": IMG_TAG, "Gemini OCR": OCR_TAG}.get(name)

    async def list_documents_by_tags(self, ids):
        self.calls.append("list")
        return [d for d in self.docs if set(ids) & set(d.get("tags", []))]

    async def list_documents_by_tag(self, tag_id):
        self.calls.append("list_tx")
        return [d for d in self.docs if tag_id in d.get("tags", [])]

    async def get_document(self, doc_id):
        self.calls.append(("get", doc_id))
        if self.gate is not None:
            await self.gate.wait()
        if doc_id in self.missing:
            raise PaperlessError(f"GET /api/documents/{doc_id}/ → 404", 404)
        return copy.deepcopy(next(d for d in self.docs if d["id"] == doc_id))

    async def get_document_metadata(self, doc_id):
        return self.metadata.get(doc_id) or {"media_filename": f"{doc_id:07d}.pdf", "original_checksum": "c"}

    async def patch_custom_fields(self, doc_id, cfs):
        self.patches.append((doc_id, cfs))
        self.fields[doc_id] = cfs
        for d in self.docs:
            if d["id"] == doc_id:
                d["custom_fields"] = cfs

    async def resolve_custom_field_options(self, fid):
        return {}

    async def download_original(self, doc_id):
        return b"%PDF-1.4", "application/pdf"

    async def patch_content(self, doc_id, content):
        self.content[doc_id] = content
        for d in self.docs:
            if d["id"] == doc_id:
                d["content"] = content

    async def patch_tags(self, doc_id, tag_ids):
        self.tags[doc_id] = tag_ids
        for d in self.docs:
            if d["id"] == doc_id:
                d["tags"] = list(tag_ids)


class Gramps:
    def __init__(self, media=None):
        self.media = media or {}
        self.notes = {}
        self.created = []
        self.updated = []
        self.updated_notes = []
        self.listings = 0
        self.unreadable = set()

    async def list_media_gramps_ids(self):
        self.listings += 1
        return set(self.media)

    async def list_media(self, keys=None):
        return [copy.deepcopy(m) for m in self.media.values()]

    async def create_media(self, obj):
        self.media[obj["gramps_id"]] = obj
        self.created.append(obj)

    async def get_media_by_gramps_id(self, gid, backlinks=False, notes=False):
        found = self.media.get(gid)
        if found is None:
            return None
        found = copy.deepcopy(found)
        if notes:
            found["extended"] = {"notes": [self.notes[h] for h in found.get("note_list") or [] if h in self.notes]}
        return found

    async def update_media(self, handle, obj):
        self.updated.append(obj)
        self.media[obj["gramps_id"]] = obj

    async def media_md5(self, handle):
        media = next((m for m in self.media.values() if m.get("handle") == handle), None)
        if media and media.get("path") in self.unreadable:
            raise RuntimeError("404 file not found")
        return f"md5-{handle}"

    store_checksum = GrampsClient.store_checksum

    async def _paged(self, path, keys=None):
        return [{"gramps_id": n["gramps_id"]} for n in self.notes.values()]

    async def create_note(self, obj):
        self.notes[obj["handle"]] = obj

    async def update_note(self, handle, obj):
        self.notes[handle] = obj
        self.updated_notes.append(obj)

    async def get_media_backlinks(self, handle):
        return {}


def synced(gramps, doc_id=1, gid="DOC111", title="Letter", tags=(DOC_TAG,), content=None, notes=(), local=False):
    """A document already in Gramps, with the notes it has; local adds the Local URLs LOCAL_CFG wants"""
    media = {"gramps_id": gid, "handle": f"h-{gid}", "desc": title, "path": f"paperless/{doc_id:07d}.pdf",
             "mime": "application/pdf", "checksum": f"md5-h-{gid}", "note_list": [],
             "attribute_list": [{"type": "Paperless ID", "value": str(doc_id)}, {"type": "Object ID", "value": gid}]}
    for handle, kind, text in notes:
        gramps.notes[handle] = {"handle": handle, "gramps_id": f"N{len(gramps.notes) + 1:04d}", "type": kind,
                                "text": {"string": text}}
        media["note_list"].append(handle)
    gramps.media[gid] = media
    doc = {"id": doc_id, "title": title, "tags": list(tags),
           "custom_fields": [{"field": 12, "value": gid}, {"field": 14, "value": f"http://g/media/{gid}"}]}
    if local:
        media["attribute_list"].append(
            {"type": "Local URL", "value": f"http://gda.local:8010/documents/{doc_id}/details"})
        doc["custom_fields"].append({"field": 32, "value": f"http://gda.local:81/media/{gid}"})
    if content is not None:
        doc["content"] = content
    return doc


def run(paperless, gramps, apply=True, cfg=CFG, **kw):
    async def collect():
        return [e async for e in sync_paperless.sync(paperless, gramps, cfg, apply=apply, **kw)]
    return asyncio.run(collect())


def items(events, entity=None):
    return [e for e in events if e.kind == "item" and (entity is None or e.entity == entity)]


def summary(events):
    return next(e for e in events if e.kind == "summary").data


def note_types(gramps, gid):
    return sorted(gramps.notes[h]["type"] for h in gramps.media[gid]["note_list"])


# ---- creating

class TestCreate:

    def test_a_tagged_document_gets_a_code_the_fields_and_a_checksum(self):
        gramps = Gramps()
        paperless = Paperless([{"id": 3, "title": "New", "tags": [DOC_TAG], "custom_fields": []}])
        events = run(paperless, gramps)
        (created,) = items(events)
        assert created.action == "created" and created.source_id == "3"
        media = gramps.media[created.gramps_id]
        assert (media["desc"], media["path"], media["mime"]) == ("New", "paperless/0000003.pdf", "application/pdf")
        assert media["checksum"] == f"md5-{media['handle']}"
        assert [(a["type"], a["value"]) for a in media["attribute_list"]] == [
            ("Paperless URL", "http://p/documents/3/details"), ("Paperless ID", "3"),
            ("Object ID", created.gramps_id)]
        assert created.data["cols"] == {"Object ID": "new"}
        assert paperless.patches == [(3, [{"field": 12, "value": created.gramps_id},
                                          {"field": 14, "value": f"http://g/media/{created.gramps_id}"}])]
        assert summary(events)["created"] == 1

    def test_preview_writes_nothing(self):
        gramps = Gramps()
        paperless = Paperless([{"id": 3, "title": "New", "tags": [DOC_TAG], "custom_fields": []}])
        events = run(paperless, gramps, apply=False)
        assert [e.action for e in items(events)] == ["would_create"]
        assert gramps.media == {} and paperless.fields == {} and gramps.listings == 0

    def test_a_new_code_avoids_live_and_paperless_field_codes(self, script_ids):
        gramps = Gramps()
        synced(gramps, doc_id=1, gid="MNTD22")
        docs = [{"id": 1, "title": "Synced", "tags": [DOC_TAG], "custom_fields": [{"field": 12, "value": "MNTD22"}]},
                {"id": 3, "title": "New", "tags": [DOC_TAG], "custom_fields": []},
                {"id": 2, "title": "Typed", "tags": [DOC_TAG], "custom_fields": [{"field": 12, "value": "PPRK22"}]}]
        script_ids("MNTD22", "PPRK22", "FRESH2")
        events = run(Paperless(docs), gramps)
        created = {e.source_id: e.gramps_id for e in items(events) if e.action == "created"}
        assert created == {"2": "PPRK22", "3": "FRESH2"}

    def test_a_code_typed_into_the_field_is_used(self):
        gramps = Gramps()
        doc = {"id": 2, "title": "Typed", "tags": [DOC_TAG], "custom_fields": [{"field": 12, "value": " pprk-22 "}]}
        events = run(Paperless([doc]), gramps)
        (created,) = items(events)
        assert created.gramps_id == "PPRK22" and "PPRK22" in gramps.media
        assert [cf["value"] for cf in doc["custom_fields"]] == ["PPRK22", "http://g/media/PPRK22"]

    @pytest.mark.parametrize("code,msg", [("ABCDEI", "contains I"), ("TYPED2", "Paperless document 9")])
    def test_a_typed_code_that_may_not_be_used_is_a_failed_row(self, code, msg):
        gramps = Gramps()
        docs = [{"id": 2, "title": "Typed", "tags": [DOC_TAG], "custom_fields": [{"field": 12, "value": code}]},
                {"id": 9, "title": "Other", "tags": [DOC_TAG], "custom_fields": [{"field": 12, "value": "TYPED2"}]}]
        events = run(Paperless(docs[:1] + (docs[1:] if code == "TYPED2" else [])), gramps)
        failed = [e for e in items(events) if e.action == "failed" and e.source_id == "2"]
        assert len(failed) == 1 and msg in failed[0].detail
        assert code not in gramps.media and summary(events)["errors"] >= 1

    def test_a_file_gramps_cannot_read_is_a_failed_row(self):
        gramps = Gramps()
        gramps.unreadable.add("paperless/0000003.pdf")
        events = run(Paperless([{"id": 3, "title": "New", "tags": [DOC_TAG], "custom_fields": []}]), gramps)
        assert [e.action for e in items(events)] == ["created", "failed"]
        assert "could not read its file" in items(events)[1].detail

    def test_selected_keys_limit_an_apply(self):
        docs = [{"id": 1, "title": "One", "custom_fields": [], "tags": [DOC_TAG]},
                {"id": 2, "title": "Two", "custom_fields": [], "tags": [DOC_TAG]}]
        gramps = Gramps()
        events = run(Paperless(docs), gramps, selected={"doc:2"})
        assert [(e.action, e.source_id) for e in items(events)] == [("created", "2")]
        assert summary(events)["created"] == 1 and len(gramps.media) == 1


# ---- documents already in Gramps

class TestUpdate:

    def test_an_unchanged_document_is_quiet(self):
        gramps = Gramps()
        events = run(Paperless([synced(gramps)]), gramps)
        assert items(events) == [] and gramps.updated == []
        assert summary(events)["skipped"] == 0 and summary(events)["created"] == 0

    def test_a_new_paperless_version_repoints_the_file_and_refreshes_the_checksum(self):
        gramps = Gramps()
        paperless = Paperless([synced(gramps)])
        paperless.metadata[1] = {"media_filename": "0000001_v2.pdf", "original_checksum": "v2"}
        preview = run(paperless, gramps, apply=False)
        assert [e.data["cols"] for e in items(preview)] == [
            {"version": "paperless/0000001.pdf → paperless/0000001_v2.pdf"}]
        events = run(paperless, gramps)
        (ev,) = items(events)
        assert ev.action == "updated" and ev.data["cols"]["checksum"] == "updated"
        media = gramps.media["DOC111"]
        assert (media["path"], media["checksum"]) == ("paperless/0000001_v2.pdf", "md5-h-DOC111")
        assert summary(events)["versions_updated"] == 1
        assert items(run(paperless, gramps)) == []

    def test_an_unreadable_new_version_is_retried_on_the_next_run(self):
        gramps = Gramps()
        paperless = Paperless([synced(gramps)])
        paperless.metadata[1] = {"media_filename": "0000001_v2.pdf", "original_checksum": "v2"}
        gramps.unreadable.add("paperless/0000001_v2.pdf")
        events = run(paperless, gramps)
        assert [e.action for e in items(events)] == ["failed"]
        assert gramps.media["DOC111"]["checksum"] == ""
        gramps.unreadable.clear()
        events = run(paperless, gramps)
        assert [e.data["cols"] for e in items(events)] == [{"checksum": "missing"}]
        assert gramps.media["DOC111"]["checksum"] == "md5-h-DOC111"

    def test_the_title_follows_paperless(self):
        gramps = Gramps()
        doc = synced(gramps)
        doc["title"] = "Letter, 1931"
        events = run(Paperless([doc]), gramps)
        (ev,) = items(events, "media")
        assert ev.data["cols"] == {"title": "'Letter' → 'Letter, 1931'"}
        assert gramps.media["DOC111"]["desc"] == "Letter, 1931" and summary(events)["titles_updated"] == 1

    def test_progress_events_bracket_the_run(self):
        gramps = Gramps()
        events = run(Paperless([synced(gramps), synced(gramps, doc_id=2, gid="DOC222")]), gramps)
        progress = [e for e in events if e.kind == "progress"]
        assert {e.detail for e in progress} == {"Checking documents"}
        assert progress[0].data["done"] == 0 and progress[-1].data == {"done": 2, "total": 2, "percent": 100}


# ---- transcriptions

class TestTranscriptions:

    def test_a_new_document_gets_its_transcription_and_translation(self):
        gramps = Gramps()
        doc = {"id": 1133, "title": "Death index", "custom_fields": [], "tags": [DOC_TAG, TX_TAG],
               "content": f"Siggerud\n{TRANSLATION_DELIMITER}\nSiggerud (en)"}
        events = run(Paperless([doc]), gramps)
        assert [(e.entity, e.action) for e in items(events)] == [("doc", "created"), ("note", "created")]
        assert items(events)[0].data["cols"] == {"transcription": "new", "translation": "new", "Object ID": "new"}
        (media,) = gramps.media.values()
        assert note_types(gramps, media["gramps_id"]) == ["Transcription", "Translation"]
        assert summary(events)["created"] == 1 and summary(events)["tx_created"] == 1

    def test_notes_that_match_the_text_are_left_alone(self):
        gramps = Gramps()
        doc = synced(gramps, tags=(DOC_TAG, TX_TAG), content=" Kära Maria ",
                     notes=[("n-tx", "Transcription", "Kära Maria")])
        events = run(Paperless([doc]), gramps)
        assert items(events) == [] and gramps.updated == [] and gramps.updated_notes == []

    def test_changed_text_rewrites_the_note_and_a_new_translation_is_added(self):
        gramps = Gramps()
        doc = synced(gramps, tags=(DOC_TAG, TX_TAG), content=f"Kära mor\n{TRANSLATION_DELIMITER}\nDear mother",
                     notes=[("n-tx", "Transcription", "Kära Maria")])
        preview = run(Paperless([doc]), gramps, apply=False)
        assert [(e.action, e.data["cols"]) for e in items(preview)] == [
            ("would_update", {"transcription": "modified", "translation": "new"})]
        events = run(Paperless([doc]), gramps)
        assert [e.action for e in items(events)] == ["updated"]
        assert gramps.notes["n-tx"]["text"]["string"] == "Kära mor"
        assert note_types(gramps, "DOC111") == ["Transcription", "Translation"]
        assert summary(events)["tx_updated"] == 1

    def test_a_transcription_tagged_document_without_a_sync_tag_still_gets_notes(self):
        gramps = Gramps()
        doc = synced(gramps, tags=(TX_TAG,), content="Text")
        events = run(Paperless([doc]), gramps)
        assert [(e.entity, e.action) for e in items(events)] == [("note", "created")]
        assert note_types(gramps, "DOC111") == ["Transcription"]

    def test_no_text_yet_is_announced_at_creation(self):
        doc = {"id": 5, "title": "Scan", "custom_fields": [], "tags": [DOC_TAG, TX_TAG], "content": ""}
        events = run(Paperless([doc]), Gramps(), apply=False)
        assert items(events)[0].data["cols"] == {"transcription": "tagged, no text yet", "Object ID": "new"}


# ---- one document at a time

class TestDocIds:

    def test_the_documents_are_fetched_and_nothing_listed(self):
        gramps = Gramps()
        docs = [synced(gramps), {"id": 2, "title": "Other", "tags": [DOC_TAG], "custom_fields": []}]
        paperless = Paperless(docs)
        events = run(paperless, gramps, doc_ids=[1])
        assert paperless.calls == [("get", 1)] and gramps.listings == 0
        assert items(events) == [] and summary(events)["created"] == 0

    def test_a_tagged_document_without_an_id_is_created(self):
        gramps = Gramps()
        paperless = Paperless([{"id": 3, "title": "New", "tags": [DOC_TAG], "custom_fields": []}])
        events = run(paperless, gramps, doc_ids=[3])
        assert [e.source_id for e in items(events) if e.action == "created"] == ["3"]
        assert paperless.calls == [("get", 3)] and gramps.listings == 1

    def test_a_document_without_a_tag_is_left_alone(self):
        gramps = Gramps()
        paperless = Paperless([{"id": 5, "title": "Receipt", "tags": [9], "custom_fields": []}])
        events = run(paperless, gramps, doc_ids=[5])
        assert [e.detail for e in events if e.kind == "started"] == ["document #5 is not tagged for Gramps"]
        assert not any(summary(events).values()) and not gramps.media

    def test_a_missing_document_is_an_error_event(self):
        events = run(Paperless([], missing={7}), Gramps(), doc_ids=[7])
        assert [e.kind for e in events] == ["error", "summary"]
        assert events[0].source_id == "7" and "not found" in events[0].detail

    def test_other_paperless_errors_still_raise(self):
        class Down(Paperless):
            async def get_document(self, doc_id):
                raise PaperlessError("GET /api/documents/7/ → 502", 502)

        with pytest.raises(PaperlessError):
            run(Down([]), Gramps(), doc_ids=[7])

    def test_a_document_created_this_run_gets_its_transcription(self):
        gramps = Gramps()
        doc = {"id": 1133, "title": "Death index", "custom_fields": [], "tags": [DOC_TAG, TX_TAG],
               "content": "Siggerud"}
        paperless = Paperless([doc])
        events = run(paperless, gramps, doc_ids=[1133])
        assert summary(events)["created"] == 1 and summary(events)["tx_created"] == 1
        assert paperless.calls == [("get", 1133)] and len(gramps.notes) == 1


# ---- the webhook

WEBHOOK = "/sync/api/paperless/webhook"
TOKEN = {"X-Bifrost-Token": "s3cret"}


class FakeGemini:
    configured = True

    async def transcribe(self, data, mime, prompt, thinking_budget):
        return "Transcribed text"


def make_app(paperless, gramps=None, token="s3cret", ocr_tag=""):
    app = FastAPI()
    app.include_router(sync_routes.router)
    app.state.paperless = paperless
    app.state.gramps = gramps or Gramps()
    app.state.gemini = FakeGemini()
    app.state.caches = {}
    app.state.cfg = SimpleNamespace(
        sync_paperless=SyncPaperlessConfig(sync_tags=("doc",), gramps_id_field_id=12, gramps_url_field_id=14,
                                           transcription_tag_id=TX_TAG, webhook_token=token, ocr_tag=ocr_tag),
        gemini=GeminiConfig())
    return app


def call(app, method, url, **kw):
    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://bifrost") as client:
            resp = await client.request(method, url, **kw)
        await asyncio.gather(*getattr(app.state, "webhook_tasks", ()))
        return resp
    return asyncio.run(go())


class TestWebhook:

    def test_off_without_a_token(self):
        paperless = Paperless([])
        r = call(make_app(paperless, token=""), "POST", WEBHOOK, headers=TOKEN, json={"doc_id": "1"})
        assert r.status_code == 404 and paperless.calls == []

    def test_rejects_a_missing_or_wrong_token(self):
        paperless = Paperless([])
        app = make_app(paperless)
        assert call(app, "POST", WEBHOOK, json={"doc_id": "1"}).status_code == 403
        assert call(app, "POST", WEBHOOK, json={"doc_id": "1"},
                    headers={"X-Bifrost-Token": "nope"}).status_code == 403
        assert paperless.calls == []

    @pytest.mark.parametrize("kw", [
        {"json": {"doc_id": "1"}}, {"json": {"id": 1}},
        {"data": {"doc_id": "1"}}, {"params": {"doc_id": "1"}}, {"params": {"id": "1"}},
        {"data": {"doc_id": "1"}, "files": {"file": ("a.pdf", b"%PDF-1.4", "application/pdf")}},
    ])
    def test_queues_the_document_from_json_form_or_query(self, kw):
        gramps = Gramps()
        paperless = Paperless([synced(gramps)])
        r = call(make_app(paperless, gramps), "POST", WEBHOOK, headers=TOKEN, **kw)
        assert r.status_code == 202 and r.json() == {"doc_id": 1, "queued": True}
        assert paperless.calls == [("get", 1)] and gramps.listings == 0

    @pytest.mark.parametrize("kw", [
        {"json": {"doc_id": "abc"}}, {"json": {}}, {}, {"data": {"doc_id": ""}},
        {"params": {"doc_id": "-1"}}, {"json": [1]},
        {"content": b"not json", "headers": {"content-type": "application/json"}},
    ])
    def test_needs_an_integer_id(self, kw):
        paperless = Paperless([])
        headers = {**TOKEN, **kw.get("headers", {})}
        kw = {k: v for k, v in kw.items() if k != "headers"}
        r = call(make_app(paperless), "POST", WEBHOOK, headers=headers, **kw)
        assert r.status_code == 400 and paperless.calls == []

    def test_an_untagged_document_creates_nothing(self):
        gramps = Gramps()
        paperless = Paperless([{"id": 5, "title": "Receipt", "tags": [9], "custom_fields": []}])
        r = call(make_app(paperless, gramps), "POST", WEBHOOK, headers=TOKEN, data={"doc_id": "5"})
        assert r.status_code == 202
        assert paperless.calls == [("get", 5)] and not gramps.media and gramps.listings == 0

    def test_repoints_media_at_the_version_selected_in_paperless(self):
        gramps = Gramps()
        paperless = Paperless([synced(gramps)])
        paperless.metadata[1] = {"media_filename": "0000001_v2.pdf", "original_checksum": "v2"}
        r = call(make_app(paperless, gramps), "POST", WEBHOOK, headers=TOKEN, data={"doc_id": "1"})
        assert r.status_code == 202
        media = gramps.media["DOC111"]
        assert (media["path"], media["checksum"]) == ("paperless/0000001_v2.pdf", "md5-h-DOC111")
        assert paperless.calls == [("get", 1)] and gramps.listings == 0

    def test_an_ocr_tagged_document_is_transcribed_and_gets_its_notes(self):
        gramps = Gramps()
        doc = {"id": 8, "title": "Scan", "tags": [DOC_TAG, OCR_TAG], "custom_fields": [], "content": ""}
        paperless = Paperless([doc])
        r = call(make_app(paperless, gramps, ocr_tag="Gemini OCR"), "POST", WEBHOOK, headers=TOKEN,
                 json={"doc_id": 8})
        assert r.status_code == 202
        assert paperless.content == {8: "Transcribed text"} and paperless.tags == {8: [DOC_TAG, TX_TAG]}
        (media,) = gramps.media.values()
        assert note_types(gramps, media["gramps_id"]) == ["Transcription"]
        assert [c for c in paperless.calls if c != "list_tx"] == [("get", 8), ("get", 8), ("get", 8)]

    def test_a_document_without_the_ocr_tag_is_not_sent_to_gemini(self):
        gramps = Gramps()
        paperless = Paperless([synced(gramps)])
        call(make_app(paperless, gramps, ocr_tag="Gemini OCR"), "POST", WEBHOOK, headers=TOKEN, json={"doc_id": 1})
        assert paperless.content == {} and paperless.calls == [("get", 1), ("get", 1)]

    def test_answers_before_the_sync_runs_and_runs_one_at_a_time(self):
        docs = [{"id": i, "title": f"Doc {i}", "tags": [9], "custom_fields": []} for i in (1, 2)]
        paperless = Paperless(docs)
        app = make_app(paperless)

        async def settle():
            for _ in range(3):
                await asyncio.sleep(0)

        async def go():
            paperless.gate = asyncio.Event()
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://bifrost") as client:
                first = await client.post(WEBHOOK, headers=TOKEN, json={"doc_id": "1"})
                await settle()
                second = await client.post(WEBHOOK, headers=TOKEN, json={"doc_id": "2"})
                await settle()
                calls_before = list(paperless.calls)
                paperless.gate.set()
                await asyncio.gather(*app.state.webhook_tasks)
                await settle()
            return first, second, calls_before

        first, second, calls_before = asyncio.run(go())
        assert first.status_code == second.status_code == 202
        assert calls_before == [("get", 1)]
        assert paperless.calls == [("get", 1), ("get", 2)]
        assert not app.state.webhook_tasks


def test_clients_follow_redirects():
    from bifrost.core.clients import GrampsClient, PaperlessClient
    g = GrampsClient("http://x/api", "u", "p")
    p = PaperlessClient("http://x", "t")
    assert g._client.follow_redirects
    assert p._client.follow_redirects


# ---- fields and tags by name

class Named:
    def __init__(self):
        self.asked = []

    async def names(self, kind):
        self.asked.append(kind)
        return {"custom_fields": {"gramps id": 12, "gramps url": 14, "source url": 11, "local url": 32},
                "tags": {"transcribed": 43}}[kind]


def test_names_become_ids_and_ids_are_left_alone():
    paperless = Named()
    cfg = SyncPaperlessConfig(gramps_id_field_id="Gramps ID", gramps_url_field_id=14,
                              transcription_tag_id="Transcribed",
                              attribute_fields=(("Source URL", "Record URL"), (18, "Access")))
    got = asyncio.run(sync_paperless.resolve_names(paperless, cfg))
    assert (got.gramps_id_field_id, got.gramps_url_field_id, got.transcription_tag_id) == (12, 14, 43)
    assert got.attribute_fields == ((11, "Record URL"), (18, "Access"))
    assert paperless.asked == ["custom_fields", "tags"]


def test_a_config_of_ids_asks_paperless_nothing():
    paperless = Named()
    assert asyncio.run(sync_paperless.resolve_names(paperless, CFG)) is CFG
    assert paperless.asked == []


def test_an_unknown_name_stops_the_sync_with_its_name():
    cfg = SyncPaperlessConfig(gramps_id_field_id="Gramps ID", gramps_url_field_id="Link",
                              date_qualifier_field_id="Qualifier")
    events = run(Named(), None, cfg=cfg)
    assert [e.kind for e in events] == ["error", "summary"]
    assert "custom field 'Link'" in events[0].detail and "custom field 'Qualifier'" in events[0].detail


def test_the_local_url_field_is_found_by_name_or_left_as_its_id():
    paperless = Named()
    cfg = SyncPaperlessConfig(gramps_id_field_id=12, gramps_url_field_id=14, local_url_field_id="Local URL")
    got = asyncio.run(sync_paperless.resolve_names(paperless, cfg))
    assert got.local_url_field_id == 32 and paperless.asked == ["custom_fields"]
    by_id = replace(cfg, local_url_field_id=32)
    assert asyncio.run(sync_paperless.resolve_names(paperless, by_id)) is by_id


def test_an_unknown_local_url_field_stops_the_sync_with_its_name():
    cfg = SyncPaperlessConfig(gramps_id_field_id=12, gramps_url_field_id=14, local_url_field_id="Lokal")
    events = run(Named(), None, cfg=cfg)
    assert [e.kind for e in events] == ["error", "summary"] and "custom field 'Lokal'" in events[0].detail


# ---- the link is the Paperless ID attribute

class TestLink:
    def test_a_cleared_field_is_written_again_instead_of_a_second_media(self):
        gramps = Gramps()
        doc = synced(gramps)
        doc["custom_fields"] = []
        events = run(Paperless([doc]), gramps)
        assert [(e.entity, e.action, e.gramps_id) for e in items(events)] == [("doc", "updated", "DOC111")]
        assert gramps.created == [] and summary(events)["links_repaired"] == 1
        assert [cf["value"] for cf in doc["custom_fields"]] == ["DOC111", "http://g/media/DOC111"]
        assert items(run(Paperless([doc]), gramps)) == []

    def test_a_field_naming_another_documents_media_does_not_take_it_over(self):
        gramps = Gramps()
        mine, other = synced(gramps, doc_id=1, gid="DOC111"), synced(gramps, doc_id=2, gid="DOC222", title="Other")
        mine["custom_fields"][0]["value"] = "DOC222"
        events = run(Paperless([mine, other]), gramps)
        assert [(e.source_id, e.action, e.gramps_id) for e in items(events)] == [("1", "updated", "DOC111")]
        assert gramps.media["DOC222"]["desc"] == "Other"
        assert mine["custom_fields"][0]["value"] == "DOC111"

    def test_a_code_of_another_documents_media_is_refused_for_a_new_document(self):
        gramps = Gramps()
        other = synced(gramps, doc_id=2, gid="DOC222")
        new = {"id": 5, "title": "New", "tags": [DOC_TAG], "custom_fields": [{"field": 12, "value": "DOC222"}]}
        (failed,) = [e for e in items(run(Paperless([new, other]), gramps)) if e.source_id == "5"]
        assert failed.action == "failed" and "belongs to another" in failed.detail and gramps.created == []

    def test_a_hand_made_media_with_the_code_is_adopted(self):
        gramps = Gramps({"HAND22": {"gramps_id": "HAND22", "handle": "h-HAND22", "desc": "Letter",
                                    "path": "paperless/0000004.pdf", "mime": "application/pdf",
                                    "checksum": "md5-h-HAND22", "attribute_list": []}})
        doc = {"id": 4, "title": "Letter", "tags": [DOC_TAG], "custom_fields": [{"field": 12, "value": "HAND22"}]}
        events = run(Paperless([doc]), gramps)
        assert [(e.action, e.gramps_id) for e in items(events)] == [("updated", "HAND22")] and gramps.created == []
        assert {"type": "Paperless ID", "value": "4"}.items() <= {
            k: v for a in gramps.media["HAND22"]["attribute_list"] if a["type"] == "Paperless ID"
            for k, v in a.items()}.items()

    def test_a_document_whose_media_was_deleted_in_gramps_is_released(self):
        gramps = Gramps()
        doc = synced(gramps)
        del gramps.media["DOC111"]
        paperless = Paperless([doc])
        (preview,) = items(run(paperless, gramps, apply=False))
        assert (preview.action, preview.gramps_id) == ("would_remove", "DOC111") and paperless.fields == {}
        events = run(paperless, gramps)
        assert [e.action for e in items(events)] == ["removed"] and summary(events)["released"] == 1
        assert gramps.created == [] and doc["tags"] == []
        assert [cf["value"] for cf in doc["custom_fields"]] == [None, None]

    def test_with_codes_off_the_next_gramps_number_is_used(self):
        gramps = Gramps({"O0041": {"gramps_id": "O0041", "handle": "h", "attribute_list": []}})
        doc = {"id": 2, "title": "New", "tags": [DOC_TAG], "custom_fields": []}
        events = run(Paperless([doc]), gramps, cfg=replace(CFG, codes=False))
        assert [e.gramps_id for e in items(events) if e.action == "created"] == ["O0042"]


def test_the_translation_marker_is_the_configured_one():
    gramps = Gramps()
    doc = synced(gramps, tags=(DOC_TAG, TX_TAG), content="Kära mor\n--- Deutsch ---\nLiebe Mutter")
    events = run(Paperless([doc]), gramps, cfg=replace(CFG, translation_marker="--- Deutsch ---"))
    assert [e.data["cols"] for e in items(events, "note")] == [{"transcription": "new", "translation": "new"}]
    assert sorted(n["text"]["string"] for n in gramps.notes.values()) == ["Kära mor", "Liebe Mutter"]


# ---- the Object ID and the Local URLs

def attrs(media):
    return [(a["type"], a["value"]) for a in media["attribute_list"]]


def object_ids(media):
    return [v for t, v in attrs(media) if t == "Object ID"]


def hand_made(gramps, gid="HAND22", attribute_list=()):
    """A media made in Gramps by hand, and the document whose Gramps ID field names it"""
    gramps.media[gid] = {"gramps_id": gid, "handle": f"h-{gid}", "desc": "Letter", "path": "paperless/0000004.pdf",
                         "mime": "application/pdf", "checksum": f"md5-h-{gid}",
                         "attribute_list": list(attribute_list)}
    return {"id": 4, "title": "Letter", "tags": [DOC_TAG], "custom_fields": [{"field": 12, "value": gid}]}


class TestObjectId:

    def test_a_synced_media_without_one_gets_its_gramps_id_appended(self):
        gramps = Gramps()
        paperless = Paperless([synced(gramps)])
        gramps.media["DOC111"]["attribute_list"] = [{"type": "Paperless ID", "value": "1"},
                                                    {"type": "Source", "value": "Box 3"}]
        preview = run(paperless, gramps, apply=False)
        assert [(e.entity, e.action, e.data["cols"]) for e in items(preview)] == [
            ("media", "would_update", {"Object ID": "new"})]
        assert gramps.updated == [] and summary(preview)["attributes_updated"] == 1
        events = run(paperless, gramps)
        assert [(e.entity, e.action, e.data["cols"]) for e in items(events)] == [
            ("media", "updated", {"Object ID": "new"})]
        assert attrs(gramps.media["DOC111"]) == [("Paperless ID", "1"), ("Source", "Box 3"), ("Object ID", "DOC111")]
        assert len(gramps.updated) == 1 and paperless.patches == []
        assert items(run(paperless, gramps)) == [] and len(gramps.updated) == 1

    @pytest.mark.parametrize("apply", [False, True])
    def test_an_object_id_that_differs_from_the_gramps_id_is_kept_and_noted(self, apply):
        gramps = Gramps()
        paperless = Paperless([synced(gramps)])
        gramps.media["DOC111"]["attribute_list"][1]["value"] = "PNCK22"
        events = run(paperless, gramps, apply=apply)
        (ev,) = items(events)
        assert (ev.entity, ev.action, ev.source_id, ev.gramps_id, ev.title) == (
            "media", "skipped", "1", "DOC111", "Letter")
        assert ev.detail == "Object ID PNCK22 differs from Gramps ID DOC111; left as it is"
        assert summary(events)["errors"] == 0 and summary(events)["attributes_updated"] == 0
        assert gramps.updated == [] and object_ids(gramps.media["DOC111"]) == ["PNCK22"]

    def test_an_object_id_written_with_dashes_or_in_lower_case_is_the_gramps_id(self):
        gramps = Gramps()
        paperless = Paperless([synced(gramps)])
        gramps.media["DOC111"]["attribute_list"][1]["value"] = "doc-111"
        assert items(run(paperless, gramps)) == [] and gramps.updated == []

    def test_several_object_ids_are_left_and_noted(self):
        gramps = Gramps()
        paperless = Paperless([synced(gramps)])
        gramps.media["DOC111"]["attribute_list"].append({"type": "Object ID", "value": "PNCK22"})
        events = run(paperless, gramps)
        (ev,) = items(events)
        assert (ev.action, ev.detail) == (
            "skipped", "2 Object IDs (DOC111, PNCK22) for Gramps ID DOC111; left as they are")
        assert summary(events)["errors"] == 0 and gramps.updated == []
        assert object_ids(gramps.media["DOC111"]) == ["DOC111", "PNCK22"]

    @pytest.mark.parametrize("blank", ["", "   "])
    def test_a_blank_object_id_is_filled_in_place_without_a_notice(self, blank):
        gramps = Gramps()
        paperless = Paperless([synced(gramps)])
        gramps.media["DOC111"]["attribute_list"][1]["value"] = blank
        preview = run(paperless, gramps, apply=False)
        assert [(e.entity, e.action, e.data["cols"]) for e in items(preview)] == [
            ("media", "would_update", {"Object ID": "new"})]
        events = run(paperless, gramps)
        assert [(e.entity, e.action, e.data["cols"]) for e in items(events)] == [
            ("media", "updated", {"Object ID": "new"})]
        assert attrs(gramps.media["DOC111"]) == [("Paperless ID", "1"), ("Object ID", "DOC111")]
        assert summary(events)["attributes_updated"] == 1 and len(gramps.updated) == 1
        assert items(run(paperless, gramps)) == [] and len(gramps.updated) == 1

    def test_a_blank_object_id_beside_the_gramps_id_is_quiet(self):
        gramps = Gramps()
        paperless = Paperless([synced(gramps)])
        gramps.media["DOC111"]["attribute_list"].insert(1, {"type": "Object ID", "value": ""})
        assert items(run(paperless, gramps)) == [] and gramps.updated == []

    def test_a_kept_object_id_does_not_hold_back_the_other_changes(self):
        gramps = Gramps()
        doc = synced(gramps)
        doc["title"] = "Letter, 1931"
        gramps.media["DOC111"]["attribute_list"][1]["value"] = "PNCK22"
        events = run(Paperless([doc]), gramps)
        assert [e.action for e in items(events)] == ["skipped", "updated"]
        assert items(events)[1].data["cols"] == {"title": "'Letter' → 'Letter, 1931'"}
        media = gramps.media["DOC111"]
        assert media["desc"] == "Letter, 1931" and object_ids(media) == ["PNCK22"]

    def test_an_adopted_media_gets_one_unless_it_has_one(self):
        gramps = Gramps()
        events = run(Paperless([hand_made(gramps)]), gramps)
        assert [(e.entity, e.action) for e in items(events)] == [("doc", "updated")]
        assert items(events)[0].data["cols"]["Object ID"] == "new"
        assert object_ids(gramps.media["HAND22"]) == ["HAND22"] and len(gramps.updated) == 1

        gramps = Gramps()
        doc = hand_made(gramps, attribute_list=[{"type": "Object ID", "value": "PNCK22"}])
        events = run(Paperless([doc]), gramps)
        assert [(e.entity, e.action) for e in items(events)] == [("doc", "updated"), ("media", "skipped")]
        assert "Object ID" not in items(events)[0].data["cols"]
        assert object_ids(gramps.media["HAND22"]) == ["PNCK22"] and summary(events)["errors"] == 0

    def test_an_adopted_media_with_a_blank_one_has_it_filled_not_doubled(self):
        gramps = Gramps()
        doc = hand_made(gramps, attribute_list=[{"type": "Object ID", "value": ""}])
        events = run(Paperless([doc]), gramps)
        assert [(e.entity, e.action) for e in items(events)] == [("doc", "updated")]
        assert items(events)[0].data["cols"]["Object ID"] == "new"
        assert attrs(gramps.media["HAND22"]) == [
            ("Object ID", "HAND22"), ("Paperless URL", "http://p/documents/4/details"), ("Paperless ID", "4")]
        assert len(gramps.updated) == 1


class TestLocalUrls:

    def test_a_new_document_gets_both_in_the_live_formats_and_one_field_patch(self, script_ids):
        script_ids("B7DGTK")
        gramps = Gramps()
        paperless = Paperless([{"id": 1328, "title": "New", "tags": [DOC_TAG], "custom_fields": []}])
        events = run(paperless, gramps, cfg=LOCAL_CFG)
        (created,) = items(events)
        assert (created.action, created.gramps_id) == ("created", "B7DGTK")
        assert created.data["cols"] == {"Object ID": "new", "Local URL": "new"}
        assert attrs(gramps.media["B7DGTK"]) == [
            ("Paperless URL", "http://p/documents/1328/details"), ("Paperless ID", "1328"),
            ("Object ID", "B7DGTK"), ("Local URL", "http://gda.local:8010/documents/1328/details")]
        assert paperless.patches == [(1328, [{"field": 12, "value": "B7DGTK"},
                                             {"field": 14, "value": "http://g/media/B7DGTK"},
                                             {"field": 32, "value": "http://gda.local:81/media/B7DGTK"}])]

    def test_a_preview_of_a_new_document_names_them_and_writes_nothing(self):
        gramps = Gramps()
        paperless = Paperless([{"id": 1328, "title": "New", "tags": [DOC_TAG], "custom_fields": []}])
        (ev,) = items(run(paperless, gramps, apply=False, cfg=LOCAL_CFG))
        assert (ev.action, ev.data["cols"]) == ("would_create", {"Object ID": "new", "Local URL": "new"})
        assert gramps.media == {} and paperless.patches == []

    def test_what_the_sync_wrote_is_in_step_when_the_webhook_brings_it_back(self, script_ids):
        script_ids("B7DGTK")
        gramps = Gramps()
        paperless = Paperless([{"id": 1328, "title": "New", "tags": [DOC_TAG], "custom_fields": []}])
        run(paperless, gramps, cfg=LOCAL_CFG)
        paperless.patches.clear()
        gramps.updated.clear()
        for apply in (False, True):
            assert items(run(paperless, gramps, apply=apply, cfg=LOCAL_CFG, doc_ids=[1328])) == []
        assert paperless.patches == [] and gramps.updated == []

    @pytest.mark.parametrize("apply", [False, True])
    def test_an_item_already_in_step_writes_nothing_and_says_nothing(self, apply):
        gramps = Gramps()
        paperless = Paperless([synced(gramps, local=True), synced(gramps, doc_id=2, gid="DOC222", local=True)])
        events = run(paperless, gramps, apply=apply, cfg=LOCAL_CFG)
        assert items(events) == [] and not any(summary(events).values())
        assert paperless.patches == [] and gramps.updated == []

    def test_missing_values_are_added_in_one_field_patch_and_one_media_update(self):
        gramps = Gramps()
        paperless = Paperless([synced(gramps)])
        gramps.media["DOC111"]["attribute_list"] = [{"type": "Paperless ID", "value": "1"}]
        expected = [("doc", {"Local URL field": "http://gda.local:81/media/DOC111"}),
                    ("media", {"Object ID": "new", "Local URL": "new"})]
        preview = run(paperless, gramps, apply=False, cfg=LOCAL_CFG)
        assert [(e.entity, e.data["cols"]) for e in items(preview)] == expected
        assert {e.action for e in items(preview)} == {"would_update"}
        assert paperless.patches == [] and gramps.updated == []
        events = run(paperless, gramps, cfg=LOCAL_CFG)
        assert [(e.entity, e.data["cols"]) for e in items(events)] == expected
        assert paperless.patches == [(1, [{"field": 12, "value": "DOC111"},
                                          {"field": 14, "value": "http://g/media/DOC111"},
                                          {"field": 32, "value": "http://gda.local:81/media/DOC111"}])]
        assert attrs(gramps.media["DOC111"]) == [("Paperless ID", "1"), ("Object ID", "DOC111"),
                                                 ("Local URL", "http://gda.local:8010/documents/1/details")]
        assert len(gramps.updated) == 1
        assert (summary(events)["links_repaired"], summary(events)["attributes_updated"]) == (1, 2)
        assert items(run(paperless, gramps, cfg=LOCAL_CFG)) == [] and len(paperless.patches) == 1

    def test_stale_values_are_rewritten_in_place(self):
        gramps = Gramps()
        doc = synced(gramps, local=True)
        doc["custom_fields"][2]["value"] = "http://old.local:81/media/DOC111"
        gramps.media["DOC111"]["attribute_list"][2]["value"] = "http://old.local:8010/documents/1/details"
        gramps.media["DOC111"]["attribute_list"].append({"type": "Source", "value": "Box 3"})
        paperless = Paperless([doc])
        events = run(paperless, gramps, cfg=LOCAL_CFG)
        assert [(e.entity, e.action, e.data["cols"]) for e in items(events)] == [
            ("doc", "updated", {"Local URL field": "http://gda.local:81/media/DOC111"}),
            ("media", "updated", {"Local URL": "changed"})]
        assert [cf["value"] for cf in doc["custom_fields"]] == [
            "DOC111", "http://g/media/DOC111", "http://gda.local:81/media/DOC111"]
        assert attrs(gramps.media["DOC111"]) == [
            ("Paperless ID", "1"), ("Object ID", "DOC111"),
            ("Local URL", "http://gda.local:8010/documents/1/details"), ("Source", "Box 3")]
        assert items(run(paperless, gramps, cfg=LOCAL_CFG)) == []

    def test_a_duplicated_local_url_collapses_to_one(self):
        gramps = Gramps()
        paperless = Paperless([synced(gramps, local=True)])
        gramps.media["DOC111"]["attribute_list"].append(
            {"type": "Local URL", "value": "http://gda.local:8010/documents/1/details"})
        events = run(paperless, gramps, cfg=LOCAL_CFG)
        assert [(e.entity, e.data["cols"]) for e in items(events)] == [("media", {"Local URL": "changed"})]
        assert [v for t, v in attrs(gramps.media["DOC111"]) if t == "Local URL"] == [
            "http://gda.local:8010/documents/1/details"]
        assert paperless.patches == [] and items(run(paperless, gramps, cfg=LOCAL_CFG)) == []

    def test_a_media_shared_by_two_documents_keeps_its_local_url(self):
        gramps = Gramps()
        first = synced(gramps, local=True)
        second = {"id": 2, "title": "Letter", "tags": [DOC_TAG],
                  "custom_fields": [{"field": 12, "value": "DOC111"}, {"field": 14, "value": "http://g/media/DOC111"},
                                    {"field": 32, "value": "http://gda.local:81/media/DOC111"}]}
        gramps.media["DOC111"]["attribute_list"].append({"type": "Paperless ID", "value": "2"})
        paperless = Paperless([first, second])
        for _ in range(2):
            events = run(paperless, gramps, cfg=LOCAL_CFG)
            assert not any("Local URL" in e.data["cols"] for e in items(events))
        assert paperless.patches == []
        assert [v for t, v in attrs(gramps.media["DOC111"]) if t == "Local URL"] == [
            "http://gda.local:8010/documents/1/details"]

    def test_an_adopted_media_gets_them_with_its_link(self):
        gramps = Gramps()
        paperless = Paperless([hand_made(gramps)])
        cols = {"Paperless ID": "new", "Object ID": "new", "Local URL": "new",
                "Gramps URL field": "http://g/media/HAND22", "Local URL field": "http://gda.local:81/media/HAND22"}
        preview = run(paperless, gramps, apply=False, cfg=LOCAL_CFG)
        assert [(e.entity, e.action, e.data["cols"]) for e in items(preview)] == [("doc", "would_update", cols)]
        assert gramps.media["HAND22"]["attribute_list"] == [] and paperless.patches == []
        events = run(paperless, gramps, cfg=LOCAL_CFG)
        assert [(e.entity, e.action, e.data["cols"]) for e in items(events)] == [("doc", "updated", cols)]
        assert attrs(gramps.media["HAND22"]) == [
            ("Paperless URL", "http://p/documents/4/details"), ("Paperless ID", "4"), ("Object ID", "HAND22"),
            ("Local URL", "http://gda.local:8010/documents/4/details")]
        assert len(gramps.updated) == 1
        assert paperless.patches == [(4, [{"field": 12, "value": "HAND22"},
                                          {"field": 14, "value": "http://g/media/HAND22"},
                                          {"field": 32, "value": "http://gda.local:81/media/HAND22"}])]
        assert items(run(paperless, gramps, cfg=LOCAL_CFG)) == []

    def test_unconfigured_they_are_neither_written_nor_repaired(self):
        gramps = Gramps()
        doc = synced(gramps, local=True)
        doc["custom_fields"][2]["value"] = "http://old.local:81/media/DOC111"
        gramps.media["DOC111"]["attribute_list"][2]["value"] = "http://old.local:8010/documents/1/details"
        paperless = Paperless([doc, {"id": 3, "title": "New", "tags": [DOC_TAG], "custom_fields": []}])
        events = run(paperless, gramps)
        (created,) = items(events)
        assert created.data["cols"] == {"Object ID": "new"}
        assert [t for t, _ in attrs(gramps.media[created.gramps_id])] == [
            "Paperless URL", "Paperless ID", "Object ID"]
        assert [cf["field"] for cf in paperless.fields[3]] == [12, 14] and 1 not in paperless.fields
        assert doc["custom_fields"][2]["value"] == "http://old.local:81/media/DOC111"
        assert gramps.media["DOC111"]["attribute_list"][2]["value"] == "http://old.local:8010/documents/1/details"

    @pytest.mark.parametrize("off", [{"gramps_local_url": ""}, {"local_url_field_id": None}])
    def test_the_field_needs_both_its_id_and_the_gramps_local_url(self, off):
        gramps = Gramps()
        paperless = Paperless([{"id": 3, "title": "New", "tags": [DOC_TAG], "custom_fields": []}])
        (created,) = items(run(paperless, gramps, cfg=replace(LOCAL_CFG, **off)))
        assert [cf["field"] for cf in paperless.fields[3]] == [12, 14]
        assert ("Local URL", "http://gda.local:8010/documents/3/details") in attrs(gramps.media[created.gramps_id])

    def test_the_attribute_needs_the_paperless_local_url(self):
        gramps = Gramps()
        paperless = Paperless([{"id": 3, "title": "New", "tags": [DOC_TAG], "custom_fields": []}])
        (created,) = items(run(paperless, gramps, cfg=replace(LOCAL_CFG, local_url="")))
        assert created.data["cols"] == {"Object ID": "new"}
        assert "Local URL" not in [t for t, _ in attrs(gramps.media[created.gramps_id])]
        assert [cf["field"] for cf in paperless.fields[3]] == [12, 14, 32]


class TestRelease:

    def test_the_local_url_field_is_emptied_with_the_other_two(self):
        gramps = Gramps()
        doc = synced(gramps, local=True)
        asyncio.run(sync_paperless.release_document(Paperless([doc]), LOCAL_CFG, 1))
        assert [cf["value"] for cf in doc["custom_fields"]] == [None, None, None] and doc["tags"] == []

    def test_a_local_url_field_left_on_its_own_is_emptied_when_configured(self):
        doc = {"id": 1, "title": "Letter", "tags": [], "custom_fields": [
            {"field": 12, "value": None}, {"field": 32, "value": "http://gda.local:81/media/DOC111"}]}
        paperless = Paperless([doc])
        asyncio.run(sync_paperless.release_document(paperless, CFG, 1))
        assert paperless.patches == []
        asyncio.run(sync_paperless.release_document(paperless, LOCAL_CFG, 1))
        assert paperless.patches == [(1, [{"field": 12, "value": None}, {"field": 32, "value": None}])]

    def test_a_document_whose_media_was_deleted_has_all_three_emptied(self):
        gramps = Gramps()
        doc = synced(gramps, local=True)
        del gramps.media["DOC111"]
        events = run(Paperless([doc]), gramps, cfg=LOCAL_CFG)
        assert [e.action for e in items(events)] == ["removed"] and gramps.created == []
        assert [cf["value"] for cf in doc["custom_fields"]] == [None, None, None]
