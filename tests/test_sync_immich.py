import asyncio
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from bifrost.core.clients.gramps import GrampsClient, GrampsError
from bifrost.core.clients.immich import ImmichError
from bifrost.core.config import LinkAttribute, SyncImmichConfig
from bifrost.modules import codes, sync_immich
from bifrost.modules.sync_immich import PERSON_ATTR, SyncError, translate_path

MAPPINGS = (
    ("/usr/src/app/upload/upload/", "immich/"),
    ("/mnt/archive/", "archive/"),
)


class TestTranslatePath:
    def test_managed_library(self):
        assert (
            translate_path("/usr/src/app/upload/upload/u1/ab/cd/x.jpg", MAPPINGS)
            == "immich/u1/ab/cd/x.jpg"
        )

    def test_external_library(self):
        assert translate_path("/mnt/archive/shoebox/y.jpg", MAPPINGS) == "archive/shoebox/y.jpg"

    def test_first_match_wins(self):
        doubled = (("/mnt/", "wrong/"), ("/mnt/archive/", "archive/"))
        assert translate_path("/mnt/archive/z.jpg", doubled) == "wrong/archive/z.jpg"

    def test_no_mapping_is_hard_error(self):
        with pytest.raises(SyncError) as exc:
            translate_path("/somewhere/else/x.jpg", MAPPINGS)
        assert exc.value.status == 400


