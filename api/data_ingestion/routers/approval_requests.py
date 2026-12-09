import json
from dataclasses import dataclass
from datetime import UTC, datetime

import country_converter as coco
import pandas as pd
from fastapi import APIRouter, Depends, HTTPException, Query, Security, status
from fastapi_azure_auth.user import User
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from data_ingestion.db.primary import get_db as get_primary_db
from data_ingestion.db.trino import get_db
from data_ingestion.facility_profiles import (
    FacilityProfile,
    FacilityProfileError,
    get_facility_profile,
    get_facility_profiles,
)
from data_ingestion.internal.auth import azure_scheme
from data_ingestion.internal.school_registration import (
    handle_rejected_gigameter_registrations,
)
from data_ingestion.internal.storage import storage_client
from data_ingestion.models import (
    ApprovalRequest,
    User as DatabaseUser,
)
from data_ingestion.models.approval_requests import ApprovalRequestAuditLog
from data_ingestion.models.deletion_requests import DeletionRequest
from data_ingestion.models.file_upload import FileUpload
from data_ingestion.permissions.permissions import IsPrivileged
from data_ingestion.schemas.approval_requests import (
    ApprovalRequestInfo,
    CountryPendingListing,
    SubmitApprovalRequest,
    UploadListing,
)
from data_ingestion.schemas.core import PagedResponseSchema

router = APIRouter(
    prefix="/api/approval-requests",
    tags=["approval-requests"],
    dependencies=[Security(IsPrivileged())],
)

_CHANGE_INSERT = "INSERT"
_CHANGE_UPDATE = "UPDATE"
_CHANGE_DELETE = "DELETE"
_CHANGE_UNCHANGED = "UNCHANGED"
_STATUS_PENDING = "PENDING"
_STATUS_APPROVED = "APPROVED"
_STATUS_REJECTED = "REJECTED"


def _profile_by_approval_label(label: str) -> FacilityProfile | None:
    for profile in get_facility_profiles().values():
        if profile.approval_label == label:
            return profile
    return None


def _facility_display_name(
    *,
    approval_label: str | None,
    schema_key: str | None,
) -> str | None:
    """Human-readable facility for pending-upload listings."""
    profile = _profile_by_approval_label(approval_label) if approval_label else None
    if profile is None and schema_key:
        try:
            profile = get_facility_profile(schema_key)
        except FacilityProfileError:
            profile = None
    if profile is None:
        return None
    return profile.facility_type.replace("_", " ").strip().title() or None


@dataclass(frozen=True)
class _StagingTarget:
    """Where one country's pending changes for a dataset live.

    Facility geolocation stages every country into one shared table, so its queries
    must filter on ``country_code``; other datasets keep one table per country.
    """

    staging_table: str
    silver_table: str
    id_column: str
    approval_label: str
    approval_domain: str
    approval_dataset: str
    shared_country_code: str | None = None

    def scope(self, condition: str) -> str:
        """Prefix a SQL condition with the country filter for shared tables."""
        if self.shared_country_code is None:
            return condition
        country = self.shared_country_code.replace("'", "")
        return f"country_code = '{country}' AND {condition}"


def _facility_target(profile: FacilityProfile, country_code: str) -> _StagingTarget:
    return _StagingTarget(
        staging_table=profile.staging_table_full_name,
        silver_table=profile.silver_table_full_name,
        id_column=profile.identity.giga_id_column,
        approval_label=profile.approval_label,
        approval_domain=profile.approval_domain,
        approval_dataset="geolocation",
        shared_country_code=country_code.upper(),
    )


def _legacy_target(dataset: str, country_code: str) -> _StagingTarget:
    schema = dataset.lower().replace("school ", "")
    return _StagingTarget(
        staging_table=f"delta_lake.school_{schema}_staging.{country_code.lower()}",
        silver_table=f"delta_lake.school_{schema}_silver.{country_code.lower()}",
        id_column="school_id_giga",
        approval_label=f"School {schema.capitalize()}",
        approval_domain="school",
        approval_dataset=schema,
    )


def _target_for_approval_label(label: str, country_code: str) -> _StagingTarget:
    profile = _profile_by_approval_label(label)
    if profile is not None:
        return _facility_target(profile, country_code)
    return _legacy_target(label, country_code)


