"""Products (owner steps S12, S13). Create, list and read are S12's (CODE-PLAN S12 T9-T12): the
route maps the request onto the service and the view onto `ProductOut`; domain errors render
through the shared handlers (`app/api/errors.py`). The CSV import is S13b's: the route reads the `file` part and hands it to
`app.services.imports.upload`; a file or header problem is 422 `IMPORT_FAILED` with the file-level
report in the envelope's `error_report`."""

from __future__ import annotations

from dataclasses import asdict
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile
from fastapi import Path as PathParam
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import Marketplace

from app.api.errors import ApiError
from app.api.pagination import PageInfo, PageParams, encode_cursor
from app.api.v1.deps import IdempotencyKey, IfMatch, get_current_principal
from app.api.v1.routers.catalog import photo_view_fields
from app.api.v1.schemas.brand_profile import PartyIn, PartyOut
from app.api.v1.schemas.home import ListingBucketFilter
from app.api.v1.schemas.images import PhotoMatchOut
from app.api.v1.schemas.imports import ImportAccepted
from app.api.v1.schemas.products import (
    CategorySuggestionOut,
    ColourwayOut,
    FibreOut,
    FieldSourceOut,
    HsnSuggestionOut,
    ItemSizeIn,
    ItemSizeOut,
    PackageIn,
    PackageOut,
    PhotoFactOut,
    PhotoReadOut,
    PhotoViewOut,
    ProductCreate,
    ProductIdentifierOut,
    ProductImageOut,
    ProductOut,
    ProductPage,
    ProductPatch,
    RecategorizeIn,
    SizeChart,
    SizeChartCheckOut,
    SizeChartRow,
    SizeChartSuggestionOut,
    SuggestedSizeChart,
    SuggestionsOut,
)
from app.api.v1.surface import OPS, route
from app.core.errors import ConflictError
from app.core.rbac import Principal
from app.services import product_edit, product_recategorize, products
from app.services.images import CreateUpload
from app.services.imports import upload
from app.services.intake_values import PartyInput
from app.services.photo_match import state_fields

router = APIRouter()


def party_input(party: PartyIn) -> PartyInput:
    return PartyInput(**party.model_dump())


def size_chart_dict(chart: SizeChart) -> dict[str, Any]:
    """The wire table with absent measurements dropped (`normalize_size_chart` checks it)."""
    return {
        "unit": chart.unit,
        "basis": chart.basis,
        "rows": [row.model_dump(exclude_none=True) for row in chart.rows],
    }


CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]


def party_out(view: products.PartyView | None) -> PartyOut | None:
    if view is None:
        return None
    return PartyOut.model_construct(
        id=view.id,
        legal_name=view.legal_name,
        address_line1=view.address_line1,
        address_line2=view.address_line2,
        city=view.city,
        state_code=view.state_code,
        postal_code=view.postal_code,
        country_code=view.country_code,
        gstin=view.gstin,
        inherited=view.inherited,
    )


def _image_out(detail: Any) -> ProductImageOut:
    """The wire fields only (SI7: the stored report and border stay server-side)."""
    fields = {name: getattr(detail, name) for name in ProductImageOut.model_fields}
    fields["fixes"] = list(detail.fixes)
    match = detail.photo_match
    fields["photo_match"] = None if match is None else PhotoMatchOut(**state_fields(match))
    return ProductImageOut.model_construct(**fields)


def _suggestion(found: dict[str, Any] | None) -> SizeChartSuggestionOut | None:
    """SI12: the size-chart read of the live photo; the chart is the normalised stored table."""
    if found is None:
        return None
    chart = found.get("chart")
    return SizeChartSuggestionOut.model_construct(
        image_id=found["image_id"],
        status=found["status"],
        chart=(
            None
            if chart is None
            else SuggestedSizeChart.model_construct(
                unit=chart["unit"],
                basis=chart["basis"],
                rows=[SizeChartRow.model_construct(**row) for row in chart["rows"]],
            )
        ),
        unit_source_line=found.get("unit_source_line"),
        confidence=found.get("confidence"),
        read_at=found.get("read_at"),
    )


