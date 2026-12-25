"""会社聚合：品牌拆分、别名归并、中文显示名持久化和接口。"""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mortis.api.app import create_app
from mortis.db.models import (
    Item,
    ItemSourceRecord,
    ItemTag,
    Library,
    Tag,
    utc_now,
)
from mortis.items import companies
from mortis.settings import Settings
from tests.fakes import write_test_galgame_type

LOCAL = "http://127.0.0.1"


def test_split_company_groups_handles_mixed_publishers() -> None:
    groups = companies.split_company_groups("パープルソフトウェア、Sekai Project、Denpasoft")
    assert [group[0] for group in groups] == ["パープルソフトウェア", "Sekai Project", "Denpasoft"]

    groups = companies.split_company_groups("Purple Software(PC)、株式会社プロトタイプ(PSV)")
    assert [group[0] for group in groups] == ["Purple Software", "株式会社プロトタイプ"]

    groups = companies.split_company_groups("ニトロプラス[Nitro+]")
    assert groups == [["ニトロプラス", "Nitro+"]]

    groups = companies.split_company_groups("Re,AER、WSS playground, xemono")
    assert [group[0] for group in groups] == ["Re,AER", "WSS playground", "xemono"]


def test_normalize_key_ignores_case_width_and_punctuation() -> None:
    assert companies.normalize_key("Purple Software") == companies.normalize_key("Purple SOFTWARE")
    assert companies.normalize_key("Front Wing") == companies.normalize_key("FrontWing")
    assert companies.normalize_key("TYPE-MOON") == companies.normalize_key("Type-Moon")


@pytest.fixture
def app(tmp_path: Path) -> FastAPI:
    data = tmp_path / "data"
    write_test_galgame_type(data / "plugins")
    return create_app(Settings(data_dir=data), start_worker=False)


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app, base_url=LOCAL) as opened:
        yield opened


def _seed(app: FastAPI) -> tuple[int, int, int]:
    """两家会社、三部作品；第一部作品同时挂了发行商和不同写法的开发商。"""
    with app.state.session_factory() as session:
        db = session
        now = utc_now()
        library = Library(
            data_type_id="galgame",
            name="Galgame",
            created_at=now,
            updated_at=now,
        )
        db.add(library)
        db.flush()

        akari = Item(
            library_id=library.id,
            data_type_id="galgame",
            kind="work",
            title="柯罗的怀表",
            original_title="クロノクロック",
            release_date="2015-04-24",
            fields=json.dumps({"website": "http://www.purplesoftware.jp/products/chronoclock/"}),
            field_sources="{}",
            locked_fields="[]",
            created_at=now,
            updated_at=now,
        )
        kunado = Item(
            library_id=library.id,
            data_type_id="galgame",
            kind="work",
            title="久那土国记",
            original_title="クナド国記",
            release_date="2021-12-24",
            fields=json.dumps({"website": "https://purplesoftware.jp/products/kunado_kokuki/"}),
            field_sources="{}",
            locked_fields="[]",
            created_at=now,
            updated_at=now,
        )
        other = Item(
            library_id=library.id,
            data_type_id="galgame",
            kind="work",
            title="别的游戏",
            original_title="別のゲーム",
            release_date="2020-01-01",
            fields="{}",
            field_sources="{}",
            locked_fields="[]",
            created_at=now,
            updated_at=now,
        )
        db.add_all([akari, kunado, other])
        db.flush()

        brand = Tag(tag_kind="brand", name="パープルソフトウェア")
        pub = Tag(tag_kind="brand", name="パープルソフトウェア、Sekai Project")
        other_brand = Tag(tag_kind="brand", name="Other Studio")
        db.add_all([brand, pub, other_brand])
        db.flush()
        db.add_all(
            [
                ItemTag(item_id=akari.id, tag_id=brand.id, position=0),
                ItemTag(item_id=akari.id, tag_id=pub.id, position=1),
                ItemTag(item_id=kunado.id, tag_id=brand.id, position=0),
                ItemTag(item_id=other.id, tag_id=other_brand.id, position=0),
            ]
        )
        db.add_all(
            [
                ItemSourceRecord(
                    item_id=akari.id,
                    source="vndb",
                    fetched_at=now,
                    raw=json.dumps(
                        {
                            "vn": {
                                "developers": [
                                    {
                                        "id": "p132",
                                        "name": "Purple software",
                                        "original": "パープルソフトウェア",
                                    }
                                ]
                            }
                        }
                    ),
                ),
                ItemSourceRecord(
                    item_id=akari.id,
                    source="bangumi",
                    fetched_at=now,
                    raw=json.dumps(
                        {
                            "subject": {
                                "infobox": [
                                    {"key": "开发", "value": "Purple SOFTWARE"},
                                    {"key": "发行", "value": "Sekai Project"},
                                ]
                            }
                        }
                    ),
                ),
                ItemSourceRecord(
                    item_id=kunado.id,
                    source="vndb",
                    fetched_at=now,
                    raw=json.dumps(
                        {
                            "vn": {
                                "developers": [
                                    {
                                        "id": "p132",
                                        "name": "Purple software",
                                        "original": "パープルソフトウェア",
                                    }
                                ]
                            }
                        }
                    ),
                ),
                ItemSourceRecord(
                    item_id=other.id,
                    source="vndb",
                    fetched_at=now,
                    raw=json.dumps(
                        {"vn": {"developers": [{"id": "p1", "name": "Other Studio"}]}}
                    ),
                ),
            ]
        )
        db.commit()
        return akari.id, kunado.id, other.id