def _target_for_upload(
    file_upload: FileUpload | None, country_code: str
) -> _StagingTarget:
    """Resolve the staging target for an upload or (when absent) a deletion request.

    Geolocation uploads go through the facility pipeline; ``schema_key`` selects
    the ADLS facility profile. Deletion requests without an upload use schools
    only when a ``schools`` profile exists.
    """
    dataset = file_upload.dataset.lower() if file_upload else "geolocation"
    if dataset != "geolocation":
        return _legacy_target(dataset, country_code)
    schema_key = file_upload.schema_key if file_upload else "schools"
    if not schema_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="schema_key is required for geolocation approval targets",
        )
    try:
        profile = get_facility_profile(schema_key)
    except FacilityProfileError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    return _facility_target(profile, country_code)


def _in_clause(ids: list[str]) -> str:
    """Build a safe SQL IN clause string from a list of string IDs."""
    escaped = ", ".join(f"'{i.replace(chr(39), '')}'" for i in ids)
    return f"({escaped})"


def _tally_staging_rows(
    pending_uploads: dict,
    rows,
    dataset: str,
    is_merge_processing: bool,
) -> None:
    """Accumulate per-upload-id change counts from a staging table query result."""
    for row in rows:
        upload_id = row["upload_id"]
        entry = pending_uploads.setdefault(
            upload_id,
            {
                "dataset": dataset,
                "is_merge_processing": is_merge_processing,
                "rows_added": 0,
                "rows_updated": 0,
                "rows_deleted": 0,
                "rows_unchanged": 0,
            },
        )
        change_type = row["change_type"]
        if change_type == _CHANGE_INSERT:
            entry["rows_added"] += row["cnt"]
        elif change_type == _CHANGE_UPDATE:
            entry["rows_updated"] += row["cnt"]
        elif change_type == _CHANGE_DELETE:
            entry["rows_deleted"] += row["cnt"]
        elif change_type == _CHANGE_UNCHANGED:
            entry["rows_unchanged"] += row["cnt"]


def _build_row_record(
    row, schema_cols: list[str], silver_lookup: dict, id_column: str
) -> dict:
    """Build a single approval-table record, diffing UPDATE rows against silver."""
    change_type = row["change_type"]
    record: dict = {"_change_type": change_type}
    if change_type == _CHANGE_UPDATE:
        silver_row = silver_lookup.get(row[id_column], {})
        for col in schema_cols:
            new_val = row[col]
            old_val = silver_row.get(col)
            if old_val is not None and str(old_val) != str(new_val):
                record[col] = {"old": old_val, "update": new_val}
            else:
                record[col] = new_val
    else:
        for col in schema_cols:
            record[col] = row[col]
    return record


def _update_status_after_review(
    file_upload: FileUpload | None,
    deletion_request: DeletionRequest | None,
    approved_change_ids: list,
    rejected_change_ids: list,
) -> None:
    if file_upload:
        if approved_change_ids:
            file_upload.approval_status = _STATUS_APPROVED
        elif rejected_change_ids:
            file_upload.approval_status = _STATUS_REJECTED
    elif deletion_request:
        if approved_change_ids:
            deletion_request.status = _STATUS_APPROVED
        elif rejected_change_ids:
            deletion_request.status = _STATUS_REJECTED


async def _stage_approval_request(
    approval_request: ApprovalRequest | None,
    approved_change_ids: list,
    database_user: DatabaseUser | None,
    primary_db: AsyncSession,
    email: str,
) -> str | None:
    if not approval_request:
        return None
    approval_request.is_merge_processing = True
    if approved_change_ids and database_user:
        audit_log = ApprovalRequestAuditLog(
            approval_request_id=approval_request.id,
            approved_by_id=database_user.id,
            approved_by_email=email,
        )
        primary_db.add(audit_log)
        await primary_db.flush()
        return audit_log.id
    return None


