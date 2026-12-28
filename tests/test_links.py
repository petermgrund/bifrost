"""Link attributes: addresses built from a media object's Gramps ID"""

import asyncio

import pytest

from bifrost.core.config import ConfigError, LinkAttribute, load_config
from bifrost.modules import links

BASE = 'gramps: {base_url: "http://g/api", username: u, password: p}\n'
PAPERLESS = 'paperless:\n  base_url: "http://p"\n  api_token: t\n  attribute_fields: {11: "Record URL"}\n'
LOCAL_PAPERLESS = PAPERLESS + '  local_url: "http://box.local:8010"\n'


def _load(tmp_path, block):
    path = tmp_path / "config.yaml"
    path.write_text(BASE + block)
    return load_config(path)


class TestConfig:

    def test_absent_or_empty_is_off(self, tmp_path):
        assert _load(tmp_path, "").sync_paperless.link_attributes == ()
        assert _load(tmp_path, "link_attributes: {}\n").sync_immich.link_attributes == ()

    def test_plain_and_listed_links_reach_both_syncs_in_order(self, tmp_path):
        cfg = _load(tmp_path, """\
link_attributes:
  "Origin  URL ": " https://id.example/{id}?to=origin "
  Backup URL:
    url: "http://box.local/backup/{id}"
    only_ids_listed_at: "http://resolver:8080/backup/"
""")
        expected = (
            LinkAttribute("Origin URL", "https://id.example/{id}?to=origin"),
            LinkAttribute("Backup URL", "http://box.local/backup/{id}", "http://resolver:8080/backup/"),
        )
        assert cfg.sync_paperless.link_attributes == expected
        assert cfg.sync_immich.link_attributes == expected

    @pytest.mark.parametrize("block", [
        'link_attributes: ["Origin URL"]\n',                                              # not a mapping
        'link_attributes: {"Origin URL": "https://id.example/fixed"}\n',                  # no {id}
        'link_attributes: {"Origin URL": ""}\n',                                          # no address
        'link_attributes: {"  ": "https://id.example/{id}"}\n',                           # no name
        'link_attributes: {"Origin URL": 7}\n',                                           # not an address
        'link_attributes: {"Origin  URL": "https://a/{id}", "Origin URL": "https://b/{id}"}\n',  # listed twice
        'link_attributes: {"Paperless ID": "https://id.example/{id}"}\n',                 # the syncs' own
        'link_attributes: {"Paperless URL": "https://id.example/{id}"}\n',
        'link_attributes: {"Immich ID": "https://id.example/{id}"}\n',
        'link_attributes: {"Immich URL": "https://id.example/{id}"}\n',
        'link_attributes: {"Source URL": "https://id.example/{id}"}\n',
        'link_attributes: {"Merged Gramps ID": "https://id.example/{id}"}\n',
        'link_attributes: {"Object ID": "https://id.example/{id}"}\n',
        LOCAL_PAPERLESS + 'link_attributes: {"Local URL": "http://box.local/origin/{id}"}\n',
        PAPERLESS + 'link_attributes: {"Record URL": "https://id.example/{id}"}\n',       # a mirrored field
        'link_attributes: {"Backup URL": {only_ids_listed_at: "http://r/backup/"}}\n',    # no address
        'link_attributes: {"Backup URL": {url: "http://b/{id}", only_ids_listed_at: "ftp://r/list"}}\n',
        'link_attributes: {"Backup URL": {url: "http://b/{id}", only_ids_listed_at: 5}}\n',
        'link_attributes: {"Backup URL": {url: "http://b/{id}", when: "http://r/"}}\n',   # unknown key
    ])
    def test_refusals(self, tmp_path, block):
        with pytest.raises(ConfigError):
            _load(tmp_path, block)

    def test_a_mirrored_field_of_another_name_is_no_conflict(self, tmp_path):
        cfg = _load(tmp_path, PAPERLESS + 'link_attributes: {"Origin URL": "https://id.example/{id}"}\n')
        assert [link.name for link in cfg.sync_paperless.link_attributes] == ["Origin URL"]

    def test_local_url_is_free_until_paperless_has_a_local_url(self, tmp_path):
        cfg = _load(tmp_path, PAPERLESS + 'link_attributes: {"Local URL": "http://box.local/origin/{id}"}\n')
        assert [link.name for link in cfg.sync_immich.link_attributes] == ["Local URL"]