def _chart(chart: dict[str, Any] | None) -> SizeChart | None:
    if chart is None:
        return None
    rows = chart["rows"]
    assert isinstance(rows, list)  # noqa: S101 - the service built it
    return SizeChart.model_construct(
        unit=chart["unit"],
        basis=chart["basis"],
        rows=[SizeChartRow.model_construct(**row) for row in rows],
    )


def _out(view: products.ProductView) -> ProductOut:
    """A DB-sourced row is built, not validated: the DB CHECKs are the read-side truth, and
    `ProductOut`'s input patterns (`Sku`, the non-blank title, the slug) must not turn one stored row
    into a 500 for the whole tenant list. The service already keeps `attributes` to wire scalars."""
    fibres = view.fiber_composition
    return ProductOut.model_construct(
        style_number=view.style_number,
        brand_name=view.brand_name,
        brand_name_inherited=view.brand_name_inherited,
        gender=view.gender,  # type: ignore[arg-type]  # the DB CHECK holds the six values
        product_type=view.product_type,
        variant_attributes=view.variant_attributes,
        mrp=view.mrp,
        selling_price=view.selling_price,
        currency=view.currency,
        fiber_composition=(
            None if fibres is None else [FibreOut.model_construct(**f) for f in fibres]
        ),
        size_chart=_chart(view.size_chart),
        size_chart_url=view.size_chart_url,
        manufacturer=party_out(view.manufacturer),
        image_details=[_image_out(d) for d in view.image_details],
        colourways=[
            ColourwayOut.model_construct(id=c.id, colour=c.colour, colour_sku=c.colour_sku)
            for c in view.colourways
        ],
        id=view.id,
        sku=view.sku,
        title=view.title,
        status=view.status,
        category=view.category,
        attributes=view.attributes,
        images=view.images,
        parent_product_id=view.parent_product_id,
        created_at=view.created_at,
        updated_at=view.updated_at,
        archived_at=view.archived_at,
        photo_facts=[PhotoFactOut.model_construct(**asdict(p)) for p in view.photo_facts],
        photo_read=(
            None
            if view.photo_read is None
            else PhotoReadOut(
                status=view.photo_read.status,
                at=view.photo_read.at,
                written=view.photo_read.written,
                asked=view.photo_read.asked,
            )
        ),
        photo_reading=view.photo_reading,
        photo_links=list(view.photo_links),
        photo_links_pending=view.photo_links_pending,
        product_identifier=(
            None
            if view.product_identifier is None
            else ProductIdentifierOut.model_construct(
                type=view.product_identifier[0],  # type: ignore[arg-type]
                value=view.product_identifier[1],
            )
        ),
        identifier_exemption=view.identifier_exemption,
        hsn_code=view.hsn_code,
        package=None if view.package is None else PackageOut.model_construct(**view.package),
        item=None if view.item is None else ItemSizeOut.model_construct(**view.item),
        package_warnings=view.package_warnings,  # type: ignore[arg-type]
        country_of_origin=view.country_of_origin,
        field_sources={
            key: FieldSourceOut.model_construct(
                kind=source.kind, image_id=source.image_id, confidence=source.confidence
            )
            for key, source in view.field_sources.items()
        },
        size_chart_suggestion=_suggestion(view.size_chart_suggestion),
        size_chart_read_enabled=view.size_chart_read_enabled,
        category_suggest_enabled=view.category_suggest_enabled,
        thumbnail_url=view.thumbnail_url,
        thumbnail_expires_at=view.thumbnail_expires_at,
        variation_theme=view.variation_theme,
        size_run=view.size_run,
        photo_views=[
            PhotoViewOut.model_construct(
                **photo_view_fields(state.rule),
                status=state.status,
                image_ids=list(state.image_ids),
            )
            for state in view.photo_views
        ],
        size_chart_check=(
            None
            if view.size_chart_check is None
            else SizeChartCheckOut.model_construct(
                required=view.size_chart_check.required,
                saved=view.size_chart_check.saved,
                missing_sizes=list(view.size_chart_check.missing_sizes),
                unused_sizes=list(view.size_chart_check.unused_sizes),
            )
        ),
        suggestions=SuggestionsOut.model_construct(
            category=(
                None
                if view.category_suggestion is None
                else CategorySuggestionOut.model_validate(view.category_suggestion)
            ),
            hsn_code=(
                None
                if view.hsn_suggestion is None
                else HsnSuggestionOut.model_construct(
                    value=view.hsn_suggestion.value, basis=view.hsn_suggestion.basis
                )
            ),
        ),
    )