def _write_approval_result(
    *,
    country_code: str,
    target: _StagingTarget,
    upload_id: str,
    approved_change_ids: list,
    rejected_change_ids: list,
    approval_request_log_id: str | None,
) -> str:
    # Write approval JSON to blob storage.
    # Dagster sensor watches this path and triggers the silver merge job.
    # Filename must follow the format expected by deconstruct_school_master_filename_components:
    # {COUNTRY_CODE}_{domain}-{dataset_type}_{timestamp}.json  (3 underscore-separated parts)
    timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    directory = f"{target.approval_domain}-{target.approval_dataset}"
    approval_filename = f"{country_code.upper()}_{directory}_{timestamp}.json"
    approval_path = f"staging/approved-row-ids/{directory}/{country_code.upper()}/{approval_filename}"
    approval_payload = json.dumps(
        {
            "upload_id": upload_id,
            "approved_change_ids": approved_change_ids,
            "rejected_change_ids": rejected_change_ids,
            "approval_request_log_id": approval_request_log_id,
        },
        indent=2,
    ).encode()
    storage_client.get_blob_client(approval_path).upload_blob(
        approval_payload, overwrite=True
    )
    return approval_path


async def reject_pending_upload_row(
    primary_db: AsyncSession,
    *,
    file_upload: FileUpload,
    country_code: str,
    row_id: str,
) -> dict:
    target = _target_for_upload(file_upload, country_code)
    approval_request = await primary_db.scalar(
        select(ApprovalRequest).where(
            (ApprovalRequest.country == country_code.upper())
            & (ApprovalRequest.dataset == target.approval_label)
        )
    )
    if approval_request and approval_request.is_merge_processing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A merge is already in progress for this dataset. Please wait for it to complete.",
        )

    if approval_request:
        approval_request.is_merge_processing = True

    rejected_change_ids = [f"{row_id}|{file_upload.id}|{_CHANGE_INSERT}"]
    _update_status_after_review(file_upload, None, [], rejected_change_ids)
    approval_path = _write_approval_result(
        country_code=country_code,
        target=target,
        upload_id=file_upload.id,
        approved_change_ids=[],
        rejected_change_ids=rejected_change_ids,
        approval_request_log_id=None,
    )

    await primary_db.commit()

    return {
        "approval_path": approval_path,
        "rejected_change_ids": rejected_change_ids,
    }


@router.get("", response_model=PagedResponseSchema[CountryPendingListing])
async def list_countries_with_pending_changes(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=50),
    primary_db: AsyncSession = Depends(get_primary_db),
    db: Session = Depends(get_db),
):
    """
    List countries that have uploads with PENDING rows in their staging tables.
    Returns one entry per country with aggregate change counts.
    """
    enabled_requests = (
        await primary_db.scalars(
            select(ApprovalRequest)
            .where(ApprovalRequest.enabled)
            .order_by(ApprovalRequest.country)
        )
    ).all()

    if not enabled_requests:
        return {"data": [], "page": page, "page_size": page_size, "total_count": 0}

    # Aggregate pending change counts per country across all datasets
    rows_by_country: dict[str, dict] = {}
    for ar in enabled_requests:
        target = _target_for_approval_label(ar.dataset, ar.country)
        pending_filter = target.scope(
            f"status = '{_STATUS_PENDING}' AND change_type != '{_CHANGE_UNCHANGED}'"
        )
        try:
            result = (
                db.execute(
                    text(
                        f"SELECT change_type, COUNT(*) AS cnt"  # nosec B608
                        f" FROM {target.staging_table}"
                        f" WHERE {pending_filter}"
                        " GROUP BY change_type"
                    )
                )
                .mappings()
                .all()
            )
        except Exception:
            continue

        if not result:
            continue

        upload_cnt = (
            db.execute(
                text(
                    f"SELECT COUNT(DISTINCT upload_id) FROM {target.staging_table}"  # nosec B608
                    f" WHERE {pending_filter}"
                )
            ).scalar()
            or 0
        )

        entry = rows_by_country.setdefault(
            ar.country,
            {
                "rows_added": 0,
                "rows_updated": 0,
                "rows_deleted": 0,
                "pending_uploads": 0,
            },
        )
        for row in result:
            if row["change_type"] == _CHANGE_INSERT:
                entry["rows_added"] += row["cnt"]
            elif row["change_type"] == _CHANGE_UPDATE:
                entry["rows_updated"] += row["cnt"]
            elif row["change_type"] == _CHANGE_DELETE:
                entry["rows_deleted"] += row["cnt"]
        entry["pending_uploads"] += upload_cnt

    total_count = len(rows_by_country)
    sorted_countries = sorted(rows_by_country.keys())
    page_countries = sorted_countries[(page - 1) * page_size : page * page_size]

    body = []
    for iso3 in page_countries:
        entry = rows_by_country[iso3]
        country_name = coco.convert(iso3, to="name_short")
        body.append(
            CountryPendingListing(
                country=country_name if country_name != "not found" else iso3,
                country_iso3=iso3,
                pending_uploads=entry["pending_uploads"],
                rows_added=entry["rows_added"],
                rows_updated=entry["rows_updated"],
                rows_deleted=entry["rows_deleted"],
            )
        )

    return {
        "data": body,
        "page": page,
        "page_size": page_size,
        "total_count": total_count,
    }


