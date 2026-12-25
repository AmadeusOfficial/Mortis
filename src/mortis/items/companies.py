"""Galgame 会社（品牌/开发商）聚合。

会社不是单独的库表，而是从作品的来源快照里读「开发」信息，按别名归并后动态算出来的：
VNDB 的 developers 给出拉丁名和日文名的对应，Bangumi 的「开发」、月幕的开发者名补充写法，
全是同城的写法按归一化后的名字连到一起。用户改的中文显示名、别名、官网和图标存在
数据目录下的 companies.json，重启后仍然有效。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from mortis.db.models import Item, ItemImage, ItemSourceRecord, ItemTag, Tag, TypeField
from mortis.items.detail import image_url, wall_rows, year_of

PROFILE_FILE = "companies.json"
_PROFILE_LOCK = threading.Lock()

# 括号里是这些词时是平台/版本说明，不当别名。
_PLATFORM_WORDS = re.compile(
    r"(pc|psv|psp|ps[2-5]|switch|steam|xbox|android|ios|"
    r"日文版|中文版|英文版|繁体中文版|平台|pc版|steam版)",
    re.IGNORECASE,
)
_TRAILING_PAREN = re.compile(r"\s*[（(]([^（）()]*)[）)]\s*$")
_BRACKET = re.compile(r"\[([^\[\]]+)\]")
_SPLIT = re.compile(r"\s*[、;；]\s*|，\s*|,\s+|\s+/\s+")
_PUNCT = re.compile(r"[\s\.\u30fb\u00b7,，、'\"()（）\[\]【】·]+")

# 这些域通常是商店或资料站，不算会社官网。
_SKIP_SITE_HOSTS = {
    "store.steampowered.com",
    "steamcommunity.com",
    "dlsite.com",
    "www.dlsite.com",
    "dmm.co.jp",
    "www.dmm.co.jp",
    "getchu.com",
    "www.getchu.com",
    "erogamescape.dyndns.org",
    "vndb.org",
    "bgm.tv",
    "youtube.com",
    "www.youtube.com",
    "twitter.com",
    "x.com",
}

_DEV_SOURCES = ("vndb", "bangumi", "ymgal", "cngal")


def normalize_key(name: str) -> str:
    """比较用的名字：全半角统一、忽略大小写和标点空格。"""
    text = unicodedata.normalize("NFKC", name).strip().casefold()
    return _PUNCT.sub("", text)


def _clean(text: Any) -> str | None:
    if isinstance(text, str):
        stripped = text.strip()
        return stripped or None
    return None


def _expand_part(part: str) -> list[str]:
    """一段名字拆成主名和括号/方括号里的别名。"""
    raw = part.strip()
    extra: list[str] = []
    for match in _BRACKET.finditer(raw):
        inner = match.group(1).strip()
        if inner:
            extra.append(inner)
        raw = _BRACKET.sub("", raw).strip()
    while True:
        match = _TRAILING_PAREN.search(raw)
        if match is None:
            break
        inner = match.group(1).strip()
        if inner and not _PLATFORM_WORDS.search(inner):
            extra.append(inner)
        raw = _TRAILING_PAREN.sub("", raw).strip()
    base = raw.strip().strip("、,，;；")
    result = [base] if base else []
    result.extend(alias for alias in extra if alias and alias != base)
    return result


def split_company_groups(value: str) -> list[list[str]]:
    """把一段品牌字符串拆成多个公司，每个公司是 [主名, 别名...]。"""
    groups: list[list[str]] = []
    for part in _SPLIT.split(value.strip()):
        tokens = _expand_part(part)
        if tokens:
            groups.append(tokens)
    return groups


def split_company_names(value: str) -> list[str]:
    """拆分并展开后的所有写法，主名在前。"""
    result: list[str] = []
    seen: set[str] = set()
    for group in split_company_groups(value):
        for token in group:
            if token not in seen:
                seen.add(token)
                result.append(token)
    return result


def _infobox_values(raw_value: Any) -> list[str]:
    if isinstance(raw_value, list):
        texts = []
        for item in raw_value:
            if isinstance(item, dict):
                text = _clean(item.get("v"))
            else:
                text = _clean(item)
            if text:
                texts.append(text)
        return texts
    text = _clean(raw_value)
    return [text] if text else []


def _developers_of(source: str, value: Any) -> list[list[str]]:
    """从单个来源的快照片段里取开发商，每个开发商是 [主名, 别名...]。"""
    groups: list[list[str]] = []
    if value is None:
        return groups
    if source == "vndb":
        if not isinstance(value, list):
            return groups
        for row in value:
            if not isinstance(row, dict):
                continue
            tokens: list[str] = []
            # 日文原名优先作为显示名，拉丁写法留作别名。
            for field in ("original", "name"):
                text = _clean(row.get(field))
                if text and text not in tokens:
                    tokens.append(text)
            if tokens:
                groups.append(tokens)
    elif source == "bangumi":
        if not isinstance(value, list):
            return groups
        for entry in value:
            if not isinstance(entry, dict) or entry.get("key") != "开发":
                continue
            for text in _infobox_values(entry.get("value")):
                groups.extend(split_company_groups(text))
    elif source == "ymgal":
        text = _clean(value)
        if text:
            groups.extend(split_company_groups(text))
    elif source == "cngal":
        if not isinstance(value, list):
            return groups
        for row in value:
            if not isinstance(row, dict):
                continue
            name = _clean(row.get("displayName"))
            if name:
                groups.extend(split_company_groups(name))
    return groups


@dataclass(frozen=True)
class Company:
    id: str
    name: str
    aliases: list[str]
    website: str | None
    logo_url: str | None
    work_ids: list[int]
    tokens: list[str]


@dataclass
class CompanyIndex:
    companies: dict[str, Company]
    by_work: dict[int, list[str]]
    items: dict[int, Item]

    def refs_for(self, item_id: int) -> list[dict[str, Any]]:
        result = []
        for company_id in self.by_work.get(item_id, []):
            company = self.companies.get(company_id)
            if company is not None:
                result.append(_ref(company, self.items))
        return result


def _company_id(root: str) -> str:
    return hashlib.sha1(root.encode("utf-8")).hexdigest()[:12]


def _ref(company: Company, items: dict[int, Item]) -> dict[str, Any]:
    works = [items[work_id] for work_id in company.work_ids if work_id in items]
    years = [year for year in (year_of(item.release_date) for item in works) if year is not None]
    return {
        "id": company.id,
        "name": company.name,
        "aliases": company.aliases,
        "website": company.website,
        "logo_url": company.logo_url,
        "work_count": len(company.work_ids),
        "year_start": min(years) if years else None,
        "year_end": max(years) if years else None,
    }


def _sort_works(items: list[Item]) -> list[Item]:
    return sorted(
        items, key=lambda item: (item.release_date is None, item.release_date or "", item.id)
    )


def _derive_website(items: list[Item]) -> str | None:
    hosts: Counter[str] = Counter()
    for item in items:
        try:
            fields = json.loads(item.fields or "{}")
        except json.JSONDecodeError:
            continue
        website = fields.get("website")
        if not isinstance(website, str):
            continue
        parsed = urlparse(website.strip())
        host = (parsed.hostname or "").lower()
        if not host:
            continue
        if host.startswith("www."):
            host = host[4:]
        if host in _SKIP_SITE_HOSTS:
            continue
        hosts[host] += 1
    if not hosts:
        return None
    host, _ = hosts.most_common(1)[0]
    return f"https://{host}/"


def load_profiles(data_dir: Path) -> dict[str, dict[str, Any]]:
    path = Path(data_dir) / PROFILE_FILE
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    profiles: dict[str, dict[str, Any]] = {}
    for key, value in data.items():
        if not isinstance(key, str) or not isinstance(value, dict):
            continue
        name = _clean(value.get("name"))
        if not name:
            continue
        aliases = []
        for alias in value.get("aliases") or []:
            cleaned = _clean(alias)
            if cleaned and cleaned not in aliases:
                aliases.append(cleaned)
        match_keys = [
            str(entry)
            for entry in value.get("match_keys") or []
            if isinstance(entry, str) and entry
        ]
        profiles[key] = {
            "name": name,
            "aliases": aliases,
            "website": _clean(value.get("website")),
            "logo_url": _clean(value.get("logo_url")),
            "match_keys": match_keys,
        }
    return profiles


def save_profile(
    data_dir: Path,
    company_id: str,
    *,
    name: str,
    aliases: list[str],
    website: str | None,
    logo_url: str | None,
    match_keys: list[str],
) -> dict[str, Any]:
    path = Path(data_dir) / PROFILE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with _PROFILE_LOCK:
        profiles = load_profiles(data_dir)
        existing = profiles.get(company_id, {})
        keys = set(existing.get("match_keys") or [])
        keys.update(match_keys)
        profiles[company_id] = {
            "name": name,
            "aliases": aliases,
            "website": website,
            "logo_url": logo_url,
            "match_keys": sorted(keys),
        }
        payload = json.dumps(profiles, ensure_ascii=False, indent=2) + "\n"
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, path)
    return profiles[company_id]


def _work_developers(session: Session, work_ids: list[int]) -> tuple[
    dict[int, dict[str, list[list[str]]]], dict[int, list[list[str]]]
]:
    """每个作品各来源的开发商，以及没有来源开发商时的品牌标签兜底。"""
    by_work: dict[int, dict[str, list[list[str]]]] = defaultdict(dict)
    if not work_ids:
        return by_work, {}
    queries = {
        "vndb": "$.vn.developers",
        "bangumi": "$.subject.infobox",
        "ymgal": "$.developer",
        "cngal": "$.productionGroups",
    }
    for source, json_path in queries.items():
        rows = session.execute(
            select(
                ItemSourceRecord.item_id,
                func.json_extract(ItemSourceRecord.raw, json_path),
            ).where(
                ItemSourceRecord.item_id.in_(work_ids),
                ItemSourceRecord.source == source,
            )
        )
        for item_id, extracted in rows:
            if not extracted:
                continue
            try:
                value = json.loads(extracted)
            except (TypeError, json.JSONDecodeError):
                continue
            groups = _developers_of(source, value)
            if groups:
                by_work[item_id][source] = groups

    fallback: dict[int, list[list[str]]] = {}
    tag_rows = session.execute(
        select(ItemTag.item_id, Tag.name)
        .join(Tag, Tag.id == ItemTag.tag_id)
        .where(ItemTag.item_id.in_(work_ids), Tag.tag_kind == "brand")
        .order_by(ItemTag.item_id, ItemTag.position)
    )
    for item_id, name in tag_rows:
        if item_id in fallback:
            continue
        groups = split_company_groups(name)
        if groups:
            fallback[item_id] = groups[:1]
    return by_work, fallback


def _ordered_tokens(counter: Counter[str]) -> list[str]:
    """按出现次数排序；次数相同时优先非拉丁写法（通常是原名），再按字面排序。"""
    return sorted(
        counter, key=lambda token: (-counter[token], token.isascii(), token.casefold(), token)
    )


def build_index(session: Session, data_dir: Path) -> CompanyIndex:
    brand_types = list(
        session.scalars(
            select(TypeField.data_type_id)
            .where(TypeField.stored_in == "tags", TypeField.tag_kind == "brand")
            .distinct()
        )
    )
    if not brand_types:
        return CompanyIndex({}, {}, {})
    items = list(
        session.scalars(
            select(Item).where(Item.kind == "work", Item.data_type_id.in_(brand_types))
        )
    )
    if not items:
        return CompanyIndex({}, {}, {})
    item_ids = [item.id for item in items]
    by_item = {item.id: item for item in items}
    developers, fallback = _work_developers(session, item_ids)

    parent: dict[str, str] = {}
    display: dict[str, Counter[str]] = defaultdict(Counter)

    def find(key: str) -> str:
        parent.setdefault(key, key)
        root = key
        while parent[root] != root:
            root = parent[root]
        while parent[key] != root:
            parent[key], key = root, parent[key]
        return root

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    def add_group(tokens: list[str]) -> list[str]:
        keys: list[str] = []
        for token in tokens:
            key = normalize_key(token)
            if not key:
                continue
            display[key][token] += 1
            find(key)
            keys.append(key)
        for key in keys[1:]:
            union(keys[0], key)
        return keys

    work_primary_keys: dict[int, list[str]] = {}
    for item in items:
        sources = developers.get(item.id, {})
        primary: list[list[str]] = []
        for source in _DEV_SOURCES:
            if sources.get(source):
                primary = sources[source]
                break
        if not primary:
            primary = fallback.get(item.id, [])
        if not primary:
            continue

        # 所有来源里的写法都进图，用来扩大别名。
        source_keys: dict[str, list[str]] = {}
        for source, groups in sources.items():
            source_keys[source] = []
            for tokens in groups:
                keys = add_group(tokens)
                if keys:
                    source_keys[source].append(keys[0])
        # 同一作品在不同来源里都只有一个开发商时，把它们连起来。
        single = [keys[0] for keys in source_keys.values() if len(keys) == 1]
        for key in single[1:]:
            union(single[0], key)

        primary_keys: list[str] = []
        for tokens in primary:
            keys = add_group(tokens)
            if keys and keys[0] not in primary_keys:
                primary_keys.append(keys[0])
        if primary_keys:
            work_primary_keys[item.id] = primary_keys

    profiles = load_profiles(data_dir)
    profile_roots: dict[str, str] = {}
    for profile_id, profile in profiles.items():
        keys: list[str] = []
        for alias in profile["aliases"]:
            key = normalize_key(alias)
            if key and key not in keys:
                keys.append(key)
        for key in profile["match_keys"]:
            if key not in keys:
                keys.append(key)
        if not keys:
            key = normalize_key(profile["name"])
            if key:
                keys.append(key)
        if not keys:
            continue
        for key in keys:
            find(key)
        for key in keys[1:]:
            union(keys[0], key)
        profile_roots[profile_id] = keys[0]

    root_profile: dict[str, str] = {}
    for profile_id, key in profile_roots.items():
        root_profile[find(key)] = profile_id

    work_groups: dict[str, list[int]] = defaultdict(list)
    work_to_root: dict[int, list[str]] = defaultdict(list)
    for item_id, primary_keys in work_primary_keys.items():
        for key in primary_keys:
            root = find(key)
            if root not in work_to_root[item_id]:
                work_to_root[item_id].append(root)
            if item_id not in work_groups[root]:
                work_groups[root].append(item_id)

    members: dict[str, set[str]] = defaultdict(set)
    for key in parent:
        members[find(key)].add(key)

    companies: dict[str, Company] = {}
    by_work: dict[int, list[str]] = defaultdict(list)
    for root, work_ids in work_groups.items():
        profile_id = root_profile.get(root)
        company_id = profile_id or _company_id(root)
        if company_id in companies:
            # 理论上不会撞；真撞了就并到已有条目。
            companies[company_id] = Company(
                id=company_id,
                name=companies[company_id].name,
                aliases=companies[company_id].aliases,
                website=companies[company_id].website,
                logo_url=companies[company_id].logo_url,
                work_ids=sorted(set(companies[company_id].work_ids + work_ids)),
                tokens=sorted(set(companies[company_id].tokens) | members.get(root, set())),
            )
            for work_id in work_ids:
                if company_id not in by_work[work_id]:
                    by_work[work_id].append(company_id)
            continue

        counter: Counter[str] = Counter()
        for key in members.get(root, set()):
            counter.update(display.get(key, {}))
        works = _sort_works([by_item[work_id] for work_id in work_ids if work_id in by_item])
        profile = profiles.get(profile_id) if profile_id else None
        ordered_tokens = _ordered_tokens(counter)
        if profile is not None:
            name = profile["name"]
            aliases = list(profile["aliases"])
            known = {normalize_key(alias): alias for alias in aliases}
            for token in ordered_tokens:
                key = normalize_key(token)
                if key and key != normalize_key(name) and key not in known:
                    known[key] = token
                    aliases.append(token)
            website = profile["website"] or _derive_website(works)
            logo_url = profile["logo_url"]
        else:
            name = ordered_tokens[0] if ordered_tokens else root
            aliases = []
            seen_keys = {normalize_key(name)}
            for token in ordered_tokens[1:]:
                key = normalize_key(token)
                if key not in seen_keys:
                    seen_keys.add(key)
                    aliases.append(token)
            website = _derive_website(works)
            logo_url = None

        companies[company_id] = Company(
            id=company_id,
            name=name,
            aliases=aliases,
            website=website,
            logo_url=logo_url,
            work_ids=[work.id for work in works],
            tokens=sorted(members.get(root, set())),
        )
        for work_id in work_ids:
            if company_id not in by_work[work_id]:
                by_work[work_id].append(company_id)

    # 按作品里主开发商的顺序排会社。
    for item_id, roots in work_to_root.items():
        ordered: list[str] = []
        for root in roots:
            profile_id = root_profile.get(root)
            company_id = profile_id or _company_id(root)
            if company_id in companies and company_id not in ordered:
                ordered.append(company_id)
        by_work[item_id] = ordered

    return CompanyIndex(companies=companies, by_work=dict(by_work), items=by_item)


def refs_for_item(session: Session, item_id: int, data_dir: Path) -> list[dict[str, Any]]:
    index = build_index(session, data_dir)
    return index.refs_for(item_id)


def company_detail(session: Session, company_id: str, data_dir: Path) -> dict[str, Any] | None:
    index = build_index(session, data_dir)
    company = index.companies.get(company_id)
    if company is None:
        return None
    works = _sort_works(
        [index.items[work_id] for work_id in company.work_ids if work_id in index.items]
    )
    rows = wall_rows(session, works)
    original_titles = {work.id: work.original_title for work in works}
    for row in rows:
        row["subtitle"] = original_titles.get(row["id"])

    backdrop: str | None = None
    if works:
        ids = [work.id for work in works]
        fanart_rows = session.execute(
            select(ItemImage.item_id, ItemImage.file_path)
            .where(
                ItemImage.item_id.in_(ids),
                ItemImage.image_kind == "fanart",
                ItemImage.file_path.is_not(None),
            )
            .order_by(ItemImage.item_id, ItemImage.position)
        )
        fanarts: dict[int, str] = {}
        for item_id, path in fanart_rows:
            fanarts.setdefault(item_id, path)
        # 优先拿最新作品的头图，页面看起来更贴近现在的画风。
        for work in reversed(works):
            if work.id in fanarts:
                backdrop = image_url(fanarts[work.id])
                break

    ref = _ref(company, index.items)
    first = works[0] if works else None
    return {
        **ref,
        "library_id": first.library_id if first is not None else None,
        "data_type_id": first.data_type_id if first is not None else None,
        "backdrop_url": backdrop,
        "works": rows,
    }


def profile_for_update(
    session: Session, company_id: str, data_dir: Path
) -> Company | None:
    index = build_index(session, data_dir)
    return index.companies.get(company_id)