@route(router, OPS["products_create"])
async def products_create(
    body: ProductCreate, principal: CurrentPrincipal, response: Response
) -> ProductOut:
    """Create one product. The SKU is unique per brand (409 SKU_CONFLICT); an unknown attribute
    key is 422 UNKNOWN_FACT_KEY."""
    view = await products.create_product(
        principal,
        products.NewProduct(
            sku=body.sku,
            title=body.title,
            category=body.category,
            images=tuple(body.images),
            attributes=dict(body.attributes),
            style_number=body.style_number,
            brand_name=body.brand_name,
            gender=body.gender,
            product_type=body.product_type,
            mrp=None if body.mrp is None else Decimal(body.mrp),
            selling_price=None if body.selling_price is None else Decimal(body.selling_price),
            manufacturer=None if body.manufacturer is None else party_input(body.manufacturer),
            size_chart=None if body.size_chart is None else size_chart_dict(body.size_chart),
            id=body.id,
            image_uploads=tuple(
                CreateUpload(storage_key=u.storage_key, slot=u.slot, role=u.role)
                for u in body.image_uploads
            ),
            kept_photo_check=body.kept_photo_check,
            product_identifier=(
                None
                if body.product_identifier is None
                else (body.product_identifier.type, body.product_identifier.value)
            ),
            identifier_exemption=body.identifier_exemption,
            hsn_code=body.hsn_code,
            country_of_origin=body.country_of_origin,
            package_dims=_package_dims(body.package),
            package_weight_g=None if body.package is None else body.package.weight_g,
            item_dims=_package_dims(body.item),
            product_weight_g=None if body.item is None else body.item.weight_g,
        ),
    )
    response.headers["ETag"] = view.etag
    return _out(view)


def _package_dims(
    package: PackageIn | ItemSizeIn | None,
) -> tuple[Decimal, Decimal, Decimal] | None:
    """SI12: the create's three dimensions, or None when they are not all set (the wire model
    keeps them all set or all null)."""
    if package is None:
        return None
    dims = (package.length_cm, package.breadth_cm, package.height_cm)
    if dims[0] is None or dims[1] is None or dims[2] is None:
        return None
    return (dims[0], dims[1], dims[2])


@route(router, OPS["products_list"])
async def products_list(
    page: Annotated[PageParams, Depends()],
    principal: CurrentPrincipal,
    listing: Annotated[
        ListingBucketFilter | None,
        Query(
            description=(
                "Only products owning a listing in this Home bucket (`HomeSummaryOut.listings`, "
                "the same definition; with `marketplace`, a listing on that marketplace), so "
                "the list a Home count opens is filtered on the server. `any_live` is live or "
                "partly live."
            )
        ),
    ] = None,
    marketplace: Annotated[
        Marketplace | None,
        Query(description="Only products owning a listing on this marketplace."),
    ] = None,
    archived: Annotated[
        bool,
        Query(
            description=(
                "true: only the archived products (`POST /products/{product_id}/archive`). "
                "Default false: archived products are left out."
            )
        ),
    ] = False,
) -> ProductPage:
    """List the brand's products, newest first, optionally only those owning a listing in a
    Home bucket or on a marketplace. Archived products are left out unless `archived=true`."""
    views, has_more = await products.list_products(
        principal,
        limit=page.limit,
        after=page.after,
        listing=listing,
        marketplace=None if marketplace is None else Marketplace(marketplace).value,
        archived=archived,
    )
    last = views[-1] if views else None
    next_cursor = encode_cursor(last.created_at, last.id) if has_more and last else None
    return ProductPage(
        data=[_out(v) for v in views],
        page=PageInfo(next_cursor=next_cursor, has_more=has_more, limit=page.limit),
    )