@router.get("/{country_code}", response_model=PagedResponseSchema[UploadListing])
async def list_uploads_for_country(
    country_code: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=50),
    primary_db: AsyncSession = Depends(get_primary_db),
    db: Session = Depends(get_db),
):
    """
    List all pending uploads for a given country across all enabled datasets.
    Each entry represents one upload_id.
    """
    enabled_requests = (
        await primary_db.scalars(
            select(ApprovalRequest).where(
                ApprovalRequest.enabled
                & (ApprovalRequest.country == country_code.upper())
            )
        )
    ).all()

    if not enabled_requests:
        return {"data": [], "page": page, "page_size": page_size, "total_count": 0}

    # Collect per-upload-id change counts across all datasets
    pending_uploads: dict[str, dict] = {}
    for approval_request in enabled_requests:
        target = _target_for_approval_label(approval_request.dataset, country_code)
        pending_filter = target.scope(f"status = '{_STATUS_PENDING}'")
        try:
            rows = (
                db.execute(
                    text(
                        f"SELECT upload_id, change_type, COUNT(*) AS cnt"  # nosec B608
                        f" FROM {target.staging_table}"
                        f" WHERE {pending_filter}"
                        " GROUP BY upload_id, change_type"
                    )
                )
                .mappings()
                .all()
            )
        except Exception:
            continue

        _tally_staging_rows(
            pending_uploads,
            rows,
            approval_request.dataset,
            approval_request.is_merge_processing,
        )

    total_count = len(pending_uploads)

    # Fetch FileUpload metadata for sorting and display
    upload_ids = list(pending_uploads.keys())
    file_uploads = (
        await primary_db.scalars(
            select(FileUpload).where(FileUpload.id.in_(upload_ids))
        )
    ).all()
    file_upload_map = {file_upload.id: file_upload for file_upload in file_uploads}

    # For upload_ids with no matching FileUpload, check DeletionRequests.
    # Use a targeted column select (not select(DeletionRequest)) so that new
    # model columns added before their migration don't break this endpoint.
    deletion_ids = [uid for uid in upload_ids if uid not in file_upload_map]
    deletion_map: dict = {}
    if deletion_ids:
        deletion_rows = (
            await primary_db.execute(
                select(
                    DeletionRequest.id,
                    DeletionRequest.requested_by_email,
                    DeletionRequest.requested_date,
                ).where(DeletionRequest.id.in_(deletion_ids))
            )
        ).all()
        deletion_map = {row.id: row for row in deletion_rows}

    def _sort_key(upload_id: str) -> datetime:
        if upload_id in file_upload_map:
            return file_upload_map[upload_id].created
        if upload_id in deletion_map:
            return deletion_map[upload_id].requested_date
        return datetime.min.replace(tzinfo=UTC)

    sorted_ids = sorted(upload_ids, key=_sort_key, reverse=True)
    page_ids = sorted_ids[(page - 1) * page_size : page * page_size]

    body = []
    for upload_id in page_ids:
        entry = pending_uploads[upload_id]
        file_upload = file_upload_map.get(upload_id)
        deletion_request = deletion_map.get(upload_id)
        # entry["dataset"] is the ApprovalRequest label (e.g. "School Geolocation")
        approval_label = entry.get("dataset")
        facility = _facility_display_name(
            approval_label=approval_label,
            schema_key=file_upload.schema_key if file_upload else None,
        )
        body.append(
            UploadListing(
                upload_id=upload_id,
                dataset=file_upload.dataset if file_upload else "geolocation deletion",
                facility=facility,
                uploaded_at=file_upload.created
                if file_upload
                else (
                    deletion_request.requested_date
                    if deletion_request
                    else datetime.now(UTC)
                ),
                uploader_email=file_upload.uploader_email
                if file_upload
                else (deletion_request.requested_by_email if deletion_request else ""),
                rows_added=entry["rows_added"],
                rows_updated=entry["rows_updated"],
                rows_deleted=entry["rows_deleted"],
                rows_unchanged=entry["rows_unchanged"],
                is_merge_processing=entry["is_merge_processing"],
            )
        )

    return {
        "data": body,
        "page": page,
        "page_size": page_size,
        "total_count": total_count,
    }