# ---- the values

ORIGIN = LinkAttribute("Origin URL", "https://id.example/{id}?to=origin")
LOCAL = LinkAttribute("Local URL", "http://box.local/origin/{id}")
BACKUP = LinkAttribute("Backup URL", "http://box.local/backup/{id}", "http://resolver/backup/")


class TestWanted:

    def test_each_plain_link_carries_the_id(self):
        assert links.wanted((ORIGIN, LOCAL), "B788RV") == {
            "Origin URL": "https://id.example/B788RV?to=origin",
            "Local URL": "http://box.local/origin/B788RV"}

    def test_every_place_for_the_id_is_filled(self):
        twice = LinkAttribute("Mirror", "https://m.example/{id}/also/{id}")
        assert links.wanted((twice,), "B788RV") == {"Mirror": "https://m.example/B788RV/also/B788RV"}

    def test_an_id_with_odd_characters_stays_one_path_step(self):
        assert links.wanted((ORIGIN,), "O 1/2?") == {"Origin URL": "https://id.example/O%201%2F2%3F?to=origin"}

    def test_a_listed_link_is_only_for_the_listed_ids(self):
        listed = {"Backup URL": {"B788RV", "JRFE4H"}}
        assert links.wanted((ORIGIN, BACKUP), "B788RV", listed) == {
            "Origin URL": "https://id.example/B788RV?to=origin",
            "Backup URL": "http://box.local/backup/B788RV"}
        assert links.wanted((ORIGIN, BACKUP), "AHRZ6Q", listed) == {
            "Origin URL": "https://id.example/AHRZ6Q?to=origin"}

    def test_a_listed_link_without_its_list_is_left_out(self):
        assert links.wanted((BACKUP,), "B788RV") == {}
        assert links.wanted((BACKUP,), "B788RV", {}) == {}

    def test_nothing_configured_or_no_id_is_nothing(self):
        assert links.wanted((), "B788RV") == {}
        assert links.wanted((ORIGIN,), "") == {}
        assert links.wanted((ORIGIN,), None) == {}


# ---- the lists of IDs

def read(*attrs):
    return asyncio.run(links.read_lists(attrs))


class TestReadLists:

    def test_one_id_a_line_blank_lines_and_spaces_ignored(self, web):
        web.pages["/backup/"] = (200, "B788RV\n\n  JRFE4H \r\nWBFZFU")
        backup = LinkAttribute("Backup URL", "http://box.local/backup/{id}", web.url + "/backup/")
        assert read(ORIGIN, backup) == ({"Backup URL": {"B788RV", "JRFE4H", "WBFZFU"}}, [])

    def test_an_empty_list_is_a_list(self, web):
        web.pages["/backup/"] = (200, "\n")
        backup = LinkAttribute("Backup URL", "http://box.local/backup/{id}", web.url + "/backup/")
        assert read(backup) == ({"Backup URL": set()}, [])

    def test_an_error_answer_is_a_problem_not_an_empty_list(self, web):
        web.pages["/backup/"] = (503, "B788RV")
        backup = LinkAttribute("Backup URL", "http://box.local/backup/{id}", web.url + "/backup/")
        listed, problems = read(backup)
        assert listed == {}
        assert len(problems) == 1 and "Backup URL" in problems[0] and "503" in problems[0]

    def test_an_address_nothing_answers_at_is_a_problem(self, closed_port):
        backup = LinkAttribute("Backup URL", "http://box.local/backup/{id}",
                               f"http://127.0.0.1:{closed_port}/backup/")
        listed, problems = read(backup)
        assert listed == {}
        assert len(problems) == 1 and "Backup URL" in problems[0]

    def test_one_list_for_two_attributes_is_read_once(self, web):
        web.pages["/ids"] = (200, "B788RV")
        a = LinkAttribute("Backup URL", "http://box.local/backup/{id}", web.url + "/ids")
        b = LinkAttribute("Backup URL (public)", "https://pub.example/backup/{id}", web.url + "/ids")
        assert read(a, b) == ({"Backup URL": {"B788RV"}, "Backup URL (public)": {"B788RV"}}, [])
        assert web.hits == ["/ids"]

    def test_plain_links_ask_nothing(self, web):
        assert read(ORIGIN, LOCAL) == ({}, [])
        assert web.hits == []