def test_index_groups_aliases_and_excludes_publishers(client: TestClient, app: FastAPI) -> None:
    akari, kunado, other = _seed(app)
    with app.state.session_factory() as session:
        index = companies.build_index(session, app.state.settings.data_dir)
        refs = index.refs_for(akari)
        assert len(refs) == 1
        purple = refs[0]
        assert purple["work_count"] == 2
        assert purple["year_start"] == 2015
        assert purple["year_end"] == 2021
        assert purple["website"] == "https://purplesoftware.jp/"
        assert purple["aliases"] == ["Purple software"]
        assert purple["name"] == "パープルソフトウェア"
        assert set(index.by_work[akari]) == set(index.by_work[kunado])
        assert len(index.by_work[other]) == 1
        assert index.by_work[other][0] != purple["id"]

        detail = companies.company_detail(session, purple["id"], app.state.settings.data_dir)
        assert detail is not None
        assert [work["id"] for work in detail["works"]] == [akari, kunado]
        assert [work["subtitle"] for work in detail["works"]] == ["クロノクロック", "クナド国記"]


def test_company_api_updates_profile_and_item_detail(client: TestClient, app: FastAPI) -> None:
    akari, kunado, _other = _seed(app)
    detail = client.get(f"/api/items/{akari}").json()
    assert len(detail["companies"]) == 1
    company_id = detail["companies"][0]["id"]

    response = client.get(f"/api/companies/{company_id}")
    assert response.status_code == 200
    company = response.json()
    assert company["work_count"] == 2
    assert company["works"][0]["id"] == akari

    updated = client.put(
        f"/api/companies/{company_id}",
        json={
            "name": "紫社",
            "aliases": ["紫社", "パープルソフトウェア", "Purple Software"],
            "website": "https://www.purplesoftware.jp/",
            "logo_url": None,
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["name"] == "紫社"
    assert updated.json()["aliases"] == ["紫社", "パープルソフトウェア", "Purple Software"]

    # 资料写进数据目录的 companies.json，换会话重新聚合仍然生效。
    saved = json.loads((app.state.settings.data_dir / "companies.json").read_text("utf-8"))
    assert saved[company_id]["name"] == "紫社"
    assert saved[company_id]["match_keys"]

    with app.state.session_factory() as session:
        index = companies.build_index(session, app.state.settings.data_dir)
        assert index.companies[company_id].name == "紫社"
        assert set(index.by_work[akari]) == {company_id}
        assert set(index.by_work[kunado]) == {company_id}

    # 再把别名删到只剩“紫社”，靠 match_keys 仍能归到同一家。
    response = client.put(
        f"/api/companies/{company_id}",
        json={"name": "紫社", "aliases": ["紫社"], "website": None, "logo_url": None},
    )
    assert response.status_code == 200
    with app.state.session_factory() as session:
        index = companies.build_index(session, app.state.settings.data_dir)
        assert set(index.by_work[akari]) == {company_id}
        assert index.companies[company_id].website == "https://purplesoftware.jp/"

    item_after = client.get(f"/api/items/{akari}").json()
    assert item_after["companies"][0]["name"] == "紫社"

    invalid = client.put(
        f"/api/companies/{company_id}",
        json={"name": "紫社", "aliases": [], "website": "not-a-url", "logo_url": None},
    )
    assert invalid.status_code == 400

    missing = client.get("/api/companies/does-not-exist")
    assert missing.status_code == 404


def test_company_detail_unknown_id(client: TestClient, app: FastAPI) -> None:
    _seed(app)
    assert client.get("/api/companies/nope").status_code == 404
    assert client.put(
        "/api/companies/nope",
        json={"name": "x", "aliases": [], "website": None, "logo_url": None},
    ).status_code == 404