@router.get("/{country_code}/{upload_id}")
async def get_upload_rows(
    country_code: str,
    upload_id: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    primary_db: AsyncSession = Depends(get_primary_db),
    db: Session = Depends(get_db),
):
    """
    Paginated rows for a specific upload ready for review.

    - INSERT / DELETE rows: returned as plain column → value records.
    - UPDATE rows: changed cells returned as { "old": <silver_value>, "update": <pending_value> };
      unchanged cells returned as plain values.
    """
    file_upload = await primary_db.scalar(
        select(FileUpload).where(FileUpload.id == upload_id)
    )
    deletion_request = None
    if not file_upload:
        deletion_request = await primary_db.scalar(
            select(DeletionRequest).where(DeletionRequest.id == upload_id)
        )
        if not deletion_request:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found"
            )

    target = _target_for_upload(file_upload, country_code)
    id_column = target.id_column
    pending_filter = target.scope(
        f"upload_id = '{upload_id}'"
        f" AND status = '{_STATUS_PENDING}'"
        f" AND change_type != '{_CHANGE_UNCHANGED}'"
    )

    total_count = db.execute(
        text(
            f"SELECT COUNT(*) FROM {target.staging_table}"  # nosec B608
            f" WHERE {pending_filter}"
        )
    ).scalar()

    pending_rows = (
        db.execute(
            text(
                f"SELECT * FROM {target.staging_table}"  # nosec B608
                f" WHERE {pending_filter}"
                f" ORDER BY change_type, {id_column}"
                f" OFFSET {(page - 1) * page_size} ROWS FETCH NEXT {page_size} ROWS ONLY"
            )
        )
        .mappings()
        .all()
    )

    _info = (
        _build_info(file_upload, country_code)
        if file_upload
        else _build_info_from_deletion(deletion_request, country_code)
    )
    if not pending_rows:
        return {
            "info": _info,
            "total_count": 0,
            "data": [],
        }

    pending_df = pd.DataFrame(pending_rows)
    drop_cols = {"upload_id", "uploaded_columns", "status", "signature"}
    pending_df = pending_df.drop(
        columns=[c for c in drop_cols if c in pending_df.columns]
    )

    # Fetch silver rows for any UPDATE records to get before-state
    update_ids = pending_df.loc[
        pending_df["change_type"] == _CHANGE_UPDATE, id_column
    ].tolist()

    silver_lookup: dict[str, dict] = {}
    if update_ids:
        try:
            silver_rows = (
                db.execute(
                    text(
                        f"SELECT * FROM {target.silver_table} WHERE {target.scope(f'{id_column} IN {_in_clause(update_ids)}')}"  # nosec B608
                    )
                )
                .mappings()
                .all()
            )
            silver_lookup = {r[id_column]: dict(r) for r in silver_rows}
        except Exception:
            pass

    schema_cols = [col for col in pending_df.columns if col != "change_type"]
    records = [
        _build_row_record(row, schema_cols, silver_lookup, id_column)
        for _, row in pending_df.iterrows()
    ]

    return {
        "info": _info,
        "total_count": total_count,
        "data": records,
    }


