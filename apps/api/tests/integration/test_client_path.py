"""The whole path of a new seller in one test, over HTTP, on the live switches and Amazon's own
error list: connect, import, bring one listing in, add a product, write, score, approve, send,
refused with a real code, correct, approve, send, read, stock, live, alert, similar products,
keywords.

Every request goes through the API; every job it queues runs through the real wrapper; every
marketplace call goes through the account connected here, the real adapter and its limiter to the
in-process fake marketplace, which keeps one store of the seller's items. The writer and the
scorer are the pipeline stub, so nothing is paid for. A failure names the step it stopped at."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Final

import httpx
import pytest
from tests.support.fake_marketplace import build_fake
from tests.support.live_switches import apply_live_switches

from .conftest import LOCAL_HOSTS
from .factories import ean
from .generation_support import CATEGORY, GenWorld, gen_world
from .health_support import seed_defs
from .images_support import picture
from .marketplace_support import CFG, FAKE_BASE, MKT_ENV, install_fake, query_of
from .public_images_support import public_hosting
from .review_support import OPERATOR, OWNER, REVIEWER, run_job

pytestmark = [
    pytest.mark.allow_hosts(LOCAL_HOSTS),
    pytest.mark.stub_only,
    pytest.mark.package_warnings,
]
__all__ = ["gen_world", "public_hosting"]

V1: Final = "/api/v1"
SELLER: Final = "A1CLIENTPATH"
MARKET: Final = "A21TJRUUN4KGV"
OLD: Final = ("SHIRT-OLD-1", "SHIRT-OLD-2")
SKU: Final = "KURTA-NEW-1"
BARCODE: Final = "externally_assigned_product_identifier"
CHART: Final = {"unit": "cm", "basis": "garment", "rows": [{"size": "M", "chest": 100}]}


@contextmanager
def step(name: str) -> Iterator[None]:
    try:
        yield
    except BaseException as exc:
        exc.add_note(f"client path stopped at: {name}")
        raise


@dataclass
class Path:
    world: GenWorld
    api: httpx.AsyncClient
    fake: Any

    async def ask(
        self, method: str, url: str, want: int = 200, *, by: str = OWNER, **kwargs: Any
    ) -> Any:
        """One request of the seller's own app; `want` is the only status that passes."""
        headers = {**self.world.headers(by), **kwargs.pop("headers", {})}
        response = await self.api.request(method, V1 + url, headers=headers, **kwargs)
        assert response.status_code == want, f"{method} {url}: {response.text}"
        return response.json()

    async def work(self) -> None:
        """The worker: every queued job of the brand and every job that comes with it."""
        for _ in range(4):
            queued = self.world.conn.execute(
                "SELECT id FROM job_runs WHERE tenant_id = %s AND status = 'queued' "
                "ORDER BY queued_at",
                [self.world.tenant("acme")],
            ).fetchall()
            for (queued_id,) in queued:
                await run_job(queued_id)

    async def done(self, job_id: str, status: str = "succeeded") -> None:
        await self.work()
        job = await self.ask("GET", f"/jobs/{job_id}")
        assert job["status"] == status, job

    async def control(self, **body: Any) -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(self.fake), base_url=FAKE_BASE
        ) as client:
            assert (await client.post("/__control", json=body)).status_code == 200

    def writes(self) -> list[dict[str, Any]]:
        calls = self.fake.state.fake.calls
        return [c for c in calls if c["method"] in ("PUT", "PATCH")]

    async def approve(self, listing: str, version: str) -> None:
        body = {"listing_id": listing, "listing_version_id": version, "decision": "approve"}
        out = await self.ask("POST", "/listings/approve", by=REVIEWER, json={"items": [body]})
        assert out["items"][0]["http_status"] == 200, out

    async def send(self, listing: str, version: str, job: str = "succeeded") -> None:
        body = {"listing_id": listing, "listing_version_id": version}
        out = await self.ask("POST", "/listings/publish", 202, by=OPERATOR, json={"items": [body]})
        assert out["items"][0]["http_status"] == 202, out
        await self.done(out["items"][0]["job_id"], job)

    async def read_now(self, listing: str) -> dict[str, Any]:
        out = await self.ask("POST", f"/listings/{listing}/refresh-status", 202, by=OPERATOR)
        await self.done(out["job_id"])
        status: dict[str, Any] = await self.ask("GET", f"/listings/{listing}/status")
        return status


