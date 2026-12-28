"""dalwiki_client.client — _iso_z 정규화, 필드 가드, ListFailed, DRY_RUN 조회 실호출."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from dalwiki_client import ListFailed, TopicCache, client as dw

KST = timezone(timedelta(hours=9))


# ── _iso_z ───────────────────────────────────────────────────────────────
@pytest.mark.parametrize("value, expected", [
    ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00.000Z"),           # 밀리초 없음 → .000Z
    ("2026-01-01T00:00:00.000Z", "2026-01-01T00:00:00.000Z"),       # 이미 정규형
    ("2026-01-01T00:00:00.123456Z", "2026-01-01T00:00:00.000Z"),    # 서브초 버림
    ("2026-01-01T09:00:00+09:00", "2026-01-01T00:00:00.000Z"),      # KST → UTC
    ("2026-01-01", "2026-01-01T00:00:00.000Z"),                     # 날짜만
    ("2026-01-01T00:00:00", "2026-01-01T00:00:00.000Z"),            # tz 없음 → UTC 간주
    (datetime(2026, 1, 1, 9, 0, tzinfo=KST), "2026-01-01T00:00:00.000Z"),
    (1767225600000, "2026-01-01T00:00:00.000Z"),                    # Unix ms
    (date(2026, 1, 1), "2026-01-01T00:00:00.000Z"),
    (None, None),
    ("", None),
])
def test_iso_z_normalizes(value, expected):
    assert dw._iso_z(value) == expected


def test_iso_z_rejects_naive_datetime_and_garbage():
    with pytest.raises(ValueError):
        dw._iso_z(datetime(2026, 1, 1))
    with pytest.raises(ValueError):
        dw._iso_z("not-a-date")
    with pytest.raises(TypeError):
        dw._iso_z(object())


# ── 필드 가드 ─────────────────────────────────────────────────────────────
def test_create_event_guards_fields(fake_dal, soon):
    long_loc = "서울특별시 " * 20  # > 64자
    eid = dw.create_event(
        topic_id="T", summary="ㅎ", start=soon, end=soon + timedelta(hours=1),
        description=" ", location=long_loc, category_id="C1",
    )
    assert eid == "ev1"
    body = fake_dal.paths("/events/create")[0]
    assert body["summary"] == "ㅎ (일정)"
    assert "description" not in body
    assert len(body["location"]) == 64 and body["location"].endswith("…")
    assert body["categoryId"] == "C1"
    assert body["start"].endswith(".000Z")


def test_create_event_empty_summary_and_long_summary(fake_dal, soon):
    dw.create_event(topic_id="T", summary="   ", start=soon, end=soon)
    dw.create_event(topic_id="T", summary="가" * 150, start=soon, end=soon)
    b1, b2 = fake_dal.paths("/events/create")
    assert b1["summary"] == "(제목 없음)"
    assert len(b2["summary"]) == 100 and b2["summary"].endswith("...")


def test_update_event_guards_fields(fake_dal, soon):
    eid = fake_dal.add_event("T", "원래 제목", soon)
    ok, sc = dw.update_event(eid, summary="a", description="x", location="L" * 100)
    assert ok and sc == 200
    body = fake_dal.paths("/events/update")[0]
    assert body["summary"] == "a (일정)"
    assert "description" not in body            # 2자 미만 → 생략
    assert len(body["location"]) == 64


# ── 규칙 경고 (dalbots-fx8) — 경고만, 전송은 그대로 ─────────────────────────
def _rule_warns(caplog):
    return [r.getMessage() for r in caplog.records if "RULE-WARN" in r.getMessage()]


def test_create_event_warns_on_rule_violations_but_still_sends(fake_dal, soon, caplog):
    caplog.set_level("WARNING", logger=dw.logger.name)
    desc = '본문<br>출처: 나무위키 <a href="https://x.test">링크</a>'
    eid = dw.create_event(topic_id="T", summary="[DK] DK 갠방", start=soon, end=soon,
                          all_day=True, description=desc)
    assert eid == "ev1"
    body = fake_dal.paths("/events/create")[0]
    assert body["summary"] == "[DK] DK 갠방" and body["description"] == desc   # 고치지 않는다
    warns = " | ".join(_rule_warns(caplog))
    for rule in ("categoryId 누락", "[카테고리] prefix", "종일 start==end", "본문 출처 표기",
                 "target=_blank 누락"):
        assert rule in warns


def test_create_event_clean_event_has_no_rule_warns(fake_dal, soon, caplog):
    caplog.set_level("WARNING", logger=dw.logger.name)
    dw.create_event(topic_id="T", summary="풀리그 1일차", start=soon, end=soon + timedelta(hours=23),
                    all_day=True, category_id="C1",
                    description='<a href="https://x.test" target="_blank" rel="noopener noreferrer">VOD</a>')
    assert _rule_warns(caplog) == []


def test_update_event_warns_only_on_given_fields(fake_dal, soon, caplog):
    caplog.set_level("WARNING", logger=dw.logger.name)
    eid = fake_dal.add_event("T", "원래 제목", soon)
    dw.update_event(eid, description="새 본문입니다")        # categoryId 안 넘김 = 서버 값 유지 → 경고 X
    assert _rule_warns(caplog) == []
    ok, _ = dw.update_event(eid, summary="[예정] 방송")
    assert ok and "[카테고리] prefix" in " | ".join(_rule_warns(caplog))


# ── list_events / ListFailed ─────────────────────────────────────────────
def test_list_events_raises_on_5xx(fake_dal):
    fake_dal.fail_list = 500
    with pytest.raises(ListFailed) as ei:
        dw.list_events("T", from_="2026-01-01T00:00:00Z", to="2026-02-01T00:00:00Z")
    assert ei.value.status == 500 and ei.value.topic_id == "T"
    assert "2026-01-01T00:00:00.000Z" in str(ei.value)


def test_list_events_raises_on_400_and_network_exhaustion(fake_dal):
    fake_dal.fail_list = 400
    with pytest.raises(ListFailed):
        dw.list_events("T")
    fake_dal.fail_list = "net"
    with pytest.raises(ListFailed) as ei:
        dw.list_events("T")
    assert ei.value.status is None


def test_list_events_legacy_behaviour_with_flag(fake_dal):
    fake_dal.fail_list = 500
    assert dw.list_events("T", raise_on_fail=False) == []


def test_list_events_ok_returns_events(fake_dal, soon):
    fake_dal.add_event("T", "A", soon)
    fake_dal.add_event("T", "B", soon + timedelta(days=1))
    fake_dal.add_event("OTHER", "C", soon)
    evs = dw.list_events("T", from_=soon - timedelta(days=1), to=soon + timedelta(days=10))
    assert sorted(e["summary"] for e in evs) == ["A", "B"]


# ── TopicCache strict ────────────────────────────────────────────────────
def test_topic_cache_strict_raises_and_lenient_records(fake_dal):
    fake_dal.fail_list = 500
    with pytest.raises(ListFailed):
        TopicCache("T").load(days_back=1, days_forward=1)
    c = TopicCache("T")
    c.load(days_back=1, days_forward=1, strict=False)
    assert c.complete is False and len(c.failed_chunks) >= 1


def test_topic_cache_lookup_normalizes_start(fake_dal, soon):
    eid = fake_dal.add_event("T", "제목", soon)
    c = TopicCache("T")
    c.load(days_back=1, days_forward=10)
    assert c.complete
    # 밀리초 없는 문자열로 조회해도 서버 포맷(.000Z)과 맞는다 — figurebot 404 복구 무력화 사고 재발 방지
    assert c.lookup("제목", soon.strftime("%Y-%m-%dT%H:%M:%SZ")) == eid
    assert c.has_id(eid) and c.in_window(soon)


# ── DRY_RUN: 쓰기는 가짜, 조회는 실제 호출 ──────────────────────────────
class _FakeResp:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = ""

    def json(self):
        return self._body


class _FakeSession:
    def __init__(self):
        self.posts = []

    def post(self, url, json=None, timeout=None):
        self.posts.append((url, json))
        if url.endswith("/events/list"):
            return _FakeResp(200, [{"id": "real-1", "summary": "실제", "start": "2026-01-01T00:00:00.000Z"}])
        return _FakeResp(200, {"id": "should-not-be-called"})


def test_dry_run_reads_hit_server_but_writes_do_not(monkeypatch):
    sess = _FakeSession()
    monkeypatch.setenv("DRY_RUN", "true")       # import 이후 세팅 — 호출 시점에 읽혀야 한다
    monkeypatch.setattr(dw, "DRY_RUN", False)
    monkeypatch.setattr(dw, "_get_session", lambda: sess)
    evs = dw.list_events("T")
    assert [e["id"] for e in evs] == ["real-1"]
    new_id = dw.create_event(topic_id="T", summary="드라이", start="2026-01-01T00:00:00Z", end="2026-01-01T01:00:00Z")
    assert new_id.startswith("dry-")
    assert dw.delete_event("real-1") is True
    assert [u for u, _ in sess.posts] == [f"{dw.API_BASE}/events/list"]   # 쓰기 2건은 서버에 안 갔다


# W8-0 .73 — DALWIKI_DISCORD_NOTIFY 액션 필터
def test_discord_notify_action_filter(monkeypatch):
    from dalwiki_client import discord_notify as dn
    queued = []
    monkeypatch.setattr(dn, "WEBHOOK_URL", "https://discord.test/hook")
    monkeypatch.setattr(dn, "_ensure_worker", lambda: None)
    monkeypatch.setattr(dn._queue, "put_nowait", lambda item: queued.append(item["action"]))
    monkeypatch.delenv("DALWIKI_DISCORD_NOTIFY", raising=False)
    for path in ("/events/create", "/events/update", "/events/delete"):
        dn.enqueue(path, {"id": "x"}, {})
    assert queued == ["CREATE", "UPDATE", "DELETE"]                # 미설정 = 구 동작(전부)
    queued.clear()
    monkeypatch.setenv("DALWIKI_DISCORD_NOTIFY", "create, Delete")
    for path in ("/events/create", "/events/update", "/events/delete"):
        dn.enqueue(path, {"id": "x"}, {})
    assert queued == ["CREATE", "DELETE"]
    queued.clear()
    monkeypatch.setenv("DALWIKI_DISCORD_NOTIFY", "none")
    dn.enqueue("/events/create", {"id": "x"}, {})
    assert queued == []


def test_categories_tree_is_read_only_in_dry_run(monkeypatch):
    """DRY_RUN 이어도 /categories/tree 는 실제 호출된다(가짜 dry- id 금지, dalbots-bmi.209)."""
    from dalwiki_client import client as C
    monkeypatch.setenv("DRY_RUN", "true")
    seen = {}

    def fake_post_real(path, body, retries=3):
        seen["path"] = path
        return {"status": 200, "body": {"categories": [{"id": "c1", "name": "A"}]}}
    monkeypatch.setattr(C, "_get_session", lambda: (_ for _ in ()).throw(AssertionError("no net")))
    assert "/categories/tree" in C._READ_ONLY_PATHS
    monkeypatch.setattr(C, "_post", fake_post_real)
    assert C.categories_tree("T")[0]["id"] == "c1" and seen["path"] == "/categories/tree"


def test_categories_tree_failure_raises(monkeypatch):
    from dalwiki_client import client as C
    monkeypatch.setattr(C, "_post", lambda path, body, retries=3: {"status": 500, "body": None})
    import pytest as _pt
    with _pt.raises(C.DalWikiError):
        C.categories_tree("T")


def test_list_events_splits_windows_longer_than_50_days(monkeypatch):
    """from~to 가 50일을 넘으면 49일 조각으로 나눠 호출하고 id 로 합친다(dalbots-bmi.223)."""
    from dalwiki_client import client as C
    calls = []

    def fake_post(path, body, retries=3):
        calls.append((body["from"], body["to"]))
        n = len(calls)
        return {"status": 200, "body": [{"id": f"e{n}", "summary": "x", "start": body["from"]},
                                        {"id": "shared", "summary": "y", "start": body["from"]}]}
    monkeypatch.setattr(C, "_post", fake_post)
    out = C.list_events("T", from_="2025-06-01T00:00:00.000Z", to="2025-09-30T00:00:00.000Z", take=1000)
    assert len(calls) == 3                                   # 121일 → 49+49+23
    assert calls[0][0] == "2025-06-01T00:00:00.000Z" and calls[-1][1] == "2025-09-30T00:00:00.000Z"
    assert sorted(e["id"] for e in out) == ["e1", "e2", "e3", "shared"]   # id 중복 제거


def test_list_events_short_window_single_call(monkeypatch):
    from dalwiki_client import client as C
    calls = []
    monkeypatch.setattr(C, "_post", lambda path, body, retries=3: (calls.append(1), {"status": 200, "body": []})[1])
    C.list_events("T", from_="2025-06-01T00:00:00.000Z", to="2025-07-15T00:00:00.000Z")
    assert len(calls) == 1


# ── .216 update_event clear_empty ────────────────────────────────────────
def test_update_event_default_omits_empty_fields(fake_dal, soon):
    eid = fake_dal.add_event("T", "AA", soon, description="<p>본문</p>", location="서울", link="https://x")
    ok, _ = dw.update_event(eid, description="", location=" ", link=None)
    body = fake_dal.paths("/events/update")[-1]
    assert ok and set(body) == {"id"}
    assert fake_dal.events[eid]["description"] == "<p>본문</p>"


def test_update_event_clear_empty_sends_null(fake_dal, soon):
    eid = fake_dal.add_event("T", "AA", soon, description="<p>본문</p>", location="서울", link="https://x")
    ok, _ = dw.update_event(eid, description=" ", location="", link=None,
                            clear_empty=("description", "location", "link"))
    body = fake_dal.paths("/events/update")[-1]
    assert ok and body == {"id": eid, "description": None, "location": None, "link": None}
    assert fake_dal.events[eid]["description"] is None


def test_update_event_clear_empty_keeps_real_values(fake_dal, soon):
    eid = fake_dal.add_event("T", "AA", soon)
    dw.update_event(eid, description="<p>새 본문</p>", clear_empty=("description", "link"))
    body = fake_dal.paths("/events/update")[-1]
    assert body == {"id": eid, "description": "<p>새 본문</p>", "link": None}


def test_update_event_clear_empty_rejects_unknown_field(fake_dal):
    with pytest.raises(ValueError):
        dw.update_event("e", clear_empty=("summary",))


# ── .217 update_or_create_event 404 정책 ─────────────────────────────────
def _uoc(eid, soon, **kw):
    return dw.update_or_create_event(eid, topic_id="T", summary="휴방", start=soon,
                                     end=soon + timedelta(hours=1), **kw)


def test_uoc_404_creates_by_default_and_not_with_flag(fake_dal, soon):
    assert _uoc("gone", soon) in fake_dal.events                         # 구 동작
    n = len(fake_dal.events)
    assert _uoc("gone", soon, create_on_404=False) is None
    assert len(fake_dal.events) == n and not fake_dal.paths("/events/create")[1:]


def test_uoc_404_recovery_respects_category(fake_dal, soon):
    other = fake_dal.add_event("T", "휴방", soon, categoryId="B")         # 다른 멤버의 같은 제목·시각
    cache = TopicCache("T")
    cache.load(days_back=1, days_forward=10)
    new_id = _uoc("gone", soon, category_id="A", cache=cache, create_on_404=False)
    assert new_id is None and fake_dal.events[other]["categoryId"] == "B"   # 남의 것 안 덮음
    mine = fake_dal.add_event("T", "휴방", soon, categoryId="A")
    cache.load(days_back=1, days_forward=10)
    assert _uoc("gone", soon, category_id="A", cache=cache, description="<p>x</p>") == mine


def test_uoc_404_recovery_falls_back_to_uncategorized(fake_dal, soon):
    legacy = fake_dal.add_event("T", "휴방", soon)                        # 카테고리 없는 옛 이벤트
    cache = TopicCache("T")
    cache.load(days_back=1, days_forward=10)
    assert _uoc("gone", soon, category_id="A", cache=cache) == legacy
    assert fake_dal.events[legacy]["categoryId"] == "A"


def test_guard_location_drops_single_char(monkeypatch):
    from dalwiki_client import client as C
    assert C._guard_location("A") is None and C._guard_location(" ") is None
    assert C._guard_location("AB") == "AB"


# API 키가 없으면 쓰기를 멈춘다(조회·드라이런은 그대로)
def _no_key(monkeypatch):
    import requests
    posts = []
    monkeypatch.delenv("DRY_RUN", raising=False)
    monkeypatch.delenv("DALWIKI_API_KEY", raising=False)
    monkeypatch.setattr(dw, "DRY_RUN", False)
    monkeypatch.setattr(dw, "API_KEY", "")
    monkeypatch.setattr(dw, "_session", None)

    def post(self, url, json=None, timeout=None):
        posts.append((url.rsplit("/", 1)[1], self.headers.get("X-Api-Key")))
        return _FakeResp(200, [] if url.endswith("/list") else {"id": "real"})

    monkeypatch.setattr(requests.Session, "post", post)
    return posts


def test_writes_without_api_key_are_refused(monkeypatch):
    posts = _no_key(monkeypatch)
    for call in (lambda: dw.create_event(topic_id="T", summary="일정", start="2026-01-01T00:00:00Z",
                                         end="2026-01-01T01:00:00Z"),
                 lambda: dw.update_event("e1", summary="일정"),
                 lambda: dw.delete_event("e1")):
        with pytest.raises(dw.MissingApiKey):
            call()
    assert posts == []
    assert dw.list_events("T") == []             # 조회는 된다
    monkeypatch.setenv("DRY_RUN", "true")
    assert dw.create_event(topic_id="T", summary="일정", start="2026-01-01T00:00:00Z",
                           end="2026-01-01T01:00:00Z").startswith("dry-")


def test_api_key_loaded_after_first_read_is_used(monkeypatch):
    posts = _no_key(monkeypatch)
    dw.list_events("T")
    monkeypatch.setenv("DALWIKI_API_KEY", "k1")
    assert dw.delete_event("e1") is True
    assert posts == [("list", None), ("delete", "k1")]