@route(router, OPS["products_bulk"])
async def products_bulk(
    file: Annotated[
        UploadFile,
        File(
            description=(
                "The CSV or XLSX file (XLSX while the brand capability `listing_health_enabled` "
                "is on; multipart only, 10 MiB cap)."
            )
        ),
    ],
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
    column_map_id: Annotated[
        UUID | None,
        Form(
            description=(
                "SI14: a confirmed column map (`POST /imports/column-maps`); the file's header "
                "must be the map's. 422 IMPORT_FAILED (at `request`) when it is not a "
                "confirmed map of this brand."
            )
        ),
    ] = None,
    sheet: Annotated[
        str | None,
        Form(
            max_length=31,
            description=(
                "v2-2: the XLSX sheet to read (an exact name, hidden sheets included); the first "
                "visible sheet when absent. 422 IMPORT_FAILED (at `request`) for a name not in "
                "the workbook, or with a CSV file. Ignored while XLSX upload is off."
            ),
        ),
    ] = None,
) -> ImportAccepted:
    """Start a CSV or XLSX import: 202 with the import and its job. Bad rows are isolated, never
    failing the batch, and the import does not start generation. With `column_map_id` the
    seller's own header names are mapped by the confirmed map. An XLSX is stored as its sheet's
    CSV; one XLSX is read per brand at a time (429 RATE_LIMITED for a second)."""
    data = await file.read()
    try:
        result = await upload.accept_upload(
            principal, idempotency_key, request.url.path, file.filename, data, column_map_id, sheet
        )
    except ConflictError as exc:
        if exc.code is not ErrorCode.IDEMPOTENCY_KEY_REUSED:
            raise
        raise ApiError(409, exc.code) from None
    report = result.report
    if report is not None:
        raise ApiError(422, ErrorCode.IMPORT_FAILED, report=report)
    return ImportAccepted.model_validate(result.body)


@route(router, OPS["products_get"])
async def products_get(
    product_id: Annotated[UUID, PathParam()], principal: CurrentPrincipal, response: Response
) -> ProductOut:
    """Read one product with its `ETag` (send it back as `If-Match` on PATCH). Another brand's id
    is 404, never 403."""
    view = await products.get_product(principal, product_id)
    response.headers["ETag"] = view.etag
    return _out(view)


def _patch(body: ProductPatch) -> dict[str, Any]:
    """The fields the client sent (absent stays absent; `null` is kept), in service types."""
    out: dict[str, Any] = {}
    for name in body.model_fields_set:
        value = getattr(body, name)
        if value is None:
            out[name] = None
        elif name in ("mrp", "selling_price"):
            out[name] = Decimal(value)
        elif name == "manufacturer":
            out[name] = party_input(value)
        elif name == "size_chart":
            out[name] = size_chart_dict(value)
        elif name == "attributes":
            out[name] = dict(value)
        elif name == "confirm_attributes":
            out[name] = tuple(value)
        elif name == "product_identifier":
            out[name] = (value.type, value.value)
        elif name in ("package", "item"):  # SI12, item 15: only the keys sent (a merge patch)
            out[name] = {key: getattr(value, key) for key in value.model_fields_set}
        else:
            out[name] = value
    return out


@route(router, OPS["products_recategorize"])
async def products_recategorize(
    product_id: Annotated[UUID, PathParam()],
    body: RecategorizeIn,
    principal: CurrentPrincipal,
    response: Response,
) -> ProductOut:
    """Change the category of a product that already has listings. Its unpublished listings take
    the new category and are superseded until regenerated; a listing the marketplace has seen is
    never touched (409 INVALID_STATUS_TRANSITION). The same category is 200, nothing written."""
    view = await product_recategorize.recategorize_product(principal, product_id, body.category)
    response.headers["ETag"] = view.etag
    return _out(view)


@route(router, OPS["products_update"])
async def products_update(
    product_id: Annotated[UUID, PathParam()],
    body: ProductPatch,
    if_match: IfMatch,
    principal: CurrentPrincipal,
    response: Response,
) -> ProductOut:
    """Edit a product. `If-Match` is the `ETag` from GET (409 STALE_VERSION when stale); a body
    that changes nothing is 200 with the current `ETag`. `null` clears a field; `sku` is
    immutable."""
    view = await product_edit.update_product(principal, product_id, _patch(body), if_match)
    response.headers["ETag"] = view.etag
    return _out(view)