@pytest.fixture
def amazon_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """The seed loads Amazon's committed error list, as production has it, not the fake's."""
    from app import cli

    monkeypatch.setattr(cli, "ERROR_MAP_FAKE_PATH", cli.ERROR_MAP_AMAZON_PATH)


@pytest.fixture
async def path(
    amazon_errors: None, gen_world: GenWorld, public_hosting: str, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Path]:
    from app.adapters.base import NullSink
    from app.core.config import get_settings
    from app.main import create_app
    from app.workers import adapters, catalog_readers

    apply_live_switches(monkeypatch)
    live = {k: v for k, v in MKT_ENV.items() if not k.startswith("FLIPKART")}
    spapi = {"AMAZON_SPAPI_ENDPOINT": "http://127.0.0.1:4020", "AMAZON_USE_SANDBOX": "true"}
    for name, value in {**live, **spapi}.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    fake = build_fake(CFG)
    install_fake(monkeypatch, fake)
    monkeypatch.setattr(adapters, "make_transport", lambda: httpx.ASGITransport(app=fake))

    async def catalog_reader(tenant_id: uuid.UUID, account_id: uuid.UUID) -> Any:
        """The account's own adapter; the report document's link leads to the fake too."""
        adapter: Any = await adapters.open_adapter(tenant_id, account_id, sink=NullSink())
        adapter._report_transport = httpx.ASGITransport(app=fake)
        return adapter

    catalog_readers.set_catalog_reader_factory(catalog_reader)
    conn = gen_world.conn
    had = conn.execute(
        "SELECT 1 FROM evaluation_checks WHERE marketplace = 'amazon' AND category = %s",
        [CATEGORY],
    ).fetchone()
    seed_defs(conn, CATEGORY)
    transport = httpx.ASGITransport(app=create_app(), client=("203.0.113.7", 40000))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        made = Path(gen_world, client, fake)
        await made.control(spapi_one_store=True)
        try:
            yield made
        finally:
            catalog_readers.set_catalog_reader_factory(None)
    if had is None:
        with conn.transaction():
            conn.execute("SET LOCAL session_replication_role = replica")
            for table in ("evaluation_checks", "evaluation_dimensions"):
                conn.execute(
                    f"DELETE FROM {table} WHERE marketplace = 'amazon' AND category = %s",  # noqa: S608
                    [CATEGORY],
                )


def _shirt(sku: str, asin: str, name: str) -> dict[str, Any]:
    return {
        "sku": sku,
        "asin": asin,
        "status": "Active",
        "item_name": name,
        "price": "399.00",
        "bullets": ["Soft 100% cotton, regular fit", "Machine wash cold"],
        "description": "A round-neck cotton T-shirt for everyday wear.",
    }


def _kurta(asin: str, rank: int, brand: str) -> dict[str, Any]:
    node = "1968255031"
    return {
        "asin": asin,
        "summaries": [
            {"marketplaceId": MARKET, "itemName": f"Cotton kurta {asin}", "brand": brand}
        ],
        "productTypes": [{"marketplaceId": MARKET, "productType": "KURTA"}],
        "classifications": [
            {
                "marketplaceId": MARKET,
                "classifications": [{"classificationId": node, "displayName": "Kurtas"}],
            }
        ],
        "salesRanks": [
            {
                "marketplaceId": MARKET,
                "classificationRanks": [
                    {"classificationId": node, "title": "Kurtas", "rank": rank}
                ],
            }
        ],
    }


