"""GooglePhotosProvider against a fake gpwc client that uses gpwc's real response parser.

Raw payloads mirror the array layouts gpwc's parser reads (gpwc/parser.py at the pinned commit),
so these tests check our mapping of gpwc's objects, request payloads and error translation.
"""

from pathlib import Path
from typing import Any

import pytest
import requests
from gpwc.models import ApiResponse
from gpwc.parser import parse_response_data

from google_photos_date_auditor.models import CaptureTime
from google_photos_date_auditor.providers import (
    AuthenticationError,
    MutationRejectedError,
    PageCursor,
    ProviderError,
    RateLimitError,
    TransientError,
)
from google_photos_date_auditor.providers.google_photos import (
    AuthStore,
    GooglePhotosProvider,
    _retry_after,
)


def raw_library_item(
    key: str, ts: int, tz_ms: int, *, archived=False, video=False, shared=False, coordinates=None
):
    ext: dict[str, Any] = {"76647426": [5000]} if video else {}
    if coordinates is not None:
        ext["129168200"] = [None, [coordinates]]  # where gpwc reads the location
    return [
        key,
        ["https://thumb", 100, 100],
        ts,
        f"dedup-{key}",
        tz_ms,
        ts,
        None,
        [[27]] if shared else [],
        None,
        None,
        None,
        None,
        [0],
        archived,
        ext,
    ]


def raw_batch_item(key: str, filename: str | None, ts: int, tz_ms: int):
    return [key, [None, None, "", filename, None, None, ts, tz_ms, ts, 1234, [1, 0, 2]]]


class FakeClient:
    def __init__(self, account: str = "me@example.com", base_path: str = "/") -> None:
        self.global_data = {"oPEP7c": account}
        self.base_path = base_path
        self.session = requests.Session()
        self.pages: dict[str | None, Any] = {}
        self.batch: list[Any] | None = []
        self.write_ok = True
        self.raise_next: Exception | None = None
        self.sent: list[Any] = []

    def send_api_request(self, payloads):
        payload = payloads[0]
        self.sent.append(payload)
        if self.raise_next is not None:
            exc, self.raise_next = self.raise_next, None
            raise exc
        raw: Any  # JSON arrays; gpwc annotates parse_response_data's argument as dict
        if payload.rpcid == "lcxiM":
            raw = self.pages.get(payload.data[0])
        elif payload.rpcid == "EWgK9e":
            raw = None if self.batch is None else [[None, self.batch]]
        elif payload.rpcid == "DaSgWe":
            raw = [[]] if self.write_ok else None
        else:
            raise AssertionError(payload.rpcid)
        data = parse_response_data(payload.rpcid, raw) if payload.parse_response and raw else raw
        return [ApiResponse(payload.rpcid, data, raw is not None, payload.payload_id)]


@pytest.fixture
def cookies(tmp_path: Path) -> Path:
    path = tmp_path / "cookies.txt"
    path.write_text("# Netscape HTTP Cookie File\n")
    return path


def make(cookies: Path, client: FakeClient, **kw) -> GooglePhotosProvider:
    return GooglePhotosProvider(cookies, client_factory=lambda p, i, t: client, **kw)


def test_account_binding(cookies: Path) -> None:
    provider = make(cookies, FakeClient(), expected_account="ME@example.com")
    assert provider.account == "me@example.com"
    with pytest.raises(AuthenticationError, match="different Google account"):
        make(cookies, FakeClient(), expected_account="other@example.com")


def test_missing_cookies_file(tmp_path: Path) -> None:
    with pytest.raises(AuthenticationError):
        GooglePhotosProvider(tmp_path / "none.txt", client_factory=lambda p, i, t: FakeClient())


def test_expired_session_is_auth_error(cookies: Path) -> None:
    def broken(p, i, t):
        raise IndexError("no _gd script")  # what gpwc raises on a signed-out page

    with pytest.raises(AuthenticationError, match="expired"):
        GooglePhotosProvider(cookies, client_factory=broken)


def test_listing_maps_items_and_cursor(cookies: Path) -> None:
    client = FakeClient()
    client.pages[None] = [
        [
            raw_library_item("a", 1_764_336_221_000, 3_600_000),
            raw_library_item("b", 1_764_336_000_000, -18_000_000, archived=True),
            raw_library_item("v", 1_764_335_000_000, 0, video=True),
            raw_library_item("s", 1_764_334_000_000, 0, shared=True),
        ],
        "next-token",
        "1764334000000",
    ]
    provider = make(cookies, client, page_size=250)
    page = provider.list_library_page(PageCursor())
    a, b, v, s = page.items
    assert a.capture == CaptureTime(1_764_336_221_000, 3600)
    assert a.dedup_key == "dedup-a"
    assert b.is_archived and b.capture is not None and b.capture.offset_seconds == -18000
    assert v.is_video and not a.is_video
    assert not s.is_owned and a.is_owned
    assert page.next_cursor == PageCursor("next-token", 1_764_333_999_999)
    sent = client.sent[0]
    assert sent.data == [None, None, 250, None, 1, 3]  # source 3 = library + archive