def _resolve_change_ids(
    rows_input: list[str],
    target: _StagingTarget,
    upload_id: str,
    db: Session,
) -> list[str]:
    _all = ["__all__"]
    if rows_input == _all:
        return _all
    if not rows_input:
        return []
    id_column = target.id_column
    row_filter = target.scope(
        f"upload_id = '{upload_id}' AND {id_column} IN {_in_clause(rows_input)}"
    )
    rows = (
        db.execute(
            text(
                f"SELECT {id_column}, change_type FROM {target.staging_table} "  # nosec B608
                f"WHERE {row_filter}"
            )
        )
        .mappings()
        .all()
    )
    id_to_change_type = {r[id_column]: r["change_type"] for r in rows}
    return [
        f"{sid}|{upload_id}|{id_to_change_type[sid]}"
        for sid in rows_input
        if sid in id_to_change_type
    ]


@router.post("/{country_code}/{upload_id}/submit", status_code=status.HTTP_200_OK)
async def submit_upload_review(
    country_code: str,
    upload_id: str,
    body: SubmitApprovalRequest,
    user: User = Depends(azure_scheme),
    primary_db: AsyncSession = Depends(get_primary_db),
    db: Session = Depends(get_db),
):
    """
    Mark individual rows within an upload as APPROVED or REJECTED.

    Writes an approval JSON file to blob storage so the Dagster sensor can pick it up.
    The file contains change_ids (<id_column>|upload_id|change_type) for approved
    and rejected rows. Dagster then merges approved rows into the silver table via Spark.

    Special value '__all__' in a list applies that decision to all PENDING rows.
    """
    file_upload = await primary_db.scalar(
        select(FileUpload).where(FileUpload.id == upload_id)
    )
    deletion_request = None
    if not file_upload:
        deletion_request = await primary_db.scalar(
            select(DeletionRequest).where(DeletionRequest.id == upload_id)
        )
        if not deletion_request:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found"
            )

    target = _target_for_upload(file_upload, country_code)
    approval_request = await primary_db.scalar(
        select(ApprovalRequest).where(
            (ApprovalRequest.country == country_code.upper())
            & (ApprovalRequest.dataset == target.approval_label)
        )
    )
    if approval_request and approval_request.is_merge_processing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A merge is already in progress for this dataset. Please wait for it to complete.",
        )

    email = (user.claims.get("emails") or [None])[0]
    oid = user.claims.get("oid")
    if not email or not oid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing user claims"
        )

    database_user = await primary_db.scalar(
        select(DatabaseUser).where(DatabaseUser.email == email)
    )

    # Build change_ids for approved and rejected rows.
    # change_id format: <id_column>|upload_id|change_type (matches Dagster staging step)
    approved_change_ids = _resolve_change_ids(body.approved_rows, target, upload_id, db)
    rejected_change_ids = _resolve_change_ids(body.rejected_rows, target, upload_id, db)

    if rejected_change_ids and file_upload and file_upload.source == "gigameter":
        handle_rejected_gigameter_registrations(rejected_change_ids)

    _update_status_after_review(
        file_upload, deletion_request, approved_change_ids, rejected_change_ids
    )
    approval_request_log_id = await _stage_approval_request(
        approval_request, approved_change_ids, database_user, primary_db, email
    )

    _write_approval_result(
        country_code=country_code,
        target=target,
        upload_id=upload_id,
        approved_change_ids=approved_change_ids,
        rejected_change_ids=rejected_change_ids,
        approval_request_log_id=approval_request_log_id,
    )

    await primary_db.commit()


def _build_info(file_upload: FileUpload, country_code: str) -> ApprovalRequestInfo:
    return ApprovalRequestInfo(
        country=coco.convert(country_code.upper(), to="name_short"),
        country_iso3=country_code.upper(),
        dataset=file_upload.dataset,
        upload_id=file_upload.id,
        uploaded_at=file_upload.created,
        uploader_email=file_upload.uploader_email,
    )


def _build_info_from_deletion(
    deletion_request: DeletionRequest, country_code: str
) -> ApprovalRequestInfo:
    return ApprovalRequestInfo(
        country=coco.convert(country_code.upper(), to="name_short"),
        country_iso3=country_code.upper(),
        dataset="geolocation deletion",
        upload_id=deletion_request.id,
        uploaded_at=deletion_request.requested_date,
        uploader_email=deletion_request.requested_by_email,
    )