async def test_the_whole_path_of_a_new_seller(path: Path) -> None:
    ask = path.ask

    with step("connect"):
        begun = await ask("POST", "/marketplaces/connect", json={"marketplace": "amazon"})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(path.fake)) as browser:
            agreed = await browser.get(f"{begun['authorize_url']}&seller={SELLER}")
        back = await path.api.get(
            f"{V1}/marketplaces/amazon/callback", params=query_of(agreed.headers["location"])
        )
        pending = query_of(back.headers["location"])["pending"]
        account = await ask("POST", "/marketplaces/connect/confirm", json={"pending": pending})
        assert account["status"] == "active"

    with step("import"):
        rows = [
            _shirt(OLD[0], "B0PATHOLD1", "Navy Cotton T-shirt for Men"),
            _shirt(OLD[1], "B0PATHOLD2", "Grey Cotton T-shirt for Men"),
        ]
        await path.control(spapi_catalog_listings={"rows": rows})
        body = {"marketplace_account_id": account["id"]}
        started = await ask("POST", "/listing-health/catalog-imports", 202, json=body)
        await path.done(started["job_id"])
        url = f"/listing-health/snapshots?marketplace_account_id={account['id']}"
        snapshots = {s["seller_sku"]: s for s in (await ask("GET", url))["data"]}
        assert sorted(snapshots) == sorted(OLD)
        assert not any(s["in_kuinn"] for s in snapshots.values())

    with step("bring in one listing"):
        snapshot = snapshots[OLD[0]]["id"]
        brought = await ask("POST", f"/listing-health/snapshots/{snapshot}/adopt", 201, by=OPERATOR)
        old = await ask("GET", f"/listings/{brought['listing_id']}")
        assert (old["external_id"], old["status"]) == ("B0PATHOLD1", "published")
        await path.work()

    with step("add a product"):
        barcode = ean()
        product = await ask(
            "POST",
            "/products",
            201,
            by=OPERATOR,
            json={
                "sku": SKU,
                "title": "Cotton Kurta Set",
                "category": CATEGORY,
                "mrp": "1499.00",
                "selling_price": "999.00",
                "gender": "women",
                "product_identifier": {"type": "ean", "value": barcode},
                "attributes": {"color": "blue", "fabric_type": "cotton", "style": "Straight"},
                "size_chart": CHART,
            },
        )
        photo = picture(1000, 1000, fmt="PNG")
        for form in (
            {"slot": "main"},
            {"slot": "secondary", "role": "back"},
            {"slot": "secondary", "role": "close_up"},
        ):
            taken = await ask(
                "POST",
                "/images/upload",
                202,
                by=OPERATOR,
                data={"product_id": product["id"], **form},
                files={"file": ("photo.png", photo, "image/png")},
            )
            await path.done(taken["job_id"])

    with step("write"):
        body = {"product_id": product["id"], "marketplace": "amazon"}
        written = await ask("POST", "/listings/generate", 202, by=OPERATOR, json=body)
        await path.done(written["job_id"])
        listing = written["listing_id"]
        draft = await ask("GET", f"/listings/{listing}")
        assert draft["status"] == "validated", draft
        first = draft["current_version_id"]

    async def score() -> dict[str, Any]:
        scans = await ask(
            "POST", "/listing-health/scans", 202, json={"targets": [{"listing_id": listing}]}
        )
        scan = scans["data"][0]["id"]
        await path.work()
        scored: dict[str, Any] = await ask("GET", f"/listing-health/scans/{scan}")
        assert scored["status"] == "succeeded", scored
        return scored

    with step("score"):
        assert (await score())["report"] is not None

    with step("approve"):
        await path.approve(listing, first)

    with step("send, refused with a real code"):
        path.fake.state.fake.spapi_invalid.add(SKU)
        refusal = {
            "code": "8572",
            "message": "The barcode does not match this product.",
            "severity": "ERROR",
            "attributeNames": [BARCODE],
        }
        await path.control(spapi_issues={SKU: [refusal]})
        await path.send(listing, first, "failed")
        path.fake.state.fake.spapi_invalid.clear()
        assert len(path.writes()) == 1
        assert (await ask("GET", f"/listings/{listing}/status"))["status"] == "failed"
        issues = await ask("GET", f"/issues?listing_id={listing}")
        assert "IDENTIFIER_DUPLICATE" in [i["error_code"] for i in issues["data"]]

    with step("correct"):
        url = f"/products/{product['id']}"
        read = await path.api.get(V1 + url, headers=path.world.headers(OPERATOR))
        barcode = ean()
        await ask(
            "PATCH",
            url,
            by=OPERATOR,
            headers={"If-Match": read.headers["ETag"]},
            json={"product_identifier": {"type": "ean", "value": barcode}},
        )
        second = (await ask("GET", f"/listings/{listing}"))["current_version_id"]
        assert second != first
        assert len(path.writes()) == 1  # nothing goes out by itself

    with step("approve the correction"):
        await path.approve(listing, second)

    with step("send again"):
        await path.send(listing, second)
        assert len(path.writes()) == 2
        attributes = json.loads(path.writes()[-1]["body"])["attributes"]
        assert attributes[BARCODE][0]["value"] == barcode

    with step("read, stock, live"):
        await path.control(spapi_get={SKU: "buyable"}, spapi_stock={SKU: [5]})
        live = await path.read_now(listing)
        assert (live["status"], live["marketplace_state"]) == ("published", "live"), live
        issues = await ask("GET", f"/issues?listing_id={listing}")
        open_errors = [
            (i["source"], i["error_code"], i["message"])
            for i in issues["data"]
            if i["severity"] == "error"
        ]
        assert open_errors == []

    with step("alert"):
        from app.workers.periodic import schedule_monitor_pass, schedule_status_sync

        await path.control(spapi_get={SKU: "discoverable"}, spapi_stock={SKU: [0]})
        path.world.conn.execute(  # the time of its next read has come
            "UPDATE listings SET next_sync_at = now() - interval '1 second' WHERE id = %s",
            [listing],
        )
        assert await schedule_status_sync() >= 1
        await path.work()
        assert await schedule_monitor_pass() >= 1
        await path.work()
        alerts = await ask("GET", f"/monitoring/alerts?listing_id={listing}&state=open")
        assert [a["error_code"] for a in alerts["data"]] == ["LISTING_NOT_BUYABLE"], alerts
        assert "out of stock" in json.dumps(alerts["data"])
        assert len(path.writes()) == 2

    with step("similar products"):
        own = (await ask("GET", f"/listings/{listing}"))["external_id"]
        others = [f"B0OTHER{i:03d}" for i in range(12)]
        found = [_kurta(asin, i + 1, "Other Brand") for i, asin in enumerate(others)]
        await path.control(
            spapi_catalog_item={own: _kurta(own, 3, "Acme")},
            spapi_catalog_keywords={
                "women cotton kurta sets": found,
                "women blue kurta sets": found,
            },
            spapi_pricing={
                a: {"amount": f"{400 + 25 * i}.00"} for i, a in enumerate([own, *others])
            },
        )
        begun = await ask("POST", f"/competitors/listings/{listing}/refresh", 202, by=OPERATOR)
        await path.done(begun["job_id"])
        similar = (await ask("GET", f"/competitors/listings/{listing}"))["comparables"]
        assert 1 <= len(similar["items"]) <= 10 and similar["pricing"] == "ok", similar
        assert own not in [i["asin"] for i in similar["items"]]

    with step("keywords"):
        await score()
        keywords = (await ask("GET", f"/keywords/listings/{listing}"))["keyword_set"]
        assert keywords is not None and keywords["stale"] is False
        terms = [
            t["term"] for c in keywords["clusters"] if c["kind"] == "primary" for t in c["terms"]
        ]
        applied = await ask(
            "POST",
            f"/keywords/listings/{listing}/apply",
            json={
                "keyword_set_id": keywords["id"],
                "based_on_version_id": second,
                "terms": terms[:1],
            },
        )
        assert applied["added"] == terms[:1] and applied["version_id"] != second
        now = await ask("GET", f"/listings/{listing}")
        assert now["approved_version_id"] != applied["version_id"]
        assert len(path.writes()) == 2  # the new version waits for a teammate