def test_listing_gives_the_zone_of_the_photos_location(cookies: Path) -> None:
    client = FakeClient()
    client.pages[None] = [
        [
            # The listing gives [latitude, longitude] as integers in units of 1e-7 degrees
            # (confirmed against a live library: [470228944, 82917833] is Kriens, Switzerland).
            raw_library_item("ch", 1_764_336_221_000, 3_600_000, coordinates=[470228944, 82917833]),
            raw_library_item(
                "ny", 1_764_336_100_000, -18_000_000, coordinates=[407128000, -740060000]
            ),
            raw_library_item("none", 1_764_336_000_000, 3_600_000),
            raw_library_item("deg", 1_764_335_500_000, 3_600_000, coordinates=[47.02, 8.29]),
            raw_library_item("bad", 1_764_335_000_000, 3_600_000, coordinates=[4_000_000_000, 8]),
        ],
        None,
        None,
    ]
    ch, ny, none, deg, bad = make(cookies, client).list_library_page(PageCursor()).items
    assert ch.zone == "Europe/Zurich"
    assert ny.zone == "America/New_York"
    assert none.zone is None
    assert deg.zone is None  # not the listing's format: not guessed
    assert bad.zone is None


def test_listing_end_and_mid_list_gap(cookies: Path) -> None:
    client = FakeClient()
    client.pages[None] = [[raw_library_item("a", 1000, 0)], None, "1000"]
    provider = make(cookies, client)
    assert provider.list_library_page(PageCursor()).next_cursor is None
    with pytest.raises(ProviderError, match="empty"):
        provider.list_library_page(PageCursor(page_id="gone"))
    empty = FakeClient()
    assert make(cookies, empty).list_library_page(PageCursor()).items == ()


def test_details_map_filenames_and_omit_unknown(cookies: Path) -> None:
    client = FakeClient()
    client.batch = [
        raw_batch_item("a", "PXL_20261128_142341214.jpg", 1_764_340_000_000, 3_600_000),
        raw_batch_item("b", None, 1_764_340_000_000, 3_600_000),
        raw_batch_item("zzz", "other.jpg", 1, 0),
    ]
    details = make(cookies, client).get_details(["a", "b", "c"])
    assert details["a"].filename == "PXL_20261128_142341214.jpg"
    assert details["a"].capture == CaptureTime(1_764_340_000_000, 3600)
    assert details["b"].filename is None
    assert "c" not in details and "zzz" not in details


def test_details_without_payload_is_transient(cookies: Path) -> None:
    client = FakeClient()
    client.batch = None
    with pytest.raises(TransientError):
        make(cookies, client).get_details(["a"])


def test_set_capture_time_sends_seconds(cookies: Path) -> None:
    client = FakeClient()
    provider = make(cookies, client)
    provider.set_capture_time("a", "dedup-a", CaptureTime(1_764_336_221_000, 3600))
    assert client.sent[-1].rpcid == "DaSgWe"
    assert client.sent[-1].data == [[["dedup-a", 1_764_336_221, 3600]]]


def test_set_capture_time_rejections(cookies: Path) -> None:
    client = FakeClient()
    client.write_ok = False
    provider = make(cookies, client)
    with pytest.raises(MutationRejectedError):
        provider.set_capture_time("a", "d", CaptureTime(1_764_336_221_000, 3600))
    with pytest.raises(ProviderError):
        provider.set_capture_time("a", "d", CaptureTime(1_764_336_221_500, 3600))
    with pytest.raises(ProviderError):
        provider.set_capture_time("a", "d", CaptureTime(1_764_336_221_000, None))


def http_error(status: int, headers: dict[str, str] | None = None) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers or {})
    return requests.HTTPError(response=response)


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (http_error(429, {"Retry-After": "12"}), RateLimitError),
        (http_error(503), TransientError),
        (http_error(401), AuthenticationError),
        (http_error(400), ProviderError),
        (requests.ConnectionError(), TransientError),
        (requests.Timeout(), TransientError),
    ],
)
def test_error_translation(cookies: Path, exc: Exception, kind: type[Exception]) -> None:
    client = FakeClient()
    client.raise_next = exc
    with pytest.raises(kind) as info:
        make(cookies, client).get_details(["a"])
    if isinstance(info.value, RateLimitError):
        assert info.value.retry_after == 12.0


def test_retry_after_http_date() -> None:
    response = requests.Response()
    response.headers["Retry-After"] = "Wed, 21 Oct 2015 07:28:00 GMT"
    assert _retry_after(response) == 0.0
    response.headers["Retry-After"] = "garbage"
    assert _retry_after(response) is None


def test_item_url_uses_account_path(cookies: Path) -> None:
    assert make(cookies, FakeClient()).item_url("k") == "https://photos.google.com/photo/k"
    assert (
        make(cookies, FakeClient(base_path="/u/1/")).item_url("k")
        == "https://photos.google.com/u/1/photo/k"
    )


def test_threads_get_separate_sessions(cookies: Path) -> None:
    import threading

    provider = make(cookies, FakeClient())
    sessions = []

    def grab() -> None:
        sessions.append(provider._client().session)

    threads = [threading.Thread(target=grab) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len({id(s) for s in sessions}) == 3


def test_auth_store_round_trip_and_permissions(tmp_path: Path, cookies: Path) -> None:
    store = AuthStore(tmp_path / "auth")
    with pytest.raises(AuthenticationError):
        store.load()
    store.save_cookies(cookies)
    store.bind_account("me@example.com", 1)
    loaded = store.load()
    assert loaded.account == "me@example.com" and loaded.account_index == 1
    if hasattr(__import__("os"), "geteuid"):
        assert store.cookies_path.stat().st_mode & 0o777 == 0o600
        assert store.directory.stat().st_mode & 0o777 == 0o700
    assert store.clear()
    assert not store.clear()