class FakeImmich:
    """Duck-typed ImmichClient for scan"""

    def __init__(self, *, assets=None, stacks=None, tagged=(), tag_name="Sync/Gramps",
                 fail_detail=(), page_size=None, me_id="me-1", faces=None):
        self.tag = {"id": "tag-1", "name": tag_name, "value": tag_name}
        self.assets = assets or {}
        self.stacks = stacks or []
        self.tagged = set(tagged)
        self.fail_detail = set(fail_detail)
        self.page_size = page_size
        self.me_id = me_id
        self.label = me_id
        self.faces = faces or {}
        self.faces_requested = []
        self.search_calls = 0
        self.list_stacks_calls = 0
        self.get_me_calls = 0
        self.extra_tags = {}          # value.lower() -> tag dict
        self.previews = {}
        self.upserted = []
        self.tagged_assets = []
        self.untagged_assets = []
        self.fail_tag_write = False
        self.metadata = {}
        self.updated_assets = []
        self.bulk_tagged = []

    async def get_me(self):
        self.get_me_calls += 1
        return {"id": self.me_id}

    async def find_tag(self, name):
        if name.lower() == self.tag["value"].lower():
            return self.tag
        return self.extra_tags.get(name.lower())

    async def upsert_tag(self, path):
        if self.fail_tag_write:
            raise ImmichError(500, "tag write boom")
        self.upserted.append(path)
        tag = self.extra_tags.get(path.lower())
        if tag is None:
            tag = {"id": f"tag-{len(self.extra_tags) + 2}",
                   "name": path.split("/")[-1], "value": path}
            self.extra_tags[path.lower()] = tag
        return tag

    async def tag_asset(self, tag_id, asset_id):
        if self.fail_tag_write:
            raise ImmichError(500, "tag write boom")
        self.tagged_assets.append((tag_id, asset_id))
        await self.tag_assets([tag_id], [asset_id])

    def _tag_value(self, tag_id):
        for t in [self.tag] + list(self.extra_tags.values()):
            if t["id"] == tag_id:
                return t["value"]
        return None

    async def untag_asset(self, tag_id, asset_id):
        self.untagged_assets.append((tag_id, asset_id))
        value = self._tag_value(tag_id)
        a = self.assets.get(asset_id)
        if a is not None and value:
            a["tags"] = [t for t in a.get("tags") or [] if t.get("value", "").lower() != value.lower()]

    def _known(self, value):
        tag = self.extra_tags.get(value.lower())
        if tag is None and value.lower() != self.tag["value"].lower():
            tag = {"id": f"tag-{len(self.extra_tags) + 2}", "name": value.split("/")[-1], "value": value}
            self.extra_tags[value.lower()] = tag
        return tag

    async def list_tags(self):
        for a in self.assets.values():
            for t in a.get("tags") or []:
                if t.get("value"):
                    self._known(t["value"])
        return [self.tag] + list(self.extra_tags.values())

    async def tag_assets(self, tag_ids, asset_ids):
        self.bulk_tagged.append((list(tag_ids), list(asset_ids)))
        for asset_id in asset_ids:
            a = self.assets.get(asset_id)
            if a is None:
                continue
            have = {t.get("value", "").lower() for t in a.get("tags") or []}
            for tag_id in tag_ids:
                value = self._tag_value(tag_id)
                if value and value.lower() not in have:
                    a.setdefault("tags", []).append({"value": value})

    async def update_asset(self, asset_id, **fields):
        self.updated_assets.append((asset_id, fields))
        a = self.assets[asset_id]
        if "description" in fields:
            a.setdefault("exifInfo", {})["description"] = fields["description"]
        if "dateTimeOriginal" in fields:
            a["localDateTime"] = fields["dateTimeOriginal"]
            a["fileCreatedAt"] = datetime.fromisoformat(fields["dateTimeOriginal"]).astimezone(
                timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        for key in ("latitude", "longitude"):
            if key in fields:
                a.setdefault("exifInfo", {})[key] = fields[key]
        return a

    async def get_asset_metadata(self, asset_id):
        return dict(self.metadata.get(asset_id, {}))

    async def upsert_asset_metadata(self, asset_id, key, value):
        self.metadata.setdefault(asset_id, {})[key] = value

    async def delete_asset_metadata(self, asset_id, key):
        self.metadata.get(asset_id, {}).pop(key, None)

    async def get_stack(self, stack_id):
        for s in self.stacks:
            if s["id"] == stack_id:
                return s
        raise ImmichError(400, "no such stack")

    async def list_stacks(self):
        self.list_stacks_calls += 1
        return self.stacks

    async def search_assets(self, page=1, size=60, person_id=None,
                            filename=None, order="desc", tag_id=None):
        assert tag_id == self.tag["id"], "the scan must search by the trigger tag"
        self.search_calls += 1
        size = min(size, self.page_size or size)
        items = [self.assets[i] for i in sorted(self.tagged)]
        start = (page - 1) * size
        return {"items": items[start:start + size],
                "nextPage": page + 1 if start + size < len(items) else None}

    async def get_asset(self, asset_id):
        if asset_id not in self.assets:
            raise ImmichError(404, "asset not found")
        return self.assets[asset_id]

    async def get_assets_many(self, asset_ids, concurrency=8):
        return {i: (None if i in self.fail_detail else self.assets.get(i))
                for i in asset_ids}

    async def preview_file(self, asset_id):
        return self.previews.get(asset_id)

    async def get_faces(self, asset_id):
        self.faces_requested.append(asset_id)
        return self.faces.get(asset_id, [])


REGISTER: dict[str, str] = {}
_GRAMPS: list = []


@pytest.fixture(autouse=True)
def _fresh_register():
    REGISTER.clear()
    _GRAMPS.clear()
    yield
    REGISTER.clear()
    _GRAMPS.clear()


def _register(media, asset_id):
    attrs = media.setdefault("attribute_list", [])
    for a in attrs:
        if a.get("type") == "Immich ID":
            a["value"] = asset_id
            return
    attrs.append(sync_immich._attr("Immich ID", asset_id))


class FakeGramps:
    def __init__(self, media=None, places=None, people=None):
        self.media = media or {}
        _GRAMPS.append(self)
        for gid, aid in REGISTER.items():
            if gid in self.media:
                _register(self.media[gid], aid)
        self.created = []
        self.updated = []
        self.places = places or []
        self.updated_places = []
        self.people = people or {}
        self.updated_people = []
        self.notes = {}
        self.updated_notes = []
        self.deleted_notes = []
        self.checksums = {}
        self.unreadable = set()
        self.list_people_calls = 0
        self.list_ids_calls = 0

    async def list_people(self, keys=None):
        self.list_people_calls += 1
        return list(self.people.values())

    def _registered(self):
        """Media minted after this fake was made still carry their Immich ID"""
        for gid, aid in REGISTER.items():
            if gid in self.media:
                _register(self.media[gid], aid)

    async def list_media(self, keys=None):
        self._registered()
        return list(self.media.values())

    async def get_media_by_gramps_id(self, gid, backlinks=False, notes=False):
        self._registered()
        media = self.media.get(gid)
        if media is not None:
            media.setdefault("checksum", f"md5-{media.get('handle')}")
            if backlinks:
                holders = [p["handle"] for p in self.places
                           if any(r.get("ref") == media.get("handle") for r in p.get("media_list") or [])]
                return {**media, "backlinks": {"place": holders}}
            if notes:
                found = [self.notes[h] for h in media.get("note_list") or [] if h in self.notes]
                return {**media, "extended": {"notes": found}}
        return media

    async def find_notes(self, note_type):
        return [n for n in self.notes.values() if n.get("type") == note_type]

    async def next_note_id(self):
        from bifrost.core.ids import next_sequential_id
        return next_sequential_id("N", {n["gramps_id"] for n in self.notes.values()})

    async def get_note(self, handle):
        return self.notes.get(handle)

    async def delete_note(self, handle):
        self.deleted_notes.append(handle)
        self.notes.pop(handle, None)

    async def get_place(self, handle):
        return next(p for p in self.places if p.get("handle") == handle)

    async def media_md5(self, handle):
        path = next((m.get("path") for m in self.media.values() if m.get("handle") == handle), None)
        if path in self.unreadable:
            raise GrampsError(f"GET /media/{handle}/file → 404: not found")
        return self.checksums.get(handle, f"md5-{handle}")

    store_checksum = GrampsClient.store_checksum

    async def get_place_by_gramps_id(self, gid):
        return next((p for p in self.places if p.get("gramps_id") == gid), None)

    async def _paged(self, path, page_size=200, **params):
        assert path == "/notes/"
        return [{"gramps_id": n["gramps_id"]} for n in self.notes.values()]

    async def create_note(self, obj):
        self.notes[obj["handle"]] = obj

    async def update_note(self, handle, obj):
        self.notes[handle] = obj
        self.updated_notes.append(obj)

    async def list_media_gramps_ids(self):
        self._registered()
        self.list_ids_calls += 1
        return set(self.media)

    async def create_media(self, obj):
        self.media[obj["gramps_id"]] = obj
        self.created.append(obj)

    async def update_media(self, handle, obj):
        obj["change"] = (obj.get("change") or 0) + 1
        self.updated.append(obj)
        if obj.get("gramps_id") in self.media:
            self.media[obj["gramps_id"]] = obj

    async def list_places_full(self):
        return self.places

    async def update_place(self, handle, place_obj):
        self.updated_places.append(place_obj)

    async def get_person(self, handle, ok_404=False):
        if handle not in self.people:
            if ok_404:
                return None
            raise GrampsError(f"GET /people/{handle} → 404")
        return self.people[handle]

    async def get_media_backlinks(self, handle):
        return {"person": [h for h, p in self.people.items()
                           if any(r.get("ref") == handle for r in p.get("media_list") or [])]}

    async def update_person(self, handle, person_obj):
        self.updated_people.append(person_obj)


CFG = SyncImmichConfig(path_mappings=(("/up/", "immich/"),), id_tag_prefix="")
ID_CFG = SyncImmichConfig(path_mappings=(("/up/", "immich/"),), id_tag_prefix="ID")


def asset(aid, name="img.jpg", path=None):
    return {"id": aid, "originalFileName": name,
            "originalPath": path or f"/up/{name}", "originalMimeType": "image/jpeg"}


def run_scan(immich, gramps, apply=False, selected=None, cfg=CFG, partner=None):
    accounts = [immich] + ([partner] if partner is not None else [])
    async def collect():
        return [e async for e in sync_immich.sync_assets(
            gramps, accounts, cfg, apply=apply, selected=selected)]
    return asyncio.run(collect())


def actions(events, action):
    return [e for e in events if e.kind == "item" and e.action == action]


PREVIEW_CFG = SyncImmichConfig(path_mappings=(("/up/", "immich/"),), id_tag_prefix="",
                               previews_prefix="immich-previews/")
PREVIEW_PATH = "immich-previews/owner-1/a1/b2/a1b2c3_preview.jpeg"


def heic(aid="a1b2c3", name="img.heic", owner="owner-1"):
    return {**asset(aid, name), "originalMimeType": "image/heic", "ownerId": owner}


def titled(a, title="t"):
    """An asset whose Immich description already mirrors its Gramps title"""
    a.setdefault("exifInfo", {})["description"] = title
    return a


def mint(gid, source_id, system="immich"):
    """Register a media as synced from an Immich asset: its Immich ID attribute says so"""
    if system != "immich":
        return
    REGISTER[gid] = source_id
    for gr in _GRAMPS:
        if gid in gr.media:
            _register(gr.media[gid], source_id)


def linked(handle, *person_ids, media_list=()):
    """A Gramps person carrying Immich Person ID attributes"""
    return {"handle": handle, "media_list": list(media_list),
            "attribute_list": [{"type": PERSON_ATTR, "value": pid} for pid in person_ids]}


class TestPreviews:


    def test_web_images_keep_the_original(self):
        a = {**asset("a1", "img.jpg"), "ownerId": "owner-1"}
        assert sync_immich.gramps_file(a, PREVIEW_CFG) == ("immich/img.jpg", "image/jpeg")

    def test_without_a_previews_prefix_the_original_is_linked(self):
        assert sync_immich.gramps_file(heic(), CFG) == ("immich/img.heic", "image/heic")

    def test_preview_path_follows_immich_layout(self):
        assert sync_immich.gramps_file(heic(), PREVIEW_CFG, ("jpeg", "image/jpeg")) == (
            PREVIEW_PATH, "image/jpeg")
        assert sync_immich.gramps_file(heic(), PREVIEW_CFG, ("webp", "image/webp")) == (
            "immich-previews/owner-1/a1/b2/a1b2c3_preview.webp", "image/webp")

    def test_missing_preview_is_an_error(self):
        with pytest.raises(SyncError, match="no preview"):
            sync_immich.gramps_file(heic(), PREVIEW_CFG)

    def test_create_links_the_preview(self):
        im = FakeImmich(assets={"a1b2c3": heic()}, tagged={"a1b2c3"})
        im.previews["a1b2c3"] = ("jpeg", "image/jpeg")
        gr = FakeGramps()
        run_scan(im, gr, apply=True, cfg=PREVIEW_CFG)
        assert gr.created[0]["path"] == PREVIEW_PATH
        assert gr.created[0]["mime"] == "image/jpeg"

    def test_synced_heic_media_is_repointed_at_the_preview(self):
        mint("BBBBBB", "a1b2c3")
        im = FakeImmich(assets={"a1b2c3": {**heic(), "exifInfo": {"description": "T"}}})
        im.previews["a1b2c3"] = ("jpeg", "image/jpeg")
        media = {"gramps_id": "BBBBBB", "handle": "h1", "desc": "T", "path": "immich/img.heic",
                 "mime": "image/heic", "attribute_list": [sync_immich._attr("Immich ID", "a1b2c3"),
                                                          sync_immich._attr("Object ID", "BBBBBB")]}
        events = run_scan(im, FakeGramps({"BBBBBB": media}), cfg=PREVIEW_CFG)
        rows = actions(events, "would_update")
        assert len(rows) == 1
        assert rows[0].data["cols"] == {"file": f"immich/img.heic → {PREVIEW_PATH}"}
        gr = FakeGramps({"BBBBBB": dict(media)})
        run_scan(im, gr, apply=True, cfg=PREVIEW_CFG)
        assert (gr.updated[0]["path"], gr.updated[0]["mime"]) == (PREVIEW_PATH, "image/jpeg")

    def test_preview_not_generated_yet_fails_the_row(self):
        im = FakeImmich(assets={"a1b2c3": heic()}, tagged={"a1b2c3"})
        gr = FakeGramps()
        events = run_scan(im, gr, apply=True, cfg=PREVIEW_CFG)
        assert gr.created == []
        assert "no preview" in actions(events, "failed")[0].detail


def summary_of(events):
    return [e for e in events if e.kind == "summary"][-1]


class TestSyncAssetsScan:


    def _mint(self, gid, source_id):
        mint(gid, source_id)

    def test_progress_is_one_running_count_over_every_item(self):
        self._mint("K1", "a2")
        im = FakeImmich(assets={"a1": asset("a1"), "a2": asset("a2")}, tagged={"a1"})
        gr = FakeGramps(media={"K1": {"gramps_id": "K1", "handle": "mh", "desc": "t",
                                      "path": "immich/img.jpg", "mime": "image/jpeg"}})
        events = run_scan(im, gr)
        progress = [e for e in events if e.kind == "progress"]
        # 2 details + 1 tagged + 1 synced = 4 items, one total throughout
        assert {p.data["total"] for p in progress} == {4}
        dones = [p.data["done"] for p in progress]
        assert dones == sorted(dones) and dones[0] == 0 and dones[-1] == 4
        assert [p.detail for p in progress] == ["Reading photo details", "Checking new photos",
                                                "Checking synced media", "Checking synced media"]
        assert events.index(next(e for e in events if e.kind == "summary")) > events.index(progress[-1])

    def test_tagged_unsynced_is_a_create_candidate(self):
        im = FakeImmich(assets={"a1": asset("a1", "img1.jpg")}, tagged={"a1"})
        events = run_scan(im, FakeGramps())
        creates = actions(events, "would_create")
        assert [e.source_id for e in creates] == ["a1"]
        assert creates[0].title == "img1.jpg"
        assert creates[0].data == {"cols": {"title": "img1.jpg"}}

    def test_a_batch_lists_people_and_ids_once(self):
        im = FakeImmich(assets={"a1": asset("a1", "x.jpg"), "a2": asset("a2", "y.jpg")}, tagged={"a1", "a2"})
        gr = FakeGramps(people={"h-ed": linked("h-ed", "uuid-ed")})
        preview = run_scan(im, gr)
        assert (gr.list_people_calls, gr.list_ids_calls) == (0, 0)
        run_scan(im, gr, apply=True)
        assert len(gr.created) == 2
        assert (gr.list_people_calls, gr.list_ids_calls) == (1, 1)
        assert len({m["gramps_id"] for m in gr.created}) == 2
        assert len(preview) > 0

    def test_untagged_is_not_a_candidate(self):
        a = asset("a1")
        a["tags"] = [{"value": "Sync/Description"}]
        a["exifInfo"] = {"description": "Grandma"}
        im = FakeImmich(assets={"a1": a}, tagged=set())
        events = run_scan(im, FakeGramps())
        assert actions(events, "would_create") == []
        assert actions(events, "would_update") == []

    def test_tagged_variant_with_governed_main_skipped_silently(self):
        stacks = [{"id": "s1", "primaryAssetId": "p1",
                   "assets": [{"id": "p1"}, {"id": "c1"}]}]
        im = FakeImmich(assets={"p1": asset("p1"), "c1": asset("c1")},
                        stacks=stacks, tagged={"p1", "c1"})
        events = run_scan(im, FakeGramps())
        assert [e.source_id for e in actions(events, "would_create")] == ["p1"]
        assert actions(events, "failed") == []

    def test_tagged_orphan_variant_is_surfaced(self):
        stacks = [{"id": "s1", "primaryAssetId": "p1",
                   "assets": [{"id": "p1"}, {"id": "c1"}]}]
        im = FakeImmich(assets={"p1": asset("p1"), "c1": asset("c1")},
                        stacks=stacks, tagged={"c1"})
        events = run_scan(im, FakeGramps())
        failed = actions(events, "failed")
        assert len(failed) == 1 and "variant" in failed[0].detail

    def test_synced_media_gets_the_gramps_title_as_its_description(self):
        self._mint("BBBBBB", "a1")
        a = asset("a1", "img.jpg")
        a["tags"] = [{"value": "Sync/Description"}]
        a["exifInfo"] = {"description": "Immich title"}
        im = FakeImmich(assets={"a1": a}, tagged=set())
        gr = FakeGramps({"BBBBBB": {"gramps_id": "BBBBBB", "handle": "h1",
                                    "desc": "Gramps title", "path": "immich/img.jpg",
                                    "attribute_list": [
                                        {"type": "Immich ID", "value": "a1"},
                                        {"type": "Object ID", "value": "BBBBBB"}]}})
        events = run_scan(im, gr)
        updates = actions(events, "would_update")
        assert len(updates) == 1 and set(updates[0].data["cols"]) == {"description"}
        events = run_scan(im, gr, apply=True)
        assert gr.updated == []
        assert im.updated_assets == [("a1", {"description": "Gramps title"})]
        assert summary_of(events).data["descriptions_updated"] == 1
        assert actions(run_scan(im, gr), "would_update") == []

    def test_the_versions_get_the_description_with_the_main(self):
        self._mint("BBBBBB", "a1")
        a = asset("a1", "img.jpg")
        a["exifInfo"] = {"description": "Immich title"}
        a["stack"] = {"id": "s1", "primaryAssetId": "a1"}
        stacks = [{"id": "s1", "primaryAssetId": "a1", "assets": [{"id": "a1"}, {"id": "v1"}, {"id": "v2"}]}]
        im = FakeImmich(assets={"a1": a, "v1": asset("v1", "edit.jpg"), "v2": asset("v2", "raw.tif")},
                        stacks=stacks, tagged=set())
        gr = FakeGramps({"BBBBBB": {"gramps_id": "BBBBBB", "handle": "h1",
                                    "desc": "Gramps title", "path": "immich/img.jpg",
                                    "attribute_list": [
                                        {"type": "Immich ID", "value": "a1"},
                                        {"type": "Object ID", "value": "BBBBBB"}]}})
        events = run_scan(im, gr, apply=True)
        assert im.updated_assets == [(aid, {"description": "Gramps title"}) for aid in ("a1", "v1", "v2")]
        assert summary_of(events).data["descriptions_updated"] == 1

    def test_minted_media_carry_the_md5_of_their_file(self):
        im = FakeImmich(assets={"a1": asset("a1", "img1.jpg")}, tagged={"a1"})
        gr = FakeGramps()
        run_scan(im, gr, apply=True)
        media = gr.created[0]
        assert media["checksum"] == f"md5-{media['handle']}"

    def test_a_file_gramps_cannot_read_is_reported_at_mint(self):
        im = FakeImmich(assets={"a1": asset("a1", "img1.jpg")}, tagged={"a1"})
        gr = FakeGramps()
        gr.unreadable.add("immich/img1.jpg")
        events = run_scan(im, gr, apply=True)
        failed = actions(events, "failed")
        assert len(failed) == 1 and "could not read its file" in failed[0].detail
        assert len(gr.created) == 1 and not gr.created[0].get("checksum")

    def test_a_missing_checksum_is_filled_by_the_update_pass(self):
        self._mint("BBBBBB", "a1")
        im = FakeImmich(assets={"a1": titled(asset("a1", "img.jpg"))}, tagged=set())
        gr = FakeGramps({"BBBBBB": {"gramps_id": "BBBBBB", "handle": "h1", "desc": "t",
                                    "path": "immich/img.jpg", "checksum": "",
                                    "attribute_list": [{"type": "Immich ID", "value": "a1"},
                                                       {"type": "Object ID", "value": "BBBBBB"}]}})
        preview = run_scan(im, gr)
        assert [u.data["cols"] for u in actions(preview, "would_update")] == [{"checksum": "missing"}]
        run_scan(im, gr, apply=True)
        assert len(gr.updated) == 1 and gr.updated[0]["checksum"] == "md5-h1"

    def test_a_repointed_file_gets_a_fresh_checksum(self):
        self._mint("BBBBBB", "a1")
        im = FakeImmich(assets={"a1": asset("a1", "new.jpg")}, tagged=set())
        gr = FakeGramps({"BBBBBB": {"gramps_id": "BBBBBB", "handle": "h1", "desc": "t",
                                    "path": "immich/old.jpg", "checksum": "old-md5",
                                    "attribute_list": [{"type": "Immich ID", "value": "a1"}]}})
        gr.checksums["h1"] = "new-md5"
        run_scan(im, gr, apply=True)
        media = gr.media["BBBBBB"]
        assert (media["path"], media["checksum"], len(gr.updated)) == ("immich/new.jpg", "new-md5", 2)

    def test_an_unreadable_new_file_leaves_the_checksum_missing_for_the_next_scan(self):
        self._mint("BBBBBB", "a1")
        im = FakeImmich(assets={"a1": asset("a1", "new.jpg")}, tagged=set())
        gr = FakeGramps({"BBBBBB": {"gramps_id": "BBBBBB", "handle": "h1", "desc": "t",
                                    "path": "immich/old.jpg", "checksum": "old-md5",
                                    "attribute_list": [{"type": "Immich ID", "value": "a1"}]}})
        gr.unreadable.add("immich/new.jpg")
        events = run_scan(im, gr, apply=True)
        assert ["new file" in e.detail for e in actions(events, "failed")] == [True]
        preview = run_scan(im, gr)
        assert [u.data["cols"] for u in actions(preview, "would_update")] == [{"checksum": "missing"}]

    def test_tagged_synced_in_step_asset_just_skips(self):
        self._mint("BBBBBB", "a1")
        im = FakeImmich(assets={"a1": titled(asset("a1", "img.jpg"))}, tagged={"a1"})
        gr = FakeGramps({"BBBBBB": {"gramps_id": "BBBBBB", "handle": "h1",
                                    "desc": "t", "path": "immich/img.jpg",
                                    "attribute_list": [
                                        {"type": "Immich ID", "value": "a1"},
                                        {"type": "Object ID", "value": "BBBBBB"}]}})
        events = run_scan(im, gr, apply=True)
        assert gr.created == [] and gr.updated == []
        assert summary_of(events).data["skipped"] == 1

    def test_moved_main_measured_against_current_primary(self):
        self._mint("BBBBBB", "old1")
        stacks = [{"id": "s1", "primaryAssetId": "new1",
                   "assets": [{"id": "new1"}, {"id": "old1"}]}]
        im = FakeImmich(
            assets={"new1": titled(asset("new1", "new.jpg"), "T"), "old1": asset("old1", "old.jpg")},
            stacks=stacks, tagged=set())
        gr = FakeGramps({"BBBBBB": {"gramps_id": "BBBBBB", "handle": "h1",
                                    "desc": "T", "path": "immich/old.jpg",
                                    "attribute_list": [{"type": "Object ID", "value": "BBBBBB"}]}})
        events = run_scan(im, gr)
        updates = actions(events, "would_update")
        assert len(updates) == 1
        assert updates[0].source_id == "new1"
        assert set(updates[0].data["cols"]) == {"file", "link"}
        assert "new.jpg" in updates[0].data["cols"]["file"]

    def test_apply_repoints_file_and_register(self):
        self._mint("BBBBBB", "old1")
        stacks = [{"id": "s1", "primaryAssetId": "new1",
                   "assets": [{"id": "new1"}, {"id": "old1"}]}]
        im = FakeImmich(
            assets={"new1": asset("new1", "new.jpg"), "old1": asset("old1", "old.jpg")},
            stacks=stacks, tagged=set())
        gr = FakeGramps({"BBBBBB": {"gramps_id": "BBBBBB", "handle": "h1",
                                    "desc": "T", "path": "immich/old.jpg",
                                    "attribute_list": []}})
        events = run_scan(im, gr, apply=True)
        assert len(gr.updated) == 2
        media = gr.updated[0]
        assert media["path"] == "immich/new.jpg" and media["checksum"] == "md5-h1"
        assert media["desc"] == "T"
        attrs = {a["type"]: a["value"] for a in media["attribute_list"]}
        assert attrs["Immich ID"] == "new1"
        assert summary_of(events).data["versions_updated"] == 1

    def test_apply_leaves_the_gramps_title_and_date_alone(self):
        self._mint("BBBBBB", "a1")
        a = asset("a1")
        a["tags"] = [{"value": "Sync/Description"}, {"value": "Sync/Date"}]
        a["exifInfo"] = {"description": "Immich title",
                         "dateTimeOriginal": "1955-07-14T10:00:00Z"}
        im = FakeImmich(assets={"a1": a})
        gr = FakeGramps({"BBBBBB": {"gramps_id": "BBBBBB", "handle": "h1",
                                    "desc": "Gramps title", "path": "immich/img.jpg",
                                    "date": None, "attribute_list": [
                                        {"type": "Immich ID", "value": "a1"},
                                        {"type": "Object ID", "value": "BBBBBB"}]}})
        events = run_scan(im, gr, apply=True)
        assert gr.updated == []
        assert gr.media["BBBBBB"]["date"] is None
        assert im.updated_assets == [("a1", {"description": "Gramps title"})]
        s = summary_of(events).data
        assert s["descriptions_updated"] == 1 and s["errors"] == 0

    def test_moved_main_with_tagged_metadata_updates_the_file_only(self):
        self._mint("BBBBBB", "old1")
        stacks = [{"id": "s1", "primaryAssetId": "new1",
                   "assets": [{"id": "new1"}, {"id": "old1"}]}]
        new1 = asset("new1", "new.jpg")
        new1["tags"] = [{"value": "Sync/Description"}, {"value": "Sync/Date"}]
        new1["exifInfo"] = {"description": "Curated title",
                            "dateTimeOriginal": "1920-06-01T10:00:00Z"}
        im = FakeImmich(assets={"new1": new1, "old1": asset("old1", "old.jpg")},
                        stacks=stacks, tagged=set())
        gr = FakeGramps({"BBBBBB": {"gramps_id": "BBBBBB", "handle": "h1",
                                    "desc": "T", "path": "immich/old.jpg",
                                    "date": None,
                                    "attribute_list": [{"type": "Object ID", "value": "BBBBBB"}]}})
        preview = run_scan(im, gr)
        updates = actions(preview, "would_update")
        assert len(updates) == 1
        assert set(updates[0].data["cols"]) == {"file", "link", "description"}
        run_scan(im, gr, apply=True)
        media = gr.updated[0]
        assert media["path"] == "immich/new.jpg"
        assert media["desc"] == "T" and media["date"] is None
        assert new1["exifInfo"]["description"] == "T"
        attrs = {a["type"]: a["value"] for a in media["attribute_list"]}
        assert attrs["Immich ID"] == "new1"

    def test_tag_sweep_collects_all_pages(self):
        im = FakeImmich(assets={f"a{i}": asset(f"a{i}") for i in range(5)},
                        tagged={f"a{i}" for i in range(5)}, page_size=2)
        items, capped = asyncio.run(sync_immich._tagged_scope(im, "tag-1"))
        assert sorted(a["id"] for a in items) == [f"a{i}" for i in range(5)]
        assert not capped
        assert im.search_calls == 3

    def test_tag_sweep_cap_warns_and_proceeds(self, monkeypatch):
        monkeypatch.setattr(sync_immich, "_TAG_ASSET_CAP", 2)
        im = FakeImmich(assets={f"a{i}": asset(f"a{i}") for i in range(3)},
                        tagged={f"a{i}" for i in range(3)}, page_size=1)
        events = run_scan(im, FakeGramps())
        started = [e for e in events if e.kind == "started"][0]
        assert "CAPPED" in started.detail
        assert len(actions(events, "would_create")) == 2

    def test_tagged_primary_of_registered_variant_is_a_repoint_not_a_create(self):
        self._mint("BBBBBB", "old1")
        stacks = [{"id": "s1", "primaryAssetId": "new1",
                   "assets": [{"id": "new1"}, {"id": "old1"}]}]
        im = FakeImmich(
            assets={"new1": asset("new1", "new.jpg"), "old1": asset("old1", "old.jpg")},
            stacks=stacks, tagged={"new1"})
        gr = FakeGramps({"BBBBBB": {"gramps_id": "BBBBBB", "handle": "h1",
                                    "desc": "T", "path": "immich/old.jpg",
                                    "attribute_list": []}})
        events = run_scan(im, gr, apply=True)
        assert actions(events, "would_create") == []
        assert gr.created == []
        assert len(gr.updated) == 2 and gr.updated[0]["path"] == "immich/new.jpg"
        assert gr.updated[0]["desc"] == "T"

    def test_registered_asset_gone_from_immich_is_surfaced(self):
        self._mint("BBBBBB", "gone1")
        im = FakeImmich(assets={}, tagged=set())
        events = run_scan(im, FakeGramps({"BBBBBB": {"gramps_id": "BBBBBB", "handle": "h1", "path": "immich/x.jpg"}}))
        failed = actions(events, "failed")
        assert len(failed) == 1 and failed[0].gramps_id == "BBBBBB"

    def test_trashed_registered_asset_is_surfaced(self):
        self._mint("BBBBBB", "a1")
        a = asset("a1")
        a["isTrashed"] = True
        im = FakeImmich(assets={"a1": a}, tagged=set())
        events = run_scan(im, FakeGramps({"BBBBBB": {"gramps_id": "BBBBBB", "handle": "h1", "path": "immich/x.jpg"}}))
        failed = actions(events, "failed")
        assert len(failed) == 1 and "trash" in failed[0].detail

    def test_two_media_resolving_to_one_main_both_error(self):
        self._mint("G1G1G1", "o1")
        self._mint("G2G2G2", "o2")
        stacks = [{"id": "s1", "primaryAssetId": "o1",
                   "assets": [{"id": "o1"}, {"id": "o2"}]}]
        im = FakeImmich(assets={"o1": asset("o1"), "o2": asset("o2")}, stacks=stacks)
        gr = FakeGramps({"G1G1G1": {"gramps_id": "G1G1G1", "handle": "h1", "path": "immich/img.jpg"},
                         "G2G2G2": {"gramps_id": "G2G2G2", "handle": "h2", "path": "immich/img.jpg"}})
        events = run_scan(im, gr)
        failed = actions(events, "failed")
        assert len(failed) == 2
        assert all("same stack main" in f.detail for f in failed)
        assert actions(events, "would_update") == []

    def test_unmapped_path_errors_without_aborting_the_batch(self):
        self._mint("G1G1G1", "a1")
        self._mint("G2G2G2", "a2")
        a1 = asset("a1", path="/somewhere/else/x.jpg")
        a2 = asset("a2", "b.jpg")
        a2["tags"] = [{"value": "Sync/Description"}]
        a2["exifInfo"] = {"description": "Drifted"}
        im = FakeImmich(assets={"a1": a1, "a2": a2}, tagged=set())
        gr = FakeGramps({
            "G1G1G1": {"gramps_id": "G1G1G1", "handle": "h1", "desc": "t", "path": "x"},
            "G2G2G2": {"gramps_id": "G2G2G2", "handle": "h2", "desc": "t", "path": "immich/b.jpg"},
        })
        events = run_scan(im, gr)
        failed = actions(events, "failed")
        assert len(failed) == 1 and "path mapping" in failed[0].detail
        assert len(actions(events, "would_update")) == 1

    def test_detail_fetch_failure_is_surfaced(self):
        im = FakeImmich(assets={"a1": asset("a1")}, tagged={"a1"}, fail_detail={"a1"})
        events = run_scan(im, FakeGramps())
        failed = actions(events, "failed")
        assert len(failed) == 1 and "detail fetch failed" in failed[0].detail
        assert summary_of(events).data["errors"] == 1

    def test_missing_trigger_tag_aborts(self):
        im = FakeImmich(tag_name="Something/Else")
        with pytest.raises(SyncError) as exc:
            run_scan(im, FakeGramps())
        assert exc.value.status == 400

    def test_stacks_listing_failure_aborts(self):
        class NoStacksImmich(FakeImmich):
            async def list_stacks(self):
                raise ImmichError(500, "boom")

        with pytest.raises(SyncError) as exc:
            run_scan(NoStacksImmich(), FakeGramps())
        assert exc.value.status == 502

    def test_apply_create_mints_and_registers(self):
        im = FakeImmich(assets={"a1": asset("a1", "img1.jpg")}, tagged={"a1"})
        gr = FakeGramps()
        events = run_scan(im, gr, apply=True)
        assert len(gr.created) == 1
        assert [a["value"] for a in gr.created[0]["attribute_list"] if a["type"] == "Immich ID"] == ["a1"]
        assert summary_of(events).data["created"] == 1



def test_sync_counts_are_all_initialized():
    import inspect
    import re

    init = inspect.getsource(sync_immich.new_counts)
    declared = set(re.findall(r"\"(\w+)\"\s*:", init))
    src = (inspect.getsource(sync_immich.sync_assets)
           + inspect.getsource(sync_immich.update_synced)
           + inspect.getsource(sync_immich.sync_one_asset))
    used = set(re.findall(r"counts\[\"(\w+)\"\]", src))
    assert used <= declared, f"uninitialized counts keys: {used - declared}"


class TestSyncOneAsset:

    def _run(self, im, gr, asset_id, gramps_id=None):
        async def collect():
            return [e async for e in sync_immich.sync_one_asset(
                gr, [im], CFG, asset_id, gramps_id=gramps_id)]
        return asyncio.run(collect())

    def test_create_titles_by_file_name_and_seeds_nothing_else(self):
        a = asset("a1", "img.jpg")
        a["tags"] = [{"value": "Sync/Gramps"}, {"value": "Holiday"}]
        a["exifInfo"] = {"description": "Easter 1966", "latitude": 45.0, "longitude": -93.0}
        a["localDateTime"] = "1966-04-10T09:00:00Z"
        im = FakeImmich(assets={"a1": a})
        gr = FakeGramps(places=[{"handle": "ph1", "gramps_id": "P0001", "lat": "45.0", "long": "-93.0",
                                 "name": {"value": "Farm"}, "media_list": []}])
        events = self._run(im, gr, "a1")
        summary = summary_of(events)
        assert summary.data["created"] is True
        assert summary.data["title"] == "img.jpg"
        assert "date" not in gr.created[0] and gr.updated_places == []
        assert [(a["type"], a["value"]) for a in gr.created[0]["attribute_list"]] == [
            ("Immich ID", "a1"), ("Object ID", summary.data["gramps_id"])]
        assert gr.created[0]["gramps_id"] == summary.data["gramps_id"]

    def test_rerun_resumes_via_register_only(self):
        mint("BBBBBB", "a1")
        im = FakeImmich(assets={"a1": asset("a1")})
        gr = FakeGramps({"BBBBBB": {"gramps_id": "BBBBBB", "handle": "h1",
                                    "desc": "T", "path": "immich/img.jpg"}})
        events = self._run(im, gr, "a1")
        assert gr.created == []
        assert summary_of(events).data["created"] is False
        assert len(actions(events, "skipped")) == 1

    def test_primary_of_registered_variant_resumes_not_mints(self):
        mint("BBBBBB", "c1")
        p = asset("p1", "new.jpg")
        p["stack"] = {"primaryAssetId": "p1"}
        im = FakeImmich(assets={"p1": p, "c1": asset("c1", "old.jpg")},
                        stacks=[{"id": "s1", "primaryAssetId": "p1",
                                 "assets": [{"id": "p1"}, {"id": "c1"}]}])
        gr = FakeGramps({"BBBBBB": {"gramps_id": "BBBBBB", "handle": "h1",
                                    "desc": "T", "path": "immich/old.jpg"}})
        events = self._run(im, gr, "p1")
        assert gr.created == []
        assert summary_of(events).data["created"] is False
        assert len(actions(events, "skipped")) == 1

    def test_two_register_rows_through_the_stack_error(self):
        mint("G1G1G1", "c1")
        mint("G2G2G2", "c2")
        p = asset("p1")
        p["stack"] = {"primaryAssetId": "p1"}
        im = FakeImmich(assets={"p1": p},
                        stacks=[{"id": "s1", "primaryAssetId": "p1",
                                 "assets": [{"id": "p1"}, {"id": "c1"}, {"id": "c2"}]}])
        gr = FakeGramps({"G1G1G1": {"gramps_id": "G1G1G1", "handle": "h1", "path": "immich/img.jpg"},
                         "G2G2G2": {"gramps_id": "G2G2G2", "handle": "h2", "path": "immich/img.jpg"}})
        with pytest.raises(SyncError) as exc:
            self._run(im, gr, "p1")
        assert exc.value.status == 400 and "unstack them first" in exc.value.detail

    def test_unstacked_create_skips_stack_listing(self):
        im = FakeImmich(assets={"a1": asset("a1")})
        self._run(im, FakeGramps(), "a1")
        assert im.list_stacks_calls == 0

    def test_trashed_asset_refused(self):
        a = asset("a1")
        a["isTrashed"] = True
        with pytest.raises(SyncError) as exc:
            self._run(FakeImmich(assets={"a1": a}), FakeGramps(), "a1")
        assert exc.value.status == 400 and "trash" in exc.value.detail

    def test_stack_variant_refused(self):
        a = asset("a1")
        a["stack"] = {"primaryAssetId": "other"}
        with pytest.raises(SyncError) as exc:
            self._run(FakeImmich(assets={"a1": a}), FakeGramps(), "a1")
        assert exc.value.status == 400 and "variant" in exc.value.detail

    def test_missing_asset_404(self):
        with pytest.raises(SyncError) as exc:
            self._run(FakeImmich(), FakeGramps(), "nope")
        assert exc.value.status == 404

    def test_manual_gramps_id(self):
        im = FakeImmich(assets={"a1": asset("a1"), "a2": asset("a2")})
        gr = FakeGramps()
        events = self._run(im, gr, "a1", gramps_id="abcdef")
        assert summary_of(events).data["gramps_id"] == "ABCDEF"
        with pytest.raises(SyncError) as exc:
            self._run(im, gr, "a2", gramps_id="bad id")
        assert exc.value.status == 400 and "BADID contains" in exc.value.detail

    def _issued_before(self):
        gr = FakeGramps({"MNTD22": {"gramps_id": "MNTD22", "handle": "h9", "path": "immich/old.jpg"}})
        mint("MNTD22", "a9")
        return gr

    def test_create_never_reissues_a_live_id(self, script_ids):
        gr = self._issued_before()
        script_ids("MNTD22", "FRESH2")
        events = self._run(FakeImmich(assets={"a1": asset("a1")}), gr, "a1")
        assert summary_of(events).data["gramps_id"] == "FRESH2"
        assert [m["gramps_id"] for m in gr.created] == ["FRESH2"]

    def test_manual_id_issued_before_is_rejected(self):
        gr = self._issued_before()
        with pytest.raises(SyncError) as exc:
            self._run(FakeImmich(assets={"a1": asset("a1")}), gr, "a1", gramps_id="mntd22")
        assert exc.value.status == 409 and "already the ID" in exc.value.detail
        assert gr.created == []

    def test_with_codes_off_the_next_gramps_number_is_used(self):
        gr = FakeGramps({"O0007": {"gramps_id": "O0007", "handle": "h7", "path": "x.jpg"}})
        im = FakeImmich(assets={"a1": asset("a1")})
        cfg = SyncImmichConfig(path_mappings=(("/up/", "immich/"),), id_tag_prefix="", codes=False)

        async def collect():
            return [e async for e in sync_immich.sync_one_asset(gr, [im], cfg, "a1", gramps_id="TYPED2")]
        events = asyncio.run(collect())
        assert summary_of(events).data["gramps_id"] == "O0008" and im.upserted == []

    def test_manual_id_refuses_guarded_shapes(self):
        gr = FakeGramps()
        for gid in ("222222", "README"):
            with pytest.raises(SyncError) as exc:
                self._run(FakeImmich(assets={"a1": asset("a1")}), gr, "a1", gramps_id=gid)
            assert exc.value.status == 400 and "never used" in exc.value.detail
        assert gr.created == []



class TestUpdatePlan:
    MAPPED = SyncImmichConfig(path_mappings=(("/usr/src/app/upload/upload/", "immich/"),))

    def test_title_and_date_are_not_the_syncs_business(self):
        a = {"originalFileName": "img_0001.jpg",
             "exifInfo": {"description": "Grandma, 1920",
                          "dateTimeOriginal": "1920-06-01T10:00:00Z"},
             "tags": [{"value": "Sync/Description"}, {"value": "Sync/Date"}]}
        media = {"desc": "img_0001.jpg", "date": None, "checksum": "c"}
        assert sync_immich.update_plan(a, media, self.MAPPED) == {}

    def test_in_sync(self):
        a = {"exifInfo": {"description": "T",
                          "dateTimeOriginal": "1955-07-14T10:00:00Z"},
             "tags": [{"value": "Sync/Description"}, {"value": "Sync/Date"}]}
        media = {"desc": "T", "checksum": "c", "date": {"dateval": [14, 7, 1955, False],
                                                        "modifier": 0, "quality": 0, "text": ""}}
        assert sync_immich.update_plan(a, media, self.MAPPED) == {}

    def test_never_clears_gramps_date(self):
        media = {"desc": "t", "checksum": "c", "date": {"dateval": [1, 1, 1920, False],
                                                        "modifier": 0, "quality": 0, "text": ""}}
        assert sync_immich.update_plan({"tags": []}, media, self.MAPPED) == {}

    def test_repoints_changed_file(self):
        a = {"originalPath": "/usr/src/app/upload/upload/u1/new.jpg", "tags": []}
        media = {"desc": "t", "path": "immich/u1/old.jpg", "checksum": "c"}
        cols = sync_immich.update_plan(a, media, self.MAPPED)
        assert set(cols) == {"file"}
        assert "immich/u1/new.jpg" in cols["file"]

    def test_same_file_no_repoint(self):
        a = {"originalPath": "/usr/src/app/upload/upload/u1/a.jpg", "tags": []}
        media = {"desc": "t", "path": "immich/u1/a.jpg", "checksum": "c"}
        assert sync_immich.update_plan(a, media, self.MAPPED) == {}

    def test_missing_checksum_is_a_column(self):
        a = {"originalPath": "/usr/src/app/upload/upload/u1/a.jpg", "tags": []}
        media = {"desc": "t", "path": "immich/u1/a.jpg", "checksum": ""}
        assert sync_immich.update_plan(a, media, self.MAPPED) == {"checksum": "missing"}

    def test_unmapped_path_hard_fails(self):
        with pytest.raises(SyncError):
            sync_immich.update_plan(
                {"originalPath": "/somewhere/else/a.jpg", "tags": []},
                {"desc": "t", "path": "immich/u1/a.jpg"},
                self.MAPPED,
            )

    def test_a_missing_object_id_is_a_column(self):
        media = {"gramps_id": "BBBBBB", "desc": "t", "checksum": "c"}
        assert sync_immich.update_plan({"tags": []}, media, self.MAPPED) == {"Object ID": "new"}

    @pytest.mark.parametrize("value", ["BBBBBB", "K7MPQR"])
    def test_an_object_id_present_is_never_planned_over(self, value):
        media = {"gramps_id": "BBBBBB", "desc": "t", "checksum": "c",
                 "attribute_list": [sync_immich._attr("Object ID", value)]}
        assert sync_immich.update_plan({"tags": []}, media, self.MAPPED) == {}


class TestImmichFieldsStayInImmich:


    def test_the_immich_description_and_date_never_change_the_media(self):
        mint("BBBBBB", "a1")
        a = asset("a1")
        a["exifInfo"] = {"description": "Grandma at the lake", "dateTimeOriginal": "1955-07-14T10:00:00Z"}
        im = FakeImmich(assets={"a1": a})
        gr = FakeGramps({"BBBBBB": {"gramps_id": "BBBBBB", "handle": "h1", "date": None,
                                    "desc": "Grandma, 1920", "path": "immich/img.jpg",
                                    "attribute_list": [{"type": "Immich ID", "value": "a1"},
                                                       {"type": "Object ID", "value": "BBBBBB"}]}})
        events = run_scan(im, gr)
        updates = actions(events, "would_update")
        assert len(updates) == 1 and set(updates[0].data["cols"]) == {"description"}
        run_scan(im, gr, apply=True)
        assert gr.updated == [] and gr.media["BBBBBB"]["date"] is None
        assert a["exifInfo"]["description"] == "Grandma, 1920"

    def test_gps_and_the_description_seed_nothing_on_create(self):
        a = asset("a1", "img.jpg")
        a["exifInfo"] = {"description": "Easter 1966", "latitude": 45.0, "longitude": -93.0,
                         "dateTimeOriginal": "1966-04-10T00:00:00Z"}
        im = FakeImmich(assets={"a1": a}, tagged={"a1"})
        gr = FakeGramps(places=[{"handle": "ph1", "gramps_id": "P0001", "lat": "45.0", "long": "-93.0",
                                 "name": {"value": "Farm"}, "media_list": []}])
        events = run_scan(im, gr, apply=True)
        assert actions(events, "created")[0].title == "img.jpg"
        assert gr.created[0]["desc"] == "img.jpg" and "date" not in gr.created[0]
        assert gr.updated_places == [] and [e for e in events if e.entity == "place"] == []


class TestPersonMap:
    def test_people_without_the_attribute_map_nothing(self):
        assert sync_immich.person_map([{"handle": "h1", "attribute_list": [{"type": "Nickname", "value": "Ed"}]}]) == {}

    def test_maps_every_immich_person_id_to_its_handle(self):
        people = [linked("abc123", "uuid-1", "uuid-2"), linked("def456", "uuid-3"),
                  {"handle": "ghi789", "attribute_list": [{"type": PERSON_ATTR, "value": "  "}]}]
        assert sync_immich.person_map(people) == {"uuid-1": "abc123", "uuid-2": "abc123", "uuid-3": "def456"}

    def test_loads_from_gramps(self):
        gr = FakeGramps(people={"h-ed": linked("h-ed", "uuid-ed")})
        assert asyncio.run(sync_immich.load_person_map(gr)) == {"uuid-ed": "h-ed"}


class TestPartnerFaces:


    def _cfg(self, tmp_path):
        return SyncImmichConfig(path_mappings=(("/up/", "immich/"),), id_tag_prefix="")

    def _gramps(self):
        return FakeGramps(people={"h-ed": linked("h-ed", "uuid-ed")})

    def test_partner_owned_asset_uses_partner_faces(self, tmp_path):
        a = asset("a1")
        a["ownerId"] = "partner-uid"
        im = FakeImmich(assets={"a1": a}, tagged={"a1"}, me_id="primary-uid")
        partner = FakeImmich(me_id="partner-uid",
                             faces={"a1": [{"person": {"id": "uuid-ed", "name": "Ed"}}]})
        gr = self._gramps()
        events = run_scan(im, gr, apply=True, cfg=self._cfg(tmp_path), partner=partner)
        assert partner.faces_requested == ["a1"]
        assert im.faces_requested == []
        linked = [e for e in events if e.entity == "face" and e.action == "created"]
        assert len(linked) == 1 and linked[0].title == "Ed"
        assert gr.updated_people[0]["media_list"][0]["ref"] == gr.created[0]["handle"]

    def test_primary_owned_asset_stays_on_the_primary(self, tmp_path):
        a = asset("a1")
        a["ownerId"] = "primary-uid"
        im = FakeImmich(assets={"a1": a}, tagged={"a1"}, me_id="primary-uid",
                        faces={"a1": [{"person": {"id": "uuid-ed", "name": "Ed"}}]})
        partner = FakeImmich(me_id="partner-uid")
        gr = self._gramps()
        run_scan(im, gr, apply=True, cfg=self._cfg(tmp_path), partner=partner)
        assert im.faces_requested == ["a1"]
        assert partner.faces_requested == []
        assert len(gr.updated_people) == 1

    def test_partner_me_id_resolved_once(self, tmp_path):
        a1, a2 = asset("a1", "x.jpg"), asset("a2", "y.jpg")
        a1["ownerId"] = a2["ownerId"] = "partner-uid"
        im = FakeImmich(assets={"a1": a1, "a2": a2}, tagged={"a1", "a2"}, me_id="primary-uid")
        partner = FakeImmich(me_id="partner-uid")
        run_scan(im, FakeGramps(), apply=True, cfg=self._cfg(tmp_path), partner=partner)
        assert partner.get_me_calls == 1
        assert sorted(partner.faces_requested) == ["a1", "a2"]

    def test_partner_unset_personless_faces_skip_silently(self, tmp_path):
        a = asset("a1")
        a["ownerId"] = "partner-uid"
        im = FakeImmich(assets={"a1": a}, tagged={"a1"},
                        faces={"a1": [{"person": None}, {"id": "f2"}]})
        gr = self._gramps()
        events = run_scan(im, gr, apply=True, cfg=self._cfg(tmp_path))
        assert im.get_me_calls == 0
        assert [e for e in events if e.entity == "face"] == []
        assert gr.updated_people == []
        assert summary_of(events).data["errors"] == 0

    def test_partner_get_me_failure_falls_back_and_surfaces(self, tmp_path):
        class BrokenMe(FakeImmich):
            async def get_me(self):
                raise ImmichError(500, "boom")

        a = asset("a1")
        a["ownerId"] = "partner-uid"
        im = FakeImmich(assets={"a1": a}, tagged={"a1"},
                        faces={"a1": [{"person": {"id": "uuid-ed", "name": "Ed"}}]})
        partner = BrokenMe(me_id="partner-uid")
        gr = self._gramps()
        events = run_scan(im, gr, apply=True, cfg=self._cfg(tmp_path), partner=partner)
        failed = [e for e in events if e.entity == "face" and e.action == "failed"]
        assert len(failed) == 1 and "partner" in failed[0].detail
        assert im.faces_requested == ["a1"]
        assert partner.faces_requested == []
        assert summary_of(events).data["created"] == 1


class TestTwoAccountScan:


    def _run(self, gramps, accounts, **kw):
        async def collect():
            return [e async for e in sync_immich.sync_assets(
                gramps, accounts, CFG, **kw)]
        return asyncio.run(collect())

    def _owned(self, aid, owner, name="img.jpg"):
        a = asset(aid, name)
        a["ownerId"] = owner
        return a

    def test_partner_tagged_asset_is_a_create_candidate(self):
        a = FakeImmich(assets={"a1": self._owned("a1", "user-a")},
                       tagged=set(), me_id="user-a")
        b = FakeImmich(assets={"b1": self._owned("b1", "user-b")},
                       tagged={"b1"}, me_id="user-b")
        events = self._run(FakeGramps(), [a, b])
        creates = actions(events, "would_create")
        assert [e.source_id for e in creates] == ["b1"]

    def test_asset_tagged_in_both_accounts_dedupes(self):
        shared = self._owned("s1", "user-a")
        a = FakeImmich(assets={"s1": shared}, tagged={"s1"}, me_id="user-a")
        b = FakeImmich(assets={"s1": shared}, tagged={"s1"}, me_id="user-b")
        events = self._run(FakeGramps(), [a, b])
        assert len(actions(events, "would_create")) == 1

    def test_missing_tag_in_one_account_warns_and_continues(self):
        a = FakeImmich(assets={"a1": self._owned("a1", "user-a")},
                       tagged={"a1"}, me_id="user-a")
        b = FakeImmich(assets={}, tagged=set(), tag_name="Other/Tag",
                       me_id="user-b")
        events = self._run(FakeGramps(), [a, b])
        assert [e.source_id for e in actions(events, "would_create")] == ["a1"]
        warns = [e for e in actions(events, "skipped")
                 if "trigger tag" in (e.detail or "")]
        assert len(warns) == 1 and "user-b" in warns[0].detail

    def test_missing_tag_everywhere_is_an_error(self):
        a = FakeImmich(assets={}, tagged=set(), tag_name="Nope/A", me_id="user-a")
        b = FakeImmich(assets={}, tagged=set(), tag_name="Nope/B", me_id="user-b")
        with pytest.raises(SyncError) as exc:
            self._run(FakeGramps(), [a, b])
        assert exc.value.status == 400

    def test_stacks_merge_across_accounts(self):
        stacks_b = [{"id": "s1", "primaryAssetId": "p1",
                     "assets": [{"id": "p1"}, {"id": "c1"}]}]
        a = FakeImmich(assets={}, tagged=set(), me_id="user-a")
        b = FakeImmich(assets={"p1": self._owned("p1", "user-b"),
                               "c1": self._owned("c1", "user-b")},
                       stacks=stacks_b, tagged={"p1", "c1"}, me_id="user-b")
        events = self._run(FakeGramps(), [a, b])
        assert [e.source_id for e in actions(events, "would_create")] == ["p1"]
        assert actions(events, "failed") == []

    def test_tags_union_across_accounts_and_the_owner_keeps_its_own(self):
        base = self._owned("m1", "user-b")
        owner_view = {**base, "tags": [{"value": "Sync/Gramps"}, {"value": "ID/OLDONE"}]}
        other_view = {**base, "tags": [{"value": "Holiday"}]}
        a = FakeImmich(assets={"m1": other_view}, tagged=set(), me_id="user-a")
        b = FakeImmich(assets={"m1": owner_view}, tagged={"m1"}, me_id="user-b")
        merged = asyncio.run(sync_immich._merged_one([a, b], "m1"))
        assert sync_immich.tag_values(merged) == {"sync/gramps", "id/oldone", "holiday"}
        assert sync_immich.owner_tag_values(merged) == {"sync/gramps", "id/oldone"}
        events = self._run(FakeGramps(), [a, b])
        assert actions(events, "would_create")[0].data["cols"] == {"title": "img.jpg"}

    def test_faces_read_via_the_owning_account(self):
        a = FakeImmich(assets={"b1": self._owned("b1", "user-b")},
                       tagged=set(), me_id="user-a")
        b = FakeImmich(assets={"b1": self._owned("b1", "user-b")},
                       tagged={"b1"}, me_id="user-b",
                       faces={"b1": [{"person": {"id": "uuid-ed", "name": "Ed"}}]})
        gr = FakeGramps(people={"h-ed": linked("h-ed", "uuid-ed")})
        self._run(gr, [a, b], apply=True)
        assert b.faces_requested == ["b1"]
        assert a.faces_requested == []
        assert len(gr.updated_people) == 1


class TestAccountRobustness:

    def test_pick_faces_probes_past_a_broken_first_account(self):
        class BrokenMe(FakeImmich):
            async def get_me(self):
                raise ImmichError(500, "boom")

        broken = BrokenMe(me_id="user-a")
        owner = FakeImmich(me_id="user-b")
        client, err = asyncio.run(sync_immich.owner_client(
            [broken, owner], {"ownerId": "user-b"}))
        assert client is owner and err is None

    def test_pick_faces_falls_back_with_error_when_no_probe_matches(self):
        class BrokenMe(FakeImmich):
            async def get_me(self):
                raise ImmichError(500, "boom")

        a = FakeImmich(me_id="user-a")
        broken = BrokenMe(me_id="user-b")
        client, err = asyncio.run(sync_immich.owner_client(
            [a, broken], {"ownerId": "user-b"}))
        assert client is a and err and "identity lookup failed" in err

    def test_merge_copies_unknown_owner_falls_back_to_plain_union(self):
        copies = [
            ("u1", {"ownerId": "unknown", "tags": [{"value": "Holiday"}]}),
            ("u2", {"ownerId": "unknown", "tags": [{"value": "ID/ABC123"}]}),
        ]
        merged = sync_immich._merge_copies(copies)
        assert {t["value"] for t in merged["tags"]} == {"Holiday", "ID/ABC123"}
        assert sync_immich.owner_tag_values(merged) is None

    def test_merged_one_mixed_errors_is_a_502_not_a_404(self):
        class Down(FakeImmich):
            async def get_asset(self, asset_id):
                raise ImmichError(0, "request failed")

        with pytest.raises(SyncError) as exc:
            asyncio.run(sync_immich._merged_one(
                [FakeImmich(), Down()], "nope"))
        assert exc.value.status == 502

    def test_merged_one_all_404_stays_404(self):
        with pytest.raises(SyncError) as exc:
            asyncio.run(sync_immich._merged_one(
                [FakeImmich(), FakeImmich(me_id="me-2")], "nope"))
        assert exc.value.status == 404

    def test_merged_one_survives_a_broken_get_me(self):
        class BrokenMe(FakeImmich):
            async def get_me(self):
                raise ImmichError(500, "boom")

        a = asset("a1")
        got = asyncio.run(sync_immich._merged_one(
            [BrokenMe(assets={"a1": a}), FakeImmich(me_id="me-2")], "a1"))
        assert got["id"] == "a1"


class TestIdTags:


    def _mint(self, gid, source_id):
        mint(gid, source_id)

    def _media(self, gid="BBBBBB", asset_id="a1"):
        return {gid: {"gramps_id": gid, "handle": "h1", "desc": "t",
                      "path": "immich/img.jpg",
                      "attribute_list": [{"type": "Immich ID", "value": asset_id},
                                         {"type": "Object ID", "value": gid}]}}

    def test_plan_proposes_a_missing_tag(self):
        assert sync_immich.id_tag_plan(asset("a1"), "BBBBBB", ID_CFG) == {"id tag": "ID/BBBBBB"}

    def test_plan_is_quiet_when_the_tag_is_present(self):
        a = asset("a1")
        a["tags"] = [{"value": "ID/BBBBBB"}]
        assert sync_immich.id_tag_plan(a, "BBBBBB", ID_CFG) == {}

    def test_plan_flags_a_stale_id_tag(self):
        a = asset("a1")
        a["tags"] = [{"value": "ID/OLDONE"}]
        cols = sync_immich.id_tag_plan(a, "BBBBBB", ID_CFG)
        assert "ID/BBBBBB" in cols["id tag"] and "replaces" in cols["id tag"]

    def test_plan_disabled_by_empty_prefix(self):
        assert sync_immich.id_tag_plan(asset("a1"), "BBBBBB", CFG) == {}

    def test_plan_skips_when_the_owner_is_unknown(self):
        a = asset("a1")
        a[sync_immich._OWNER_TAGS_KEY] = None
        assert sync_immich.id_tag_plan(a, "BBBBBB", ID_CFG) == {}

    def test_create_tags_via_the_owning_account(self):
        a = asset("a1")
        a["ownerId"] = "user-b"
        fh = FakeImmich(assets={"a1": a}, tagged=set(), me_id="user-a")
        peter = FakeImmich(assets={"a1": a}, tagged={"a1"}, me_id="user-b")
        gr = FakeGramps()
        events = run_scan(fh, gr, apply=True, cfg=ID_CFG, partner=peter)
        gid = gr.created[0]["gramps_id"]
        assert peter.upserted == [f"ID/{gid}"]
        assert fh.upserted == []
        assert peter.tagged_assets == [(peter.extra_tags[f"id/{gid.lower()}"]["id"], "a1")]
        assert [e.action for e in events if e.entity == "tag"] == ["created"]
        assert summary_of(events).data["id_tags_written"] == 1

    def test_tag_present_only_in_the_other_account_still_writes(self):
        self._mint("BBBBBB", "a1")
        owner_view = titled(asset("a1"))
        owner_view["ownerId"] = "user-b"
        other_view = {**owner_view, "tags": [{"value": "ID/BBBBBB"}]}
        fh = FakeImmich(assets={"a1": other_view}, tagged=set(), me_id="user-a")
        peter = FakeImmich(assets={"a1": owner_view}, tagged=set(), me_id="user-b")
        gr = FakeGramps(self._media())
        preview = run_scan(fh, gr, cfg=ID_CFG, partner=peter)
        updates = actions(preview, "would_update")
        assert len(updates) == 1 and updates[0].data["cols"] == {"id tag": "ID/BBBBBB"}
        run_scan(fh, gr, apply=True, cfg=ID_CFG, partner=peter)
        assert peter.upserted == ["ID/BBBBBB"] and fh.upserted == []

    def test_tag_only_change_never_puts_the_media_to_gramps(self):
        self._mint("BBBBBB", "a1")
        im = FakeImmich(assets={"a1": asset("a1")}, tagged=set())
        gr = FakeGramps(self._media())
        events = run_scan(im, gr, apply=True, cfg=ID_CFG)
        assert im.upserted == ["ID/BBBBBB"]
        assert gr.updated == []
        assert summary_of(events).data["id_tags_written"] == 1

    def test_existing_tag_is_left_alone(self):
        self._mint("BBBBBB", "a1")
        a = titled(asset("a1"))
        a["tags"] = [{"value": "ID/BBBBBB"}]
        im = FakeImmich(assets={"a1": a}, tagged=set())
        gr = FakeGramps(self._media())
        events = run_scan(im, gr, apply=True, cfg=ID_CFG)
        assert im.upserted == [] and im.tagged_assets == []
        assert summary_of(events).data["skipped"] == 1

    def test_stale_id_tag_is_removed(self):
        self._mint("BBBBBB", "a1")
        a = asset("a1")
        a["tags"] = [{"value": "ID/OLDONE"}]
        im = FakeImmich(assets={"a1": a}, tagged=set())
        im.extra_tags["id/oldone"] = {"id": "tag-old", "value": "ID/OLDONE", "name": "OLDONE"}
        gr = FakeGramps(self._media())
        run_scan(im, gr, apply=True, cfg=ID_CFG)
        assert im.upserted == ["ID/BBBBBB"]
        assert im.untagged_assets == [("tag-old", "a1")]

    def test_preview_writes_no_tags(self):
        self._mint("BBBBBB", "a1")
        im = FakeImmich(assets={"a1": asset("a1")}, tagged=set())
        gr = FakeGramps(self._media())
        run_scan(im, gr, cfg=ID_CFG)
        assert im.upserted == [] and im.tagged_assets == []

    def test_tag_write_failure_is_best_effort(self):
        im = FakeImmich(assets={"a1": asset("a1")}, tagged={"a1"})
        im.fail_tag_write = True
        gr = FakeGramps()
        events = run_scan(im, gr, apply=True, cfg=ID_CFG)
        assert len(gr.created) == 1
        failed = [e for e in events if e.entity == "tag" and e.action == "failed"]
        assert len(failed) == 1 and "boom" in failed[0].detail
        assert summary_of(events).data["created"] == 1
        assert summary_of(events).data["errors"] == 1

    def test_disabled_prefix_writes_nothing(self):
        im = FakeImmich(assets={"a1": asset("a1")}, tagged={"a1"})
        run_scan(im, FakeGramps(), apply=True, cfg=CFG)
        assert im.upserted == []


URL_CFG = SyncImmichConfig(path_mappings=(("/up/", "immich/"),), id_tag_prefix="",
                           public_url="https://i.example")


def object_ids(media):
    return [a["value"] for a in media.get("attribute_list") or [] if a["type"] == "Object ID"]


def items(events):
    return [e for e in events if e.kind == "item"]


class TestObjectId:

    def _synced(self, *values, gid="BBBBBB", aid="a1", attrs=()):
        mint(gid, aid)
        return FakeGramps({gid: {"gramps_id": gid, "handle": "h1", "desc": "t", "path": "immich/img.jpg",
                                 "attribute_list": [*attrs, *({"type": "Object ID", "value": v}
                                                              for v in values)]}})

    def _in_step(self):
        return FakeImmich(assets={"a1": titled(asset("a1"))})

    def _one(self, gr, im, update=True, cfg=CFG, gramps_id=None):
        async def collect():
            return [e async for e in sync_immich.sync_one_asset(
                gr, [im], cfg, "a1", gramps_id=gramps_id, update=update)]
        return asyncio.run(collect())

    def test_a_new_media_carries_its_gramps_id_as_its_object_id(self):
        im = FakeImmich(assets={"a1": asset("a1")}, tagged={"a1"})
        gr = FakeGramps()
        run_scan(im, gr, apply=True, cfg=URL_CFG)
        (media,) = gr.created
        assert [(a["type"], a["value"]) for a in media["attribute_list"]] == [
            ("Immich ID", "a1"), ("Immich URL", "https://i.example/photos/a1"),
            ("Object ID", media["gramps_id"])]

    def test_with_codes_off_the_object_id_is_the_gramps_number(self):
        gr = FakeGramps({"O0007": {"gramps_id": "O0007", "handle": "h7", "path": "x.jpg"}})
        cfg = SyncImmichConfig(path_mappings=(("/up/", "immich/"),), id_tag_prefix="", codes=False)
        events = self._one(gr, FakeImmich(assets={"a1": asset("a1")}), update=False, cfg=cfg)
        assert summary_of(events).data["gramps_id"] == "O0008"
        assert object_ids(gr.media["O0008"]) == ["O0008"]

    def test_a_typed_code_becomes_the_object_id_as_normalized(self):
        gr = FakeGramps()
        self._one(gr, FakeImmich(assets={"a1": asset("a1")}), update=False, gramps_id="abc-def")
        assert object_ids(gr.media["ABCDEF"]) == ["ABCDEF"]

    def test_a_synced_media_without_one_gets_it_on_the_update_pass(self):
        im, gr = self._in_step(), self._synced()
        preview = run_scan(im, gr)
        assert [(e.action, e.data["cols"]) for e in items(preview)] == [
            ("would_update", {"Object ID": "new"})]
        assert gr.updated == []
        events = run_scan(im, gr, apply=True)
        assert [(e.action, e.data["cols"]) for e in items(events)] == [("updated", {"Object ID": "new"})]
        assert len(gr.updated) == 1 and object_ids(gr.media["BBBBBB"]) == ["BBBBBB"]
        s = summary_of(events).data
        assert (s["attributes_updated"], s["errors"]) == (1, 0)
        assert items(run_scan(im, gr, apply=True)) == [] and len(gr.updated) == 1

    @pytest.mark.parametrize("value", ["BBBBBB", "bbb-bbb", " BBB BBB "])
    def test_an_object_id_matching_the_gramps_id_is_left_alone(self, value):
        im, gr = self._in_step(), self._synced(value)
        assert items(run_scan(im, gr)) == []
        events = run_scan(im, gr, apply=True)
        assert items(events) == [] and gr.updated == []
        assert object_ids(gr.media["BBBBBB"]) == [value]
        assert summary_of(events).data["skipped"] == 1

    def test_a_differing_object_id_is_kept_with_a_notice(self):
        im, gr = self._in_step(), self._synced("K7MPQR")
        for apply in (False, True):
            events = run_scan(im, gr, apply=apply)
            rows = [(e.action, e.entity, e.source_id, e.gramps_id, e.title, e.detail) for e in items(events)]
            assert rows == [("skipped", "media", "a1", "BBBBBB", "t",
                             "Object ID K7MPQR differs from Gramps ID BBBBBB; left as it is")]
            assert summary_of(events).data["errors"] == 0
        assert gr.updated == [] and object_ids(gr.media["BBBBBB"]) == ["K7MPQR"]

    def test_an_apply_for_other_photos_leaves_out_the_notice(self):
        im, gr = self._in_step(), self._synced("K7MPQR")
        assert items(run_scan(im, gr, apply=True, selected={"media:zz"})) == []
        events = run_scan(im, gr, apply=True, selected={"media:a1"})
        assert [(e.action, e.source_id) for e in items(events)] == [("skipped", "a1")]
        assert gr.updated == []

    @pytest.mark.parametrize("values", [("BBBBBB", "K7MPQR"), ("BBBBBB", "BBBBBB")])
    def test_several_object_ids_are_left_with_a_notice(self, values):
        im, gr = self._in_step(), self._synced(*values)
        events = run_scan(im, gr, apply=True)
        assert [(e.action, e.detail) for e in items(events)] == [
            ("skipped", f"2 Object IDs ({', '.join(values)}) for Gramps ID BBBBBB; left as they are")]
        assert gr.updated == [] and object_ids(gr.media["BBBBBB"]) == list(values)
        assert summary_of(events).data["errors"] == 0

    def test_a_differing_object_id_survives_a_repointed_file(self):
        im = FakeImmich(assets={"a1": titled(asset("a1", "new.jpg"))})
        gr = self._synced("K7MPQR")
        events = run_scan(im, gr, apply=True)
        assert [e.action for e in items(events)] == ["skipped", "updated"]
        assert set(actions(events, "updated")[0].data["cols"]) == {"file"}
        media = gr.media["BBBBBB"]
        assert media["path"] == "immich/new.jpg" and object_ids(media) == ["K7MPQR"]
        assert summary_of(events).data["attributes_updated"] == 0

    def test_a_blank_object_id_is_filled_not_doubled(self):
        im, gr = self._in_step(), self._synced("")
        run_scan(im, gr, apply=True)
        assert object_ids(gr.media["BBBBBB"]) == ["BBBBBB"]

    def test_adding_never_replaces_one_already_there(self):
        media = {"gramps_id": "BBBBBB", "attribute_list": [sync_immich._attr("Object ID", "K7MPQR")]}
        codes.add_object_id(media)
        assert object_ids(media) == ["K7MPQR"]

    @pytest.mark.parametrize("before,after", [((), ["BBBBBB"]), (("BBBBBB",), ["BBBBBB"]),
                                              (("K7MPQR",), ["K7MPQR"])])
    def test_the_link_repair_never_replaces_the_object_id(self, before, after):
        stacks = [{"id": "s1", "primaryAssetId": "new1", "assets": [{"id": "new1"}, {"id": "old1"}]}]
        im = FakeImmich(assets={"new1": titled(asset("new1")), "old1": asset("old1")}, stacks=stacks)
        gr = self._synced(*before, aid="old1",
                          attrs=[{"type": "Immich URL", "value": "https://i.example/photos/old1"}])
        events = run_scan(im, gr, apply=True, cfg=URL_CFG)
        media = gr.media["BBBBBB"]
        attrs = [(a["type"], a["value"]) for a in media["attribute_list"]]
        assert ("Immich ID", "new1") in attrs and ("Immich URL", "https://i.example/photos/new1") in attrs
        assert object_ids(media) == after and len(gr.updated) == 1
        s = summary_of(events).data
        assert (s["links_updated"], s["attributes_updated"], s["errors"]) == (1, 0 if before else 1, 0)

    def test_the_stack_main_repoint_adds_the_object_id_alongside(self):
        stacks = [{"id": "s1", "primaryAssetId": "new1", "assets": [{"id": "new1"}, {"id": "old1"}]}]
        im = FakeImmich(assets={"new1": titled(asset("new1", "new.jpg")), "old1": asset("old1", "old.jpg")},
                        stacks=stacks, tagged={"new1"})
        gr = self._synced(aid="old1")
        preview = run_scan(im, gr)
        assert set(actions(preview, "would_update")[0].data["cols"]) == {"file", "link", "Object ID"}
        run_scan(im, gr, apply=True)
        assert gr.created == [] and object_ids(gr.media["BBBBBB"]) == ["BBBBBB"]

    def test_a_merged_media_keeps_its_merge_record(self):
        merged = [{"type": "Merged Gramps ID", "value": "CCCCCC"}]
        im, gr = self._in_step(), self._synced(attrs=merged)
        run_scan(im, gr, apply=True)
        media = gr.media["BBBBBB"]
        assert [a["value"] for a in media["attribute_list"] if a["type"] == "Merged Gramps ID"] == ["CCCCCC"]
        assert object_ids(media) == ["BBBBBB"]
        assert items(run_scan(im, gr, apply=True)) == []

    def test_a_photo_in_two_accounts_gets_one_object_id(self):
        owned = {**titled(asset("a1")), "ownerId": "user-b"}
        fh = FakeImmich(assets={"a1": dict(owned)}, me_id="user-a")
        peter = FakeImmich(assets={"a1": dict(owned)}, me_id="user-b")
        gr = self._synced()
        events = run_scan(fh, gr, apply=True, partner=peter)
        assert len(gr.updated) == 1 and object_ids(gr.media["BBBBBB"]) == ["BBBBBB"]
        assert summary_of(events).data["attributes_updated"] == 1

    def test_the_single_photo_sync_adds_it_and_the_resume_leaves_the_media(self):
        im, gr = self._in_step(), self._synced()
        self._one(gr, im, update=False)
        assert gr.updated == []
        events = self._one(gr, im)
        assert summary_of(events).data["updated"] == {"Object ID": "new"}
        assert object_ids(gr.media["BBBBBB"]) == ["BBBBBB"]
        assert summary_of(self._one(gr, im)).data["updated"] == {} and len(gr.updated) == 1

    def test_the_single_photo_sync_passes_the_notice_on(self):
        im, gr = self._in_step(), self._synced("K7MPQR")
        events = self._one(gr, im)
        assert [e.detail for e in actions(events, "skipped")] == [
            "already in Gramps", "Object ID K7MPQR differs from Gramps ID BBBBBB; left as it is"]
        assert gr.updated == [] and summary_of(events).data["errors"] == 0


class TestImmichConfig:
    def _cfg(self, tmp_path, immich_block):
        cfg = tmp_path / "config.yaml"
        cfg.write_text(
            "gramps: {base_url: x, username: u, password: p}\n"
            f"immich:\n  {immich_block}\n"
        )
        from bifrost.core.config import load_config
        return load_config(cfg)

    def test_sync_tag_defaults_and_overrides(self, tmp_path):
        assert self._cfg(tmp_path, "public_url: x").sync_immich.sync_tag == "Sync/Gramps"
        assert self._cfg(tmp_path, 'sync_tag: "Gramps/Queue"').sync_immich.sync_tag == "Gramps/Queue"

    def test_sync_tag_whitespace_stripped(self, tmp_path):
        assert self._cfg(tmp_path, 'sync_tag: "Sync/Gramps  "').sync_immich.sync_tag == "Sync/Gramps"

    def test_id_tag_prefix_defaults_on(self, tmp_path):
        assert self._cfg(tmp_path, "public_url: x").sync_immich.id_tag_prefix == "ID"

    def test_id_tag_prefix_empty_disables(self, tmp_path):
        assert self._cfg(tmp_path, 'id_tag_prefix: ""').sync_immich.id_tag_prefix == ""

    def test_id_tag_prefix_custom_and_normalized(self, tmp_path):
        assert self._cfg(tmp_path, 'id_tag_prefix: "Gramps/"').sync_immich.id_tag_prefix == "Gramps"


class TestFaceRects:
    FACE = {"boundingBoxX1": 1104, "boundingBoxY1": 644,
            "boundingBoxX2": 1205, "boundingBoxY2": 772,
            "imageWidth": 2312, "imageHeight": 1440}


    def _cfg(self, tmp_path):
        return SyncImmichConfig(path_mappings=(("/up/", "immich/"),), id_tag_prefix="")

    def test_face_rect_math(self):
        assert sync_immich._face_rect(self.FACE) == [47, 43, 53, 55]
        assert sync_immich._face_rect({**self.FACE, "imageWidth": 0}) == []
        assert sync_immich._face_rect(
            {**self.FACE, "boundingBoxX2": self.FACE["boundingBoxX1"]}) == []
        near_edge = {"boundingBoxX1": 5, "boundingBoxY1": 5,
                     "boundingBoxX2": 100, "boundingBoxY2": 100,
                     "imageWidth": 100, "imageHeight": 100}
        assert all(0 <= v <= 100 for v in sync_immich._face_rect(near_edge))

    def test_new_link_gets_padded_rect(self, tmp_path):
        im = FakeImmich(assets={"a1": asset("a1")}, tagged={"a1"},
                        faces={"a1": [{"person": {"id": "uuid-ed", "name": "Ed"},
                                       **self.FACE}]})
        gr = FakeGramps(people={"h-ed": linked("h-ed", "uuid-ed")})
        run_scan(im, gr, apply=True, cfg=self._cfg(tmp_path))
        ref = gr.updated_people[0]["media_list"][0]
        assert ref["rect"] == [47, 43, 53, 55]

    def _resume(self, im, gr, cfg):
        async def collect():
            return [e async for e in sync_immich.sync_one_asset(
                gr, [im], cfg, "a1")]
        return asyncio.run(collect())

    def test_empty_rect_healed_on_resync(self, tmp_path):
        mint("BBBBBB", "a1")
        im = FakeImmich(assets={"a1": asset("a1")},
                        faces={"a1": [{"person": {"id": "uuid-ed", "name": "Ed"},
                                       **self.FACE}]})
        gr = FakeGramps(
            media={"BBBBBB": {"gramps_id": "BBBBBB", "handle": "h1",
                              "desc": "T", "path": "immich/img.jpg"}},
            people={"h-ed": linked("h-ed", "uuid-ed", media_list=[
                {"_class": "MediaRef", "ref": "h1", "rect": []}])})
        events = self._resume(im, gr, self._cfg(tmp_path))
        assert gr.updated_people[0]["media_list"][0]["rect"] == [47, 43, 53, 55]
        assert [e.action for e in events if e.entity == "face"] == ["updated"]

    def test_hand_set_rect_never_touched(self, tmp_path):
        mint("BBBBBB", "a1")
        im = FakeImmich(assets={"a1": asset("a1")},
                        faces={"a1": [{"person": {"id": "uuid-ed", "name": "Ed"},
                                       **self.FACE}]})
        gr = FakeGramps(
            media={"BBBBBB": {"gramps_id": "BBBBBB", "handle": "h1",
                              "desc": "T", "path": "immich/img.jpg"}},
            people={"h-ed": linked("h-ed", "uuid-ed", media_list=[
                {"_class": "MediaRef", "ref": "h1", "rect": [10, 10, 50, 50]}])})
        events = self._resume(im, gr, self._cfg(tmp_path))
        assert gr.updated_people == []
        assert gr.people["h-ed"]["media_list"][0]["rect"] == [10, 10, 50, 50]
        assert [e.action for e in events if e.entity == "face"] == []


class TestDeletedInGramps:
    def _world(self):
        a = {**asset("a1"), "tags": [{"value": "Sync/Gramps"}, {"value": "ID/GONE22"}, {"value": "Family"}]}
        im = FakeImmich(assets={"a1": a}, tagged={"a1"})
        im.metadata["a1"] = {"bifrost": {"gramps_id": "GONE22", "gramps_url": "g/media/GONE22",
                                         "version_label": "scan"}}
        return im

    def test_a_tagged_photo_whose_media_is_gone_is_released_not_created(self, monkeypatch):
        monkeypatch.setattr(sync_immich, "UNTAG_PAUSE", 0)
        im, gr = self._world(), FakeGramps()
        (preview,) = [e for e in run_scan(im, gr) if e.kind == "item"]
        assert (preview.action, preview.gramps_id) == ("would_remove", "GONE22")
        assert im.untagged_assets == []
        events = run_scan(im, gr, apply=True, cfg=ID_CFG)
        assert [e.action for e in events if e.kind == "item"] == ["removed"]
        assert gr.created == [] and summary_of(events).data["released"] == 1
        assert [t["value"] for t in im.assets["a1"]["tags"]] == ["Family"]
        assert im.metadata["a1"] == {"bifrost": {"version_label": "scan"}}

    def test_an_unselected_release_is_left_alone(self):
        im, gr = self._world(), FakeGramps()
        events = run_scan(im, gr, apply=True, selected=set())
        assert [e for e in events if e.kind == "item"] == [] and im.untagged_assets == []

    def test_a_photo_never_synced_is_still_created(self):
        im = FakeImmich(assets={"a1": asset("a1")}, tagged={"a1"})
        assert [e.action for e in run_scan(im, FakeGramps()) if e.kind == "item"] == ["would_create"]


# ---- link attributes: addresses built from the media's Gramps ID

ORIGIN = LinkAttribute("Origin URL", "https://id.example/{id}?to=origin")
LOCAL = LinkAttribute("Local URL", "http://box.local/origin/{id}")
LINK_CFG = replace(CFG, link_attributes=(ORIGIN, LOCAL))


def with_backup(ids_url):
    return replace(CFG, link_attributes=(
        ORIGIN, LinkAttribute("Backup URL", "http://box.local/backup/{id}", ids_url)))


def in_step(*extra_attrs):
    """Media BBBBBB synced from asset a1, with nothing for a sync to do"""
    mint("BBBBBB", "a1")
    im = FakeImmich(assets={"a1": titled(asset("a1", "img.jpg"))}, tagged=set())
    gr = FakeGramps({"BBBBBB": {"gramps_id": "BBBBBB", "handle": "h1", "desc": "t", "path": "immich/img.jpg",
                                "attribute_list": [{"type": "Immich ID", "value": "a1"},
                                                   {"type": "Object ID", "value": "BBBBBB"}, *extra_attrs]}})
    return im, gr


def attrs_of(media):
    return [(a["type"], a["value"]) for a in media["attribute_list"]]


class TestLinkAttributes:

    def test_preview_names_the_links_and_writes_nothing(self):
        im, gr = in_step()
        events = run_scan(im, gr, cfg=LINK_CFG)
        assert [u.data["cols"] for u in actions(events, "would_update")] == [
            {"Origin URL": "new", "Local URL": "new"}]
        assert gr.updated == [] and attrs_of(gr.media["BBBBBB"]) == [("Immich ID", "a1"), ("Object ID", "BBBBBB")]

    def test_apply_writes_them_and_a_rerun_is_in_sync(self):
        im, gr = in_step()
        events = run_scan(im, gr, apply=True, cfg=LINK_CFG)
        assert attrs_of(gr.media["BBBBBB"]) == [
            ("Immich ID", "a1"), ("Object ID", "BBBBBB"), ("Origin URL", "https://id.example/BBBBBB?to=origin"),
            ("Local URL", "http://box.local/origin/BBBBBB")]
        assert [u.data["cols"] for u in actions(events, "updated")] == [
            {"Origin URL": "new", "Local URL": "new"}]
        assert summary_of(events).data["attributes_updated"] == 2
        again = run_scan(im, gr, apply=True, cfg=LINK_CFG)
        assert actions(again, "updated") == [] and len(gr.updated) == 1
        assert summary_of(again).data["attributes_updated"] == 0

    def test_an_older_address_is_replaced_where_it_stood(self):
        im, gr = in_step({"type": "Local URL", "value": "http://old.local/photo"},
                         {"type": "Grund slideshow number", "value": "36"})
        events = run_scan(im, gr, apply=True, cfg=LINK_CFG)
        assert [u.data["cols"] for u in actions(events, "updated")] == [
            {"Origin URL": "new", "Local URL": "changed"}]
        assert attrs_of(gr.media["BBBBBB"]) == [
            ("Immich ID", "a1"), ("Object ID", "BBBBBB"), ("Local URL", "http://box.local/origin/BBBBBB"),
            ("Grund slideshow number", "36"), ("Origin URL", "https://id.example/BBBBBB?to=origin")]

    def test_a_photo_created_this_run_gets_its_links(self):
        im = FakeImmich(assets={"a1": asset("a1")}, tagged={"a1"})
        gr = FakeGramps()
        run_scan(im, gr, apply=True, cfg=LINK_CFG)
        (media,) = gr.created
        gid = media["gramps_id"]
        assert attrs_of(media) == [
            ("Immich ID", "a1"), ("Object ID", gid), ("Origin URL", f"https://id.example/{gid}?to=origin"),
            ("Local URL", f"http://box.local/origin/{gid}")]

    def test_a_listed_link_goes_only_to_the_listed_ids_and_the_list_is_read_once(self, web):
        web.pages["/backup/"] = (200, "BBBBBB\nELSE22\n")
        mint("BBBBBB", "a1")
        mint("CCCCCC", "a2")
        im = FakeImmich(assets={"a1": titled(asset("a1", "one.jpg")), "a2": titled(asset("a2", "two.jpg"))},
                        tagged=set())
        gr = FakeGramps({
            "BBBBBB": {"gramps_id": "BBBBBB", "handle": "h1", "desc": "t", "path": "immich/one.jpg",
                       "attribute_list": [{"type": "Immich ID", "value": "a1"},
                                          {"type": "Object ID", "value": "BBBBBB"}]},
            "CCCCCC": {"gramps_id": "CCCCCC", "handle": "h2", "desc": "t", "path": "immich/two.jpg",
                       "attribute_list": [{"type": "Immich ID", "value": "a2"},
                                          {"type": "Object ID", "value": "CCCCCC"}]}})
        run_scan(im, gr, apply=True, cfg=with_backup(web.url + "/backup/"))
        assert attrs_of(gr.media["BBBBBB"]) == [
            ("Immich ID", "a1"), ("Object ID", "BBBBBB"), ("Origin URL", "https://id.example/BBBBBB?to=origin"),
            ("Backup URL", "http://box.local/backup/BBBBBB")]
        assert attrs_of(gr.media["CCCCCC"]) == [
            ("Immich ID", "a2"), ("Object ID", "CCCCCC"), ("Origin URL", "https://id.example/CCCCCC?to=origin")]
        assert web.hits == ["/backup/"]

    def test_a_list_that_cannot_be_read_is_reported_and_its_link_left_alone(self, web):
        web.pages["/backup/"] = (503, "")
        im, gr = in_step({"type": "Backup URL", "value": "http://box.local/backup/BBBBBB"})
        events = run_scan(im, gr, apply=True, cfg=with_backup(web.url + "/backup/"))
        errors = [e for e in events if e.kind == "error"]
        assert len(errors) == 1 and "Backup URL" in errors[0].detail
        assert [u.data["cols"] for u in actions(events, "updated")] == [{"Origin URL": "new"}]
        assert ("Backup URL", "http://box.local/backup/BBBBBB") in attrs_of(gr.media["BBBBBB"])

    def test_a_link_whose_id_is_no_longer_listed_is_not_removed(self, web):
        web.pages["/backup/"] = (200, "ELSE22\n")
        im, gr = in_step({"type": "Origin URL", "value": "https://id.example/BBBBBB?to=origin"},
                         {"type": "Backup URL", "value": "http://box.local/backup/BBBBBB"})
        events = run_scan(im, gr, apply=True, cfg=with_backup(web.url + "/backup/"))
        assert gr.updated == [] and summary_of(events).data["skipped"] == 1
        assert ("Backup URL", "http://box.local/backup/BBBBBB") in attrs_of(gr.media["BBBBBB"])

    def test_one_photo_synced_on_its_own_gets_the_plain_links_and_reads_no_list(self, web):
        im = FakeImmich(assets={"a1": asset("a1")})
        gr = FakeGramps()

        async def go():
            return [e async for e in sync_immich.sync_one_asset(
                gr, [im], with_backup(web.url + "/backup/"), "a1", gramps_id="TYPED2")]
        asyncio.run(go())
        assert attrs_of(gr.media["TYPED2"]) == [
            ("Immich ID", "a1"), ("Object ID", "TYPED2"), ("Origin URL", "https://id.example/TYPED2?to=origin")]
        assert web.hits == []
