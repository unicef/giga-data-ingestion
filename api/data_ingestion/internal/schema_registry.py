import csv
import io
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException, status
from pydantic import ValidationError
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from data_ingestion.models import (
    DatasetGroup,
    FileUpload,
    SchemaDataset,
    SchemaDatasetLink,
    SchemaProposal,
    SchemaProposalAuditLog,
    SchemaProposalTarget,
    SchemaVersion,
    SchemaVersionColumn,
)
from data_ingestion.schemas.schema_registry import (
    ColumnGroupUpdateResponse,
    DatasetImportError,
    DatasetImportResponse,
    DatasetVersion,
    LifecyclePreview,
    PrimaryKeyChoiceResponse,
    PrimaryKeyPreviewResponse,
    PromotionOwner,
    PromotionPreview,
    ProposalDiffField,
    RegistryColumn,
    ResolvedRegistryColumn,
    ResolvedSchemaResponse,
    SchemaImpactMember,
    SchemaImpactResponse,
    SchemaVersionReference,
)

# Sentinel column_name for schema placement proposals (group/role metadata).
PLACEMENT_COLUMN_NAME = "__placement__"

# Fields compared when diffing two column states (proposal before/after, or
# two versions). Keep in sync with RegistryColumn.
REGISTRY_COLUMN_FIELDS = [
    "name",
    "data_type",
    "is_nullable",
    "is_important",
    "is_system_generated",
    "source",
    "column_group",
    "description",
    "primary_key",
    "license",
    "units",
    "hint",
    "is_mandatory",
    "is_unique",
    "domain_values",
    "range_min",
    "range_max",
    "dynamic_max",
    "precision_min",
    "critical_for",
    "store_on_member_table",
]

# Settings a member schema may set for a column imported from core.
# A field left out of the adjustment keeps the core value.
ADJUSTABLE_COLUMN_FIELDS = [
    field for field in REGISTRY_COLUMN_FIELDS if field != "name"
]


# ---------------------------------------------------------------------------
# PostgreSQL schema snapshots
# ---------------------------------------------------------------------------


def _column_response(column: SchemaVersionColumn) -> RegistryColumn:
    values = {field: getattr(column, field) for field in REGISTRY_COLUMN_FIELDS}
    values["column_kind"] = getattr(column, "column_kind", None) or "owned"
    values["overridden_fields"] = list(getattr(column, "overridden_fields", None) or [])
    return RegistryColumn(**values)


def _is_override(column: RegistryColumn) -> bool:
    return column.column_kind == "override"


def apply_core_override(
    core: RegistryColumn, override: RegistryColumn | None
) -> tuple[RegistryColumn, list[str], str]:
    """Return the member's effective column, the fields it set, and the table-flag source."""
    values = core.model_dump()
    overridden = []
    store_origin = "core"
    if override is not None:
        for field in override.overridden_fields:
            if field not in values or field in {
                "name",
                "column_kind",
                "overridden_fields",
            }:
                continue
            values[field] = getattr(override, field)
            overridden.append(field)
            if field == "store_on_member_table":
                store_origin = "member"
    values["column_kind"] = "owned"
    values["overridden_fields"] = overridden
    if store_origin == "core":
        values["store_on_member_table"] = bool(core.store_on_member_table)
    return RegistryColumn(**values), overridden, store_origin


def _override_from_patch(
    core: RegistryColumn, column_name: str, patch: dict
) -> RegistryColumn | None:
    fields = [field for field in ADJUSTABLE_COLUMN_FIELDS if field in patch]
    if not fields:
        return None
    values = core.model_dump()
    for field in fields:
        values[field] = patch[field]
    values["name"] = column_name
    values["column_kind"] = "override"
    values["overridden_fields"] = fields
    return RegistryColumn(**values)


async def get_schema_version(
    db: AsyncSession,
    dataset: SchemaDataset,
    *,
    version: int | None = None,
) -> SchemaVersion | None:
    query = (
        select(SchemaVersion)
        .where(SchemaVersion.dataset_id == dataset.id)
        .options(selectinload(SchemaVersion.columns))
    )
    if version is None:
        if dataset.current_version_id is None:
            return None
        query = query.where(SchemaVersion.id == dataset.current_version_id)
    else:
        query = query.where(SchemaVersion.version == version)
    return await db.scalar(query)


async def get_registry_columns(
    db: AsyncSession,
    dataset_key: str,
    *,
    as_of_version: int | None = None,
) -> list[RegistryColumn]:
    dataset = await get_dataset_by_key(db, dataset_key, include_archived=True)
    schema_version = await get_schema_version(db, dataset, version=as_of_version)
    if schema_version is None:
        if as_of_version is not None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                detail=f"Schema version {as_of_version} not found",
            )
        return []
    return [
        column
        for column in (_column_response(column) for column in schema_version.columns)
        if not _is_override(column)
    ]


async def count_registry_columns(db: AsyncSession, dataset: SchemaDataset) -> int:
    if dataset.current_version_id is None:
        return 0
    return (
        await db.scalar(
            select(func.count())
            .select_from(SchemaVersionColumn)
            .where(SchemaVersionColumn.version_id == dataset.current_version_id)
        )
        or 0
    )


async def get_current_version_number(
    db: AsyncSession, dataset: SchemaDataset
) -> int | None:
    if dataset.current_version_id is None:
        return None
    return await db.scalar(
        select(SchemaVersion.version).where(
            SchemaVersion.id == dataset.current_version_id
        )
    )


async def get_registry_column(
    db: AsyncSession,
    dataset_key: str,
    column_name: str,
    *,
    as_of_version: int | None = None,
) -> RegistryColumn | None:
    for col in await get_registry_columns(db, dataset_key, as_of_version=as_of_version):
        if col.name == column_name:
            return col
    return None


async def list_dataset_versions_with_proposals(
    db: AsyncSession, dataset: SchemaDataset
) -> list[DatasetVersion]:
    versions = list(
        await db.scalars(
            select(SchemaVersion)
            .where(SchemaVersion.dataset_id == dataset.id)
            .order_by(SchemaVersion.version.desc())
        )
    )
    return [
        DatasetVersion(
            version=version.version,
            timestamp=version.created,
            operation=version.source,
            proposal_id=version.proposal_id,
            approved_by_email=version.created_by_email,
        )
        for version in versions
    ]


def diff_columns(
    before: RegistryColumn | None, after: RegistryColumn | None
) -> list[ProposalDiffField]:
    before_dict = before.model_dump() if before else {}
    after_dict = after.model_dump() if after else {}
    diffs = []
    for field in REGISTRY_COLUMN_FIELDS:
        b, a = before_dict.get(field), after_dict.get(field)
        if b != a:
            diffs.append(ProposalDiffField(field=field, before=b, after=a))
    return diffs


def diff_placement_states(
    before: dict[str, Any] | None, after: dict[str, Any] | None
) -> list[ProposalDiffField]:
    before_dict = before or {}
    after_dict = after or {}
    diffs: list[ProposalDiffField] = []
    for field in ("group_key", "group_name", "role"):
        b, a = before_dict.get(field), after_dict.get(field)
        if b != a:
            diffs.append(ProposalDiffField(field=field, before=b, after=a))
    return diffs


# ---------------------------------------------------------------------------
# Groups & datasets (Postgres governance metadata)
# ---------------------------------------------------------------------------


async def list_groups(
    db: AsyncSession, *, include_archived: bool = False
) -> list[DatasetGroup]:
    query = select(DatasetGroup)
    if not include_archived:
        query = query.where(DatasetGroup.archived_at.is_(None))
    return list(await db.scalars(query.order_by(DatasetGroup.name)))


async def get_group_by_key(
    db: AsyncSession, key: str, *, include_archived: bool = False
) -> DatasetGroup:
    query = select(DatasetGroup).where(DatasetGroup.key == key)
    if not include_archived:
        query = query.where(DatasetGroup.archived_at.is_(None))
    group = await db.scalar(query)
    if group is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Schema group not found")
    return group


async def get_group_detail(
    db: AsyncSession, key: str, *, include_archived: bool = False
) -> DatasetGroup:
    group = await get_group_by_key(db, key, include_archived=include_archived)
    dataset_query = select(SchemaDataset).where(SchemaDataset.group_id == group.id)
    if not include_archived:
        dataset_query = dataset_query.where(SchemaDataset.archived_at.is_(None))
    datasets = list(
        await db.scalars(dataset_query.order_by(SchemaDataset.role, SchemaDataset.name))
    )
    pending_counts = await _pending_proposal_counts_by_dataset(db)
    for dataset in datasets:
        dataset.column_count = await count_registry_columns(db, dataset)
        dataset.current_version_number = await get_current_version_number(db, dataset)
        dataset.pending_proposal_count = pending_counts.get(dataset.id, 0)
    group.core_schema = next(
        (dataset for dataset in datasets if dataset.role == "core"), None
    )
    group.member_schemas = [dataset for dataset in datasets if dataset.role == "member"]
    return group


async def create_group(
    db: AsyncSession, *, key: str, name: str, description: str | None
) -> DatasetGroup:
    if await db.scalar(select(DatasetGroup).where(DatasetGroup.key == key)):
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Group key already exists")
    group = DatasetGroup(key=key, name=name, description=description)
    db.add(group)
    await db.commit()
    await db.refresh(group)
    return group


async def _pending_proposal_count(db: AsyncSession, dataset_id: str) -> int:
    return (
        await db.scalar(
            select(func.count())
            .select_from(SchemaProposal)
            .where(
                SchemaProposal.status == "pending",
                SchemaProposal.dataset_id == dataset_id,
            )
        )
        or 0
    )


async def _pending_proposal_counts_by_dataset(db: AsyncSession) -> dict[str, int]:
    rows = await db.execute(
        select(SchemaProposal.dataset_id, func.count())
        .where(SchemaProposal.status == "pending")
        .group_by(SchemaProposal.dataset_id)
    )
    return dict(rows.all())


async def list_datasets(
    db: AsyncSession, *, include_archived: bool = False
) -> list[SchemaDataset]:
    query = select(SchemaDataset)
    if not include_archived:
        query = query.where(SchemaDataset.archived_at.is_(None))
    datasets = list(await db.scalars(query.order_by(SchemaDataset.key)))
    pending_counts = await _pending_proposal_counts_by_dataset(db)
    for dataset in datasets:
        dataset.column_count = await count_registry_columns(db, dataset)
        dataset.current_version_number = await get_current_version_number(db, dataset)
        dataset.pending_proposal_count = pending_counts.get(dataset.id, 0)
    return datasets


async def create_dataset(
    db: AsyncSession,
    *,
    key: str,
    name: str | None = None,
    description: str | None = None,
    group_id: str,
    role: str = "member",
) -> SchemaDataset:
    if await db.scalar(select(SchemaDataset).where(SchemaDataset.key == key)):
        raise HTTPException(
            status.HTTP_409_CONFLICT, detail="Dataset already registered"
        )
    await _validate_dataset_placement(db, group_id=group_id, role=role)
    dataset = SchemaDataset(
        key=key,
        name=name or key.replace("_", " ").title(),
        description=description,
        group_id=group_id,
        role=role,
    )
    db.add(dataset)
    await db.commit()
    await db.refresh(dataset)
    return dataset


async def create_dataset_from_csv(
    db: AsyncSession,
    *,
    key: str,
    name: str | None,
    description: str | None,
    group_id: str | None,
    role: str,
    csv_bytes: bytes,
    actor_id: str,
    actor_email: str,
) -> tuple[SchemaDataset, DatasetImportResponse]:
    if await db.scalar(select(SchemaDataset).where(SchemaDataset.key == key)):
        raise HTTPException(
            status.HTTP_409_CONFLICT, detail="Dataset already registered"
        )
    await _validate_dataset_placement(db, group_id=group_id, role=role)
    dataset = SchemaDataset(
        key=key,
        name=name or key.replace("_", " ").title(),
        description=description,
        group_id=group_id,
        role=role,
    )
    db.add(dataset)
    await db.flush()
    inherited_owners = await _get_import_column_owners(db, dataset)
    columns, result = parse_csv_import(csv_bytes, [], inherited_owners)
    if result.errors:
        await db.rollback()
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=[error.model_dump() for error in result.errors],
        )
    if not columns:
        await db.rollback()
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="The CSV must contain at least one schema column",
        )
    message, _published = await _publish_primary_key_snapshot(
        db,
        dataset,
        columns,
        source="csv_import",
        actor_id=actor_id,
        actor_email=actor_email,
        publish_dataset=True,
    )
    if message:
        await db.rollback()
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=[{"row": 0, "detail": message}],
        )
    await db.commit()
    await db.refresh(dataset)
    dataset.column_count = len(columns)
    dataset.current_version_number = 1
    dataset.pending_proposal_count = 0
    return dataset, result


async def get_dataset_by_key(
    db: AsyncSession, key: str, *, include_archived: bool = False
) -> SchemaDataset:
    query = select(SchemaDataset).where(SchemaDataset.key == key)
    if not include_archived:
        query = query.where(SchemaDataset.archived_at.is_(None))
    dataset = await db.scalar(query)
    if dataset is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Dataset not found")
    return dataset


async def get_dataset_detail(
    db: AsyncSession, key: str, *, include_archived: bool = False
) -> SchemaDataset:
    dataset = await get_dataset_by_key(db, key, include_archived=include_archived)
    dataset.column_count = await count_registry_columns(db, dataset)
    dataset.current_version_number = await get_current_version_number(db, dataset)
    dataset.pending_proposal_count = await _pending_proposal_count(db, dataset.id)
    return dataset


async def get_dataset_lifecycle_preview(db: AsyncSession, key: str) -> LifecyclePreview:
    dataset = await get_dataset_by_key(db, key, include_archived=True)
    version_count = (
        await db.scalar(
            select(func.count())
            .select_from(SchemaVersion)
            .where(SchemaVersion.dataset_id == dataset.id)
        )
        or 0
    )
    proposal_count = (
        await db.scalar(
            select(func.count())
            .select_from(SchemaProposal)
            .where(SchemaProposal.dataset_id == dataset.id)
        )
        or 0
    )
    target_count = (
        await db.scalar(
            select(func.count())
            .select_from(SchemaProposalTarget)
            .where(SchemaProposalTarget.dataset_id == dataset.id)
        )
        or 0
    )
    pending_count = await _pending_proposal_count(db, dataset.id)
    target_pending_count = (
        await db.scalar(
            select(func.count())
            .select_from(SchemaProposalTarget)
            .join(
                SchemaProposal,
                SchemaProposalTarget.proposal_id == SchemaProposal.id,
            )
            .where(
                SchemaProposalTarget.dataset_id == dataset.id,
                SchemaProposal.status == "pending",
            )
        )
        or 0
    )
    pending_count += target_pending_count
    link_count = (
        await db.scalar(
            select(func.count())
            .select_from(SchemaDatasetLink)
            .where(
                or_(
                    SchemaDatasetLink.dataset_id == dataset.id,
                    SchemaDatasetLink.linked_dataset_id == dataset.id,
                )
            )
        )
        or 0
    )
    upload_count = (
        await db.scalar(
            select(func.count())
            .select_from(FileUpload)
            .where(
                or_(
                    FileUpload.schema_key == dataset.key,
                    FileUpload.core_schema_key == dataset.key,
                )
            )
        )
        or 0
    )
    active_member_count = 0
    if dataset.role == "core" and dataset.group_id is not None:
        active_member_count = (
            await db.scalar(
                select(func.count())
                .select_from(SchemaDataset)
                .where(
                    SchemaDataset.group_id == dataset.group_id,
                    SchemaDataset.role == "member",
                    SchemaDataset.archived_at.is_(None),
                )
            )
            or 0
        )

    blockers = []
    if pending_count:
        blockers.append("Resolve pending proposals before archiving this schema.")
    if active_member_count:
        blockers.append("Archive or move all active member schemas first.")
    can_delete = not any(
        (
            version_count,
            proposal_count + target_count,
            link_count,
            upload_count,
            active_member_count,
        )
    )
    return LifecyclePreview(
        can_archive=dataset.archived_at is None and not blockers,
        can_restore=dataset.archived_at is not None,
        can_delete=can_delete,
        version_count=version_count,
        proposal_count=proposal_count + target_count,
        pending_proposal_count=pending_count,
        link_count=link_count,
        upload_count=upload_count,
        active_schema_count=active_member_count,
        blockers=blockers,
    )


async def archive_dataset(
    db: AsyncSession,
    key: str,
    *,
    actor_id: str,
    actor_email: str,
    reason: str | None,
) -> SchemaDataset:
    dataset = await get_dataset_by_key(db, key, include_archived=True)
    if dataset.archived_at is not None:
        return dataset
    preview = await get_dataset_lifecycle_preview(db, key)
    if not preview.can_archive:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=preview.blockers)
    dataset.archived_at = datetime.now(UTC)
    dataset.archived_by_id = actor_id
    dataset.archived_by_email = actor_email
    dataset.archive_reason = reason
    await db.commit()
    await db.refresh(dataset)
    return dataset


async def restore_dataset(db: AsyncSession, key: str) -> SchemaDataset:
    dataset = await get_dataset_by_key(db, key, include_archived=True)
    if dataset.archived_at is None:
        return dataset
    if dataset.group_id is not None:
        group = await db.get(DatasetGroup, dataset.group_id)
        if group is None or group.archived_at is not None:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail="Restore the schema group before restoring this schema.",
            )
    await _validate_dataset_placement(
        db,
        group_id=dataset.group_id,
        role=dataset.role,
        exclude_dataset_id=dataset.id,
    )
    await _validate_placement_columns(
        db,
        dataset=dataset,
        group_id=dataset.group_id,
        role=dataset.role,
        exclude_dataset_id=dataset.id,
    )
    dataset.archived_at = None
    dataset.archived_by_id = None
    dataset.archived_by_email = None
    dataset.archive_reason = None
    await db.commit()
    await db.refresh(dataset)
    return dataset


async def delete_draft_dataset(db: AsyncSession, key: str) -> None:
    dataset = await get_dataset_by_key(db, key, include_archived=True)
    preview = await get_dataset_lifecycle_preview(db, key)
    if not preview.can_delete:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="Only unpublished, unreferenced draft schemas can be deleted.",
        )
    await db.delete(dataset)
    await db.commit()


async def get_group_lifecycle_preview(db: AsyncSession, key: str) -> LifecyclePreview:
    group = await get_group_by_key(db, key, include_archived=True)
    active_count = (
        await db.scalar(
            select(func.count())
            .select_from(SchemaDataset)
            .where(
                SchemaDataset.group_id == group.id,
                SchemaDataset.archived_at.is_(None),
            )
        )
        or 0
    )
    archived_count = (
        await db.scalar(
            select(func.count())
            .select_from(SchemaDataset)
            .where(
                SchemaDataset.group_id == group.id,
                SchemaDataset.archived_at.is_not(None),
            )
        )
        or 0
    )
    blockers = (
        ["Archive or move all active schemas before archiving this group."]
        if active_count
        else []
    )
    return LifecyclePreview(
        can_archive=group.archived_at is None and active_count == 0,
        can_restore=group.archived_at is not None,
        can_delete=active_count == 0 and archived_count == 0,
        active_schema_count=active_count,
        archived_schema_count=archived_count,
        blockers=blockers,
    )


async def archive_group(
    db: AsyncSession,
    key: str,
    *,
    actor_id: str,
    actor_email: str,
    reason: str | None,
) -> DatasetGroup:
    group = await get_group_by_key(db, key, include_archived=True)
    if group.archived_at is not None:
        return group
    preview = await get_group_lifecycle_preview(db, key)
    if not preview.can_archive:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=preview.blockers)
    group.archived_at = datetime.now(UTC)
    group.archived_by_id = actor_id
    group.archived_by_email = actor_email
    group.archive_reason = reason
    await db.commit()
    await db.refresh(group)
    return group


async def restore_group(db: AsyncSession, key: str) -> DatasetGroup:
    group = await get_group_by_key(db, key, include_archived=True)
    group.archived_at = None
    group.archived_by_id = None
    group.archived_by_email = None
    group.archive_reason = None
    await db.commit()
    await db.refresh(group)
    return group


async def delete_draft_group(db: AsyncSession, key: str) -> None:
    group = await get_group_by_key(db, key, include_archived=True)
    preview = await get_group_lifecycle_preview(db, key)
    if not preview.can_delete:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="Only empty schema groups can be deleted.",
        )
    await db.delete(group)
    await db.commit()


async def move_dataset(
    db: AsyncSession,
    key: str,
    group_id: str,
    role: str | None = None,
) -> SchemaDataset:
    dataset = await get_dataset_by_key(db, key)
    next_role = role or dataset.role
    await _validate_dataset_placement(
        db,
        group_id=group_id,
        role=next_role,
        exclude_dataset_id=dataset.id,
    )
    await _validate_placement_columns(
        db,
        dataset=dataset,
        group_id=group_id,
        role=next_role,
        exclude_dataset_id=dataset.id,
    )
    dataset.group_id = group_id
    dataset.role = next_role
    await db.commit()
    await db.refresh(dataset)
    return dataset


async def _validate_dataset_placement(
    db: AsyncSession,
    *,
    group_id: str | None,
    role: str,
    exclude_dataset_id: str | None = None,
) -> None:
    if role not in {"core", "member"}:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Invalid schema role")
    if not group_id:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="A schema must belong to a schema group",
        )
    group = await db.get(DatasetGroup, group_id)
    if group is None or group.archived_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Schema group not found")
    if role != "core":
        return
    query = select(SchemaDataset).where(
        SchemaDataset.group_id == group_id,
        SchemaDataset.role == "core",
        SchemaDataset.archived_at.is_(None),
    )
    if exclude_dataset_id is not None:
        query = query.where(SchemaDataset.id != exclude_dataset_id)
    if await db.scalar(query):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="This schema group already has a core schema",
        )


async def _validate_placement_columns(
    db: AsyncSession,
    *,
    dataset: SchemaDataset,
    group_id: str | None,
    role: str,
    exclude_dataset_id: str | None = None,
) -> None:
    if group_id is None:
        return

    candidate_columns = await get_registry_columns(db, dataset.key)
    if role == "member":
        query = select(SchemaDataset).where(
            SchemaDataset.group_id == group_id,
            SchemaDataset.role == "core",
            SchemaDataset.archived_at.is_(None),
        )
        if exclude_dataset_id is not None:
            query = query.where(SchemaDataset.id != exclude_dataset_id)
        core = await db.scalar(query)
        if core is None:
            return
        duplicates = _duplicate_column_names(
            await get_registry_columns(db, core.key), candidate_columns
        )
        if duplicates:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=(
                    f"Schema duplicates columns owned by core {core.key}: "
                    + ", ".join(duplicates)
                ),
            )
        return

    query = select(SchemaDataset).where(
        SchemaDataset.group_id == group_id,
        SchemaDataset.role == "member",
        SchemaDataset.archived_at.is_(None),
    )
    if exclude_dataset_id is not None:
        query = query.where(SchemaDataset.id != exclude_dataset_id)
    members = list(await db.scalars(query))
    conflicts: dict[str, list[str]] = {}
    for member in members:
        duplicates = _duplicate_column_names(
            candidate_columns, await get_registry_columns(db, member.key)
        )
        if duplicates:
            conflicts[member.key] = duplicates
    if conflicts:
        details = "; ".join(
            f"{member_key}: {', '.join(column_names)}"
            for member_key, column_names in sorted(conflicts.items())
        )
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=f"Core schema conflicts with member columns ({details})",
        )


async def get_group_core(
    db: AsyncSession, dataset: SchemaDataset
) -> SchemaDataset | None:
    if dataset.group_id is None:
        return None
    return await db.scalar(
        select(SchemaDataset).where(
            SchemaDataset.group_id == dataset.group_id,
            SchemaDataset.role == "core",
            SchemaDataset.archived_at.is_(None),
        )
    )


def _duplicate_column_names(
    core_columns: list[RegistryColumn], member_columns: list[RegistryColumn]
) -> list[str]:
    core_names = {column.name for column in core_columns}
    return sorted(core_names.intersection(column.name for column in member_columns))


async def get_resolved_schema(
    db: AsyncSession,
    dataset_key: str,
    *,
    member_version: int | None = None,
    core_version: int | None = None,
) -> ResolvedSchemaResponse:
    dataset = await get_dataset_by_key(db, dataset_key)
    if dataset.group_id is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="Schema must belong to a group before it can be resolved",
        )
    group = await db.get(DatasetGroup, dataset.group_id)
    member_schema_version = await get_schema_version(
        db, dataset, version=member_version
    )
    if member_version is not None and member_schema_version is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail=f"Schema version {member_version} not found for {dataset.key}",
        )
    member_rows = (
        [_column_response(column) for column in member_schema_version.columns]
        if member_schema_version
        else []
    )
    member_columns = [column for column in member_rows if not _is_override(column)]
    overrides = {column.name: column for column in member_rows if _is_override(column)}
    core = await get_group_core(db, dataset)

    # A core schema is governed like any other schema, but cannot be applied by
    # itself. This endpoint is therefore for member schemas only.
    if dataset.role == "core":
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Core schemas cannot be resolved independently",
        )

    core_columns: list[RegistryColumn] = []
    core_schema_version: SchemaVersion | None = None
    if core is None and core_version is not None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="A core version was requested but this group has no core schema",
        )
    if core is not None:
        core_schema_version = await get_schema_version(db, core, version=core_version)
        if core_version is not None and core_schema_version is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                detail=f"Schema version {core_version} not found for {core.key}",
            )
        core_columns = (
            [_column_response(column) for column in core_schema_version.columns]
            if core_schema_version
            else []
        )
        duplicates = _duplicate_column_names(core_columns, member_columns)
        if duplicates:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=(
                    "Member schema duplicates core-owned column(s): "
                    + ", ".join(duplicates)
                ),
            )

    columns = []
    for column in core_columns:
        effective, _overridden, store_origin = apply_core_override(
            column, overrides.get(column.name)
        )
        columns.append(
            ResolvedRegistryColumn(
                **effective.model_dump(),
                origin="core",
                owner_schema_key=core.key,
                read_only=False,
                store_on_member_table_origin=store_origin,
                core_values=column,
            )
        )
    columns.extend(
        ResolvedRegistryColumn(
            **{
                **column.model_dump(),
                "store_on_member_table": True,
                "origin": "member",
                "owner_schema_key": dataset.key,
                "read_only": False,
                "store_on_member_table_origin": "member",
            }
        )
        for column in member_columns
    )
    return ResolvedSchemaResponse(
        schema=SchemaVersionReference(
            key=dataset.key,
            version=member_schema_version.version if member_schema_version else None,
        ),
        group=group,
        core_schema=(
            SchemaVersionReference(
                key=core.key,
                version=core_schema_version.version if core_schema_version else None,
            )
            if core is not None
            else None
        ),
        columns=columns,
    )


async def get_core_impact(db: AsyncSession, dataset_key: str) -> SchemaImpactResponse:
    core = await get_dataset_by_key(db, dataset_key)
    if core.role != "core":
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Impact is only available for core schemas",
        )
    core_columns = await get_registry_columns(db, core.key)
    core_schema_version = await get_schema_version(db, core)
    core_version = core_schema_version.version if core_schema_version else None
    members = list(
        await db.scalars(
            select(SchemaDataset)
            .where(
                SchemaDataset.group_id == core.group_id,
                SchemaDataset.role == "member",
                SchemaDataset.archived_at.is_(None),
            )
            .order_by(SchemaDataset.name)
        )
    )
    affected_members = []
    for member in members:
        member_columns = await get_registry_columns(db, member.key)
        member_schema_version = await get_schema_version(db, member)
        duplicates = _duplicate_column_names(core_columns, member_columns)
        if duplicates:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=(
                    f"{member.key} duplicates core-owned column(s): "
                    + ", ".join(duplicates)
                ),
            )
        affected_members.append(
            SchemaImpactMember(
                key=member.key,
                name=member.name,
                member_version=(
                    member_schema_version.version if member_schema_version else None
                ),
                current_core_version=core_version,
                resolved_column_count=len(core_columns) + len(member_columns),
            )
        )
    return SchemaImpactResponse(
        core_schema_key=core.key,
        core_version=core_version,
        affected_members=affected_members,
    )


async def list_links(db: AsyncSession, dataset_key: str) -> list[SchemaDatasetLink]:
    dataset = await get_dataset_by_key(db, dataset_key)
    return list(
        await db.scalars(
            select(SchemaDatasetLink).where(SchemaDatasetLink.dataset_id == dataset.id)
        )
    )


async def create_link(
    db: AsyncSession, dataset_key: str, linked_dataset_key: str
) -> SchemaDatasetLink:
    dataset = await get_dataset_by_key(db, dataset_key)
    linked = await get_dataset_by_key(db, linked_dataset_key)
    if dataset.id == linked.id:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, detail="Cannot link a dataset to itself"
        )

    # Links are symmetric — create both directions so either dataset's link
    # list shows the other.
    link = await db.scalar(
        select(SchemaDatasetLink).where(
            SchemaDatasetLink.dataset_id == dataset.id,
            SchemaDatasetLink.linked_dataset_id == linked.id,
        )
    )
    if link is None:
        link = SchemaDatasetLink(dataset_id=dataset.id, linked_dataset_id=linked.id)
        db.add(link)

    reverse = await db.scalar(
        select(SchemaDatasetLink).where(
            SchemaDatasetLink.dataset_id == linked.id,
            SchemaDatasetLink.linked_dataset_id == dataset.id,
        )
    )
    if reverse is None:
        db.add(SchemaDatasetLink(dataset_id=linked.id, linked_dataset_id=dataset.id))

    await db.commit()
    await db.refresh(link)
    return link


async def delete_link(
    db: AsyncSession, dataset_key: str, linked_dataset_key: str
) -> None:
    dataset = await get_dataset_by_key(db, dataset_key)
    linked = await get_dataset_by_key(db, linked_dataset_key)
    link = await db.scalar(
        select(SchemaDatasetLink).where(
            SchemaDatasetLink.dataset_id == dataset.id,
            SchemaDatasetLink.linked_dataset_id == linked.id,
        )
    )
    if link is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Link not found")
    await db.delete(link)

    reverse = await db.scalar(
        select(SchemaDatasetLink).where(
            SchemaDatasetLink.dataset_id == linked.id,
            SchemaDatasetLink.linked_dataset_id == dataset.id,
        )
    )
    if reverse is not None:
        await db.delete(reverse)

    await db.commit()


# ---------------------------------------------------------------------------
# Proposals & approval
# ---------------------------------------------------------------------------


async def _placement_state(db: AsyncSession, dataset: SchemaDataset) -> dict[str, Any]:
    group = (
        await db.get(DatasetGroup, dataset.group_id)
        if dataset.group_id is not None
        else None
    )
    return {
        "group_id": dataset.group_id,
        "group_key": group.key if group else None,
        "group_name": group.name if group else None,
        "role": dataset.role,
    }


async def create_placement_proposal(
    db: AsyncSession,
    *,
    dataset: SchemaDataset,
    after_state: dict[str, Any] | None,
    proposed_by_id: str,
    proposed_by_email: str,
) -> SchemaProposal:
    if not after_state or "role" not in after_state:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Placement proposals require after_state.role",
        )
    next_group_id = after_state.get("group_id") or None
    next_role = after_state["role"]
    if not next_group_id:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="A schema must belong to a schema group",
        )

    await _validate_dataset_placement(
        db,
        group_id=next_group_id,
        role=next_role,
        exclude_dataset_id=dataset.id,
    )
    await _validate_placement_columns(
        db,
        dataset=dataset,
        group_id=next_group_id,
        role=next_role,
        exclude_dataset_id=dataset.id,
    )

    before = await _placement_state(db, dataset)
    if before["group_id"] == next_group_id and before["role"] == next_role:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Placement is unchanged",
        )

    existing_pending = await db.scalar(
        select(SchemaProposal).where(
            SchemaProposal.dataset_id == dataset.id,
            SchemaProposal.proposal_type == "placement",
            SchemaProposal.status == "pending",
        )
    )
    if existing_pending is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="A pending placement proposal already exists for this schema",
        )

    next_group = await db.get(DatasetGroup, next_group_id)
    if next_group is None or next_group.archived_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Schema group not found")

    after = {
        "group_id": next_group_id,
        "group_key": next_group.key,
        "group_name": next_group.name,
        "role": next_role,
    }

    proposal = SchemaProposal(
        dataset_id=dataset.id,
        column_name=PLACEMENT_COLUMN_NAME,
        proposal_type="placement",
        before_state=before,
        after_state=after,
        proposed_by_id=proposed_by_id,
        proposed_by_email=proposed_by_email,
    )
    db.add(proposal)
    await db.flush()
    db.add(
        SchemaProposalAuditLog(
            proposal_id=proposal.id,
            action="proposed",
            actor_id=proposed_by_id,
            actor_email=proposed_by_email,
        )
    )
    await db.commit()
    await db.refresh(proposal)
    return proposal


async def create_proposal(  # noqa: C901
    db: AsyncSession,
    *,
    dataset_key: str,
    column_name: str | None,
    proposal_type: str,
    after_state: dict | None,
    proposed_by_id: str,
    proposed_by_email: str,
    replacements: dict[str, str] | None = None,
) -> SchemaProposal:
    dataset = await get_dataset_by_key(db, dataset_key)
    if proposal_type == "promote":
        if not column_name:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail="column_name is required for promote proposals",
            )
        return await create_promotion_proposal(
            db,
            dataset=dataset,
            column_name=column_name,
            proposed_by_id=proposed_by_id,
            proposed_by_email=proposed_by_email,
        )
    if proposal_type == "adjust":
        if not column_name:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail="column_name is required for adjust proposals",
            )
        return await create_adjustment_proposal(
            db,
            dataset=dataset,
            column_name=column_name,
            after_state=after_state,
            proposed_by_id=proposed_by_id,
            proposed_by_email=proposed_by_email,
        )
    if proposal_type == "placement":
        return await create_placement_proposal(
            db,
            dataset=dataset,
            after_state=after_state,
            proposed_by_id=proposed_by_id,
            proposed_by_email=proposed_by_email,
        )
    if not column_name:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="column_name is required for this proposal type",
        )
    await _validate_column_ownership(
        db,
        dataset=dataset,
        column_name=column_name,
        proposal_type=proposal_type,
    )

    existing_pending = await db.scalar(
        select(SchemaProposal).where(
            SchemaProposal.dataset_id == dataset.id,
            SchemaProposal.column_name == column_name,
            SchemaProposal.status == "pending",
        )
    )
    if existing_pending is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="A pending proposal already exists for this column",
        )

    before = await get_registry_column(db, dataset_key, column_name)
    if proposal_type == "add" and before is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Column already exists")
    if proposal_type in ("edit", "delete") and before is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Column not found")

    if after_state is not None:
        unknown_fields = set(after_state) - set(REGISTRY_COLUMN_FIELDS)
        if unknown_fields:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail=f"Unknown column field(s): {', '.join(sorted(unknown_fields))}",
            )
    try:
        if proposal_type == "add":
            RegistryColumn(name=column_name, **(after_state or {}))
        elif proposal_type == "edit" and before is not None:
            updated_state = before.model_dump()
            updated_state.update(after_state or {})
            updated_state["name"] = column_name
            RegistryColumn(**updated_state)
    except ValidationError as err:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=err.errors(),
        ) from err

    chosen_keys = replacements or {}
    core_key, columns_by_key, datasets_by_key = await _load_primary_key_scope(
        db, dataset
    )
    plan = plan_primary_key_change(
        dataset_key=dataset.key,
        core_key=core_key,
        columns_by_key=columns_by_key,
        proposal_type=proposal_type,
        column_name=column_name,
        after_state=after_state,
        replacements=chosen_keys,
    )
    if not plan.valid:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail=plan.message or "This change does not leave one primary key",
        )

    proposal = SchemaProposal(
        dataset_id=dataset.id,
        column_name=column_name,
        proposal_type=proposal_type,
        before_state=before.model_dump() if before else None,
        after_state=after_state if proposal_type != "delete" else None,
        proposed_by_id=proposed_by_id,
        proposed_by_email=proposed_by_email,
    )
    db.add(proposal)
    await db.flush()
    if chosen_keys:
        targets = []
        for key, column in chosen_keys.items():
            targets.append(
                SchemaProposalTarget(
                    proposal_id=proposal.id,
                    dataset_id=datasets_by_key[key].id,
                    operation="set_primary_key",
                    expected_version=await get_current_version_number(
                        db, datasets_by_key[key]
                    ),
                    after_state={"name": column},
                )
            )
        db.add_all(targets)
    db.add(
        SchemaProposalAuditLog(
            proposal_id=proposal.id,
            action="proposed",
            actor_id=proposed_by_id,
            actor_email=proposed_by_email,
        )
    )
    await db.commit()
    await db.refresh(proposal)
    return proposal


async def _current_override(
    db: AsyncSession, dataset: SchemaDataset, column_name: str
) -> RegistryColumn | None:
    version = await get_schema_version(db, dataset)
    if version is None:
        return None
    for column in version.columns:
        if (
            column.name == column_name
            and getattr(column, "column_kind", "owned") == "override"
        ):
            return _column_response(column)
    return None


async def create_adjustment_proposal(
    db: AsyncSession,
    *,
    dataset: SchemaDataset,
    column_name: str,
    after_state: dict | None,
    proposed_by_id: str,
    proposed_by_email: str,
) -> SchemaProposal:
    """Save a member schema's own settings for one imported core column."""
    if dataset.role != "member" or dataset.group_id is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Only a member schema can adjust an imported column",
        )
    core = await get_group_core(db, dataset)
    if core is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="This schema group has no core schema",
        )
    core_column = await get_registry_column(db, core.key, column_name)
    if core_column is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail="Column is not on the core schema",
        )
    patch = dict(after_state or {})
    unknown = set(patch) - set(ADJUSTABLE_COLUMN_FIELDS)
    if unknown:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown column field(s): {', '.join(sorted(unknown))}",
        )
    existing_pending = await db.scalar(
        select(SchemaProposal).where(
            SchemaProposal.dataset_id == dataset.id,
            SchemaProposal.column_name == column_name,
            SchemaProposal.status == "pending",
        )
    )
    if existing_pending is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="A pending proposal already exists for this column",
        )
    try:
        override = _override_from_patch(core_column, column_name, patch)
        effective, _fields, _origin = apply_core_override(core_column, override)
        current = await _current_override(db, dataset, column_name)
        before, _fields, _origin = apply_core_override(core_column, current)
    except ValidationError as err:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=err.errors(),
        ) from err

    proposal = SchemaProposal(
        dataset_id=dataset.id,
        column_name=column_name,
        proposal_type="adjust",
        before_state=before.model_dump(),
        after_state=effective.model_dump(),
        proposed_by_id=proposed_by_id,
        proposed_by_email=proposed_by_email,
    )
    db.add(proposal)
    await db.flush()
    db.add(
        SchemaProposalAuditLog(
            proposal_id=proposal.id,
            action="proposed",
            actor_id=proposed_by_id,
            actor_email=proposed_by_email,
        )
    )
    await db.commit()
    await db.refresh(proposal)
    return proposal


async def approve_adjustment_proposal(
    db: AsyncSession,
    proposal: SchemaProposal,
    *,
    actor_id: str,
    actor_email: str,
) -> SchemaProposal:
    dataset = await db.get(SchemaDataset, proposal.dataset_id)
    if dataset is None or dataset.archived_at is not None or dataset.role != "member":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="Only an active member schema can adjust an imported column",
        )
    try:
        core = await get_group_core(db, dataset)
        if core is None:
            raise ValueError("This schema group has no core schema")
        core_column = await get_registry_column(db, core.key, proposal.column_name)
        if core_column is None:
            raise ValueError("Column is no longer on the core schema")
        after = RegistryColumn(**(proposal.after_state or {}))
        fields = [
            field
            for field in after.overridden_fields
            if field in ADJUSTABLE_COLUMN_FIELDS
        ]
        owned = await get_registry_columns(db, dataset.key)
        columns = list(owned)
        if fields:
            columns.append(
                after.model_copy(
                    update={"column_kind": "override", "overridden_fields": fields}
                )
            )
        version = await publish_schema_version(
            db,
            dataset,
            columns,
            source="proposal",
            actor_id=actor_id,
            actor_email=actor_email,
            proposal_id=proposal.id,
            drop_override_names=set() if fields else {proposal.column_name},
        )
    except Exception as err:  # noqa: BLE001
        await db.rollback()
        proposal = await get_proposal(db, proposal.id)
        proposal.status = "apply_failed"
        proposal.apply_error = str(err)
        db.add(
            SchemaProposalAuditLog(
                proposal_id=proposal.id,
                action="apply_failed",
                actor_id=actor_id,
                actor_email=actor_email,
            )
        )
        await db.commit()
        await db.refresh(proposal)
        return proposal

    proposal.status = "approved"
    proposal.schema_version = version.version
    db.add_all(
        [
            SchemaProposalAuditLog(
                proposal_id=proposal.id,
                action="approved",
                actor_id=actor_id,
                actor_email=actor_email,
            ),
            SchemaProposalAuditLog(
                proposal_id=proposal.id,
                action="applied",
                actor_id=actor_id,
                actor_email=actor_email,
            ),
        ]
    )
    await db.commit()
    await db.refresh(proposal)
    return proposal


async def get_promotion_preview(  # noqa: C901
    db: AsyncSession,
    dataset_key: str,
    column_name: str,
    *,
    exclude_proposal_id: str | None = None,
) -> PromotionPreview:
    source = await get_dataset_by_key(db, dataset_key)
    if source.role != "member" or source.group_id is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Only member-owned columns can be promoted to core.",
        )
    source_column = await get_registry_column(db, source.key, column_name)
    if source_column is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail="Member-owned column not found.",
        )
    core = await get_group_core(db, source)
    blockers: list[str] = []
    if core is None:
        blockers.append("This schema group does not have an active core schema.")
    elif await get_registry_column(db, core.key, column_name) is not None:
        blockers.append(f"Column is already owned by core schema {core.key}.")

    members = list(
        await db.scalars(
            select(SchemaDataset)
            .where(
                SchemaDataset.group_id == source.group_id,
                SchemaDataset.role == "member",
                SchemaDataset.archived_at.is_(None),
            )
            .order_by(SchemaDataset.key)
        )
    )
    owners: list[PromotionOwner] = []
    for member in members:
        member_column = await get_registry_column(db, member.key, column_name)
        if member_column is None:
            continue
        differences = diff_columns(source_column, member_column)
        owners.append(
            PromotionOwner(
                key=member.key,
                name=member.name,
                version=await get_current_version_number(db, member),
                definition_matches=not differences,
                differences=differences,
            )
        )
        if differences:
            blockers.append(
                f"{member.key} defines {column_name} differently from {source.key}."
            )

    touched_ids = [member.id for member in members] + (
        [core.id] if core is not None else []
    )
    if touched_ids:
        pending_query = select(SchemaProposal).where(
            SchemaProposal.dataset_id.in_(touched_ids),
            SchemaProposal.column_name == column_name,
            SchemaProposal.status == "pending",
        )
        if exclude_proposal_id is not None:
            pending_query = pending_query.where(
                SchemaProposal.id != exclude_proposal_id
            )
        if await db.scalar(pending_query):
            blockers.append(
                "Another pending proposal already changes this column in an affected schema."
            )

    return PromotionPreview(
        source_member_key=source.key,
        core_schema_key=core.key if core else None,
        column=source_column,
        owners=owners,
        affected_member_keys=[member.key for member in members],
        blockers=blockers,
        can_promote=not blockers,
    )


async def create_promotion_proposal(
    db: AsyncSession,
    *,
    dataset: SchemaDataset,
    column_name: str,
    proposed_by_id: str,
    proposed_by_email: str,
) -> SchemaProposal:
    preview = await get_promotion_preview(db, dataset.key, column_name)
    if not preview.can_promote:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=preview.blockers)
    core = await get_group_core(db, dataset)
    owner_by_key = {owner.key: owner for owner in preview.owners}
    member_datasets = list(
        await db.scalars(
            select(SchemaDataset).where(
                SchemaDataset.key.in_(preview.affected_member_keys),
                SchemaDataset.archived_at.is_(None),
            )
        )
    )
    proposal = SchemaProposal(
        dataset_id=dataset.id,
        column_name=column_name,
        proposal_type="promote",
        before_state=preview.column.model_dump(),
        after_state=preview.column.model_dump(),
        proposed_by_id=proposed_by_id,
        proposed_by_email=proposed_by_email,
    )
    db.add(proposal)
    await db.flush()
    targets = [
        SchemaProposalTarget(
            proposal_id=proposal.id,
            dataset_id=core.id,
            operation="add",
            expected_version=await get_current_version_number(db, core),
            after_state=preview.column.model_dump(),
        ),
        *[
            SchemaProposalTarget(
                proposal_id=proposal.id,
                dataset_id=member.id,
                operation=("delete" if member.key in owner_by_key else "inherit"),
                expected_version=await get_current_version_number(db, member),
                before_state=(
                    preview.column.model_dump() if member.key in owner_by_key else None
                ),
            )
            for member in member_datasets
        ],
    ]
    db.add_all(targets)
    db.add(
        SchemaProposalAuditLog(
            proposal_id=proposal.id,
            action="proposed",
            actor_id=proposed_by_id,
            actor_email=proposed_by_email,
        )
    )
    await db.commit()
    await db.refresh(proposal)
    return proposal


async def _validate_column_ownership(
    db: AsyncSession,
    *,
    dataset: SchemaDataset,
    column_name: str,
    proposal_type: str,
) -> None:
    """Prevent member schemas from shadowing columns owned by their group core."""
    if proposal_type != "add" or dataset.group_id is None:
        return

    if dataset.role == "member":
        core = await get_group_core(db, dataset)
        if core is not None and await get_registry_column(db, core.key, column_name):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=f"Column is owned by core schema {core.key}",
            )
        return

    members = await db.scalars(
        select(SchemaDataset).where(
            SchemaDataset.group_id == dataset.group_id,
            SchemaDataset.role == "member",
            SchemaDataset.archived_at.is_(None),
        )
    )
    conflicting_members = []
    for member in members:
        if await get_registry_column(db, member.key, column_name) is not None:
            conflicting_members.append(member.key)
    if conflicting_members:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=(
                "Core column conflicts with member schema(s): "
                + ", ".join(sorted(conflicting_members))
            ),
        )


async def list_proposals(
    db: AsyncSession, *, status_filter: str | None, dataset_key: str | None
) -> list[SchemaProposal]:
    query = select(SchemaProposal).order_by(SchemaProposal.created.desc())
    if status_filter:
        query = query.where(SchemaProposal.status == status_filter)
    if dataset_key:
        dataset = await get_dataset_by_key(db, dataset_key)
        query = query.where(SchemaProposal.dataset_id == dataset.id)
    return list(await db.scalars(query))


async def get_proposal(db: AsyncSession, proposal_id: str) -> SchemaProposal:
    proposal = await db.get(SchemaProposal, proposal_id)
    if proposal is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Proposal not found")
    return proposal


async def get_proposal_diff(proposal: SchemaProposal) -> list[ProposalDiffField]:
    if proposal.proposal_type == "placement":
        return diff_placement_states(proposal.before_state, proposal.after_state)
    if proposal.proposal_type == "adjust":
        before = (
            RegistryColumn(**proposal.before_state) if proposal.before_state else None
        )
        after = RegistryColumn(**proposal.after_state) if proposal.after_state else None
        return diff_columns(before, after)

    before = RegistryColumn(**proposal.before_state) if proposal.before_state else None
    after = None
    if proposal.after_state:
        after_state = before.model_dump() if before else {}
        after_state.update(proposal.after_state)
        after_state["name"] = proposal.column_name
        after = RegistryColumn(**after_state)
    return diff_columns(before, after)


async def reject_proposal(
    db: AsyncSession,
    proposal_id: str,
    *,
    actor_id: str,
    actor_email: str,
    reason: str,
) -> SchemaProposal:
    proposal = await get_proposal(db, proposal_id)
    if proposal.status != "pending":
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Proposal is not pending")

    proposal.status = "rejected"
    proposal.rejection_reason = reason
    db.add(
        SchemaProposalAuditLog(
            proposal_id=proposal.id,
            action="rejected",
            actor_id=actor_id,
            actor_email=actor_email,
        )
    )
    await db.commit()
    await db.refresh(proposal)
    return proposal


async def publish_schema_version(
    db: AsyncSession,
    dataset: SchemaDataset,
    columns: list[RegistryColumn],
    *,
    source: str,
    actor_id: str,
    actor_email: str,
    proposal_id: str | None = None,
    drop_override_names: set[str] | None = None,
) -> SchemaVersion:
    current = await get_schema_version(db, dataset)
    incoming_names = {column.name for column in columns}
    dropped = drop_override_names or set()
    preserved: list[RegistryColumn] = []
    if current is not None:
        for existing in current.columns:
            if getattr(existing, "column_kind", "owned") != "override":
                continue
            if existing.name in incoming_names or existing.name in dropped:
                continue
            preserved.append(_column_response(existing))
    columns = [*columns, *preserved]
    version = SchemaVersion(
        dataset_id=dataset.id,
        version=(current.version + 1) if current else 1,
        source=source,
        created_by_id=actor_id,
        created_by_email=actor_email,
        proposal_id=proposal_id,
    )
    version.columns = [
        SchemaVersionColumn(
            ordinal_position=position,
            **column.model_dump(),
        )
        for position, column in enumerate(columns, start=1)
    ]
    db.add(version)
    await db.flush()
    dataset.current_version_id = version.id
    await db.flush()
    return version


def apply_column_change(
    columns: list[RegistryColumn],
    proposal_type: str,
    column_name: str,
    after_state: dict[str, Any] | None,
) -> list[RegistryColumn]:
    updated = [column.model_copy(deep=True) for column in columns]
    existing_index = next(
        (index for index, column in enumerate(updated) if column.name == column_name),
        None,
    )
    if proposal_type == "delete":
        if existing_index is not None:
            updated.pop(existing_index)
        return updated
    if proposal_type == "add":
        state = dict(after_state or {})
        state["name"] = column_name
        updated.append(RegistryColumn(**state))
        return _with_single_primary_key(updated, column_name)
    if existing_index is None:
        return updated
    state = updated[existing_index].model_dump()
    state.update(after_state or {})
    state["name"] = column_name
    updated[existing_index] = RegistryColumn(**state)
    return _with_single_primary_key(updated, column_name)


def _with_single_primary_key(
    columns: list[RegistryColumn], column_name: str
) -> list[RegistryColumn]:
    """Keep the primary key on one column when a proposal sets it."""
    chosen = next((column for column in columns if column.name == column_name), None)
    if chosen is None or not chosen.primary_key:
        return columns
    return [
        column
        if column.name == column_name or not column.primary_key
        else RegistryColumn(**{**column.model_dump(), "primary_key": False})
        for column in columns
    ]


@dataclass
class PrimaryKeyChoice:
    dataset_key: str
    columns: tuple[str, ...]


@dataclass
class PrimaryKeyPlan:
    """Result of applying a primary-key change across a core schema and its members."""

    valid: bool
    message: str | None
    snapshots: dict[str, list[RegistryColumn]]
    schema_choices: tuple[PrimaryKeyChoice, ...] = ()
    core_choice: PrimaryKeyChoice | None = None


def _primary_key_names(columns: list[RegistryColumn]) -> list[str]:
    return [column.name for column in columns if column.primary_key]


def _copy_columns(columns: list[RegistryColumn]) -> list[RegistryColumn]:
    return [column.model_copy(deep=True) for column in columns]


def _same_columns(left: list[RegistryColumn], right: list[RegistryColumn]) -> bool:
    return [column.model_dump() for column in left] == [
        column.model_dump() for column in right
    ]


def _clear_primary_keys(columns: list[RegistryColumn]) -> list[RegistryColumn]:
    if not any(column.primary_key for column in columns):
        return columns
    return [
        column
        if not column.primary_key
        else RegistryColumn(**{**column.model_dump(), "primary_key": False})
        for column in columns
    ]


def _set_only_primary_key(
    columns: list[RegistryColumn], column_name: str
) -> list[RegistryColumn]:
    return [
        RegistryColumn(
            **{**column.model_dump(), "primary_key": column.name == column_name}
        )
        for column in columns
    ]


def replacement_mapping(replacements: list[tuple[str, str]]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for dataset_key, column_name in replacements:
        if dataset_key in mapping:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                detail=f"Choose one primary key column for {dataset_key}",
            )
        mapping[dataset_key] = column_name
    return mapping


def _choice_columns(
    snapshots: dict[str, list[RegistryColumn]],
    key: str,
    *,
    dataset_key: str,
    proposal_type: str | None,
    column_name: str | None,
    turned_off: bool,
) -> tuple[str, ...]:
    names = [column.name for column in snapshots[key]]
    if turned_off and key == dataset_key and column_name is not None:
        names = [name for name in names if name != column_name]
    if proposal_type == "delete" and key == dataset_key and column_name is not None:
        names = [name for name in names if name != column_name]
    return tuple(names)


def _missing_key_message(
    *,
    origin: str,
    dataset_key: str,
    core_key: str | None,
    gaps: list[str],
    member_asserted: list[str],
) -> str:
    gap_list = ", ".join(gaps)
    if member_asserted and dataset_key in member_asserted and core_key is not None:
        action = (
            "Set a primary key on each of those schemas before importing this file."
            if origin == "import"
            else "Choose a primary key column for each of those schemas in this change."
        )
        return (
            f"Setting a primary key on {dataset_key} removes the primary key "
            f"from {core_key}. {gap_list} would have no primary key. {action}"
        )
    if origin == "import":
        return (
            f"{gap_list} would have no primary key. Set primary_key on one "
            "column in this file, or on the core schema."
        )
    if core_key is not None:
        return (
            f"{gap_list} would have no primary key. Choose one column on "
            f"{core_key} for every dataset, or choose a column on each schema."
        )
    return (
        f"{gap_list} would have no primary key. Choose a primary key column "
        "in this change."
    )


def _multiple_primary_key_plan(
    snapshots: dict[str, list[RegistryColumn]],
) -> PrimaryKeyPlan | None:
    for key, columns in snapshots.items():
        names = _primary_key_names(columns)
        if len(names) > 1:
            joined = ", ".join(names)
            return PrimaryKeyPlan(
                valid=False,
                message=f"Schema '{key}' has more than one primary key ({joined}).",
                snapshots=snapshots,
            )
    return None


def _choice_for(
    snapshots: dict[str, list[RegistryColumn]],
    key: str,
    *,
    dataset_key: str,
    proposal_type: str | None,
    column_name: str | None,
    turned_off: bool,
) -> PrimaryKeyChoice:
    return PrimaryKeyChoice(
        key,
        _choice_columns(
            snapshots,
            key,
            dataset_key=dataset_key,
            proposal_type=proposal_type,
            column_name=column_name,
            turned_off=turned_off,
        ),
    )


def _missing_primary_key_plan(
    *,
    snapshots: dict[str, list[RegistryColumn]],
    dataset_key: str,
    core_key: str | None,
    gaps: list[str],
    member_asserted: list[str],
    proposal_type: str | None,
    column_name: str | None,
    turned_off: bool,
    origin: str,
    offer_core: bool,
) -> PrimaryKeyPlan:
    schema_choices = tuple(
        _choice_for(
            snapshots,
            key,
            dataset_key=dataset_key,
            proposal_type=proposal_type,
            column_name=column_name,
            turned_off=turned_off,
        )
        for key in sorted(key for key in gaps if key != core_key)
    )
    core_choice = None
    if offer_core and core_key is not None:
        core_choice = _choice_for(
            snapshots,
            core_key,
            dataset_key=dataset_key,
            proposal_type=proposal_type,
            column_name=column_name,
            turned_off=turned_off,
        )
        if not core_choice.columns:
            core_choice = None
    message = _missing_key_message(
        origin=origin,
        dataset_key=dataset_key,
        core_key=core_key,
        gaps=gaps,
        member_asserted=member_asserted,
    )
    selectable = any(choice.columns for choice in schema_choices) or (
        core_choice is not None and bool(core_choice.columns)
    )
    if not selectable:
        message += " Add another column before removing this primary key."
    return PrimaryKeyPlan(
        valid=False,
        message=message,
        snapshots=snapshots,
        schema_choices=schema_choices,
        core_choice=core_choice,
    )


def _standalone_primary_key_plan(
    *,
    dataset_key: str,
    snapshots: dict[str, list[RegistryColumn]],
    proposal_type: str | None,
    column_name: str | None,
    turned_off: bool,
    origin: str,
) -> PrimaryKeyPlan:
    multiple = _multiple_primary_key_plan({dataset_key: snapshots[dataset_key]})
    names = _primary_key_names(snapshots[dataset_key])
    if multiple is not None and len(names) > 1:
        return multiple
    if len(names) == 1:
        return PrimaryKeyPlan(valid=True, message=None, snapshots=snapshots)
    return _missing_primary_key_plan(
        snapshots=snapshots,
        dataset_key=dataset_key,
        core_key=None,
        gaps=[dataset_key],
        member_asserted=[],
        proposal_type=proposal_type,
        column_name=column_name,
        turned_off=turned_off,
        origin=origin,
        offer_core=False,
    )


def _clear_opposite_primary_key(
    *,
    core_key: str,
    members: list[str],
    snapshots: dict[str, list[RegistryColumn]],
    asserted: set[str],
) -> PrimaryKeyPlan | None:
    """Drop the primary key on the side this change did not claim."""
    member_asserted = [key for key in members if key in asserted]
    if core_key in asserted and member_asserted:
        joined = ", ".join(member_asserted)
        return PrimaryKeyPlan(
            valid=False,
            message=(
                "A resolved schema has one primary key, on the core schema or "
                f"on the member schema. This change sets one on {core_key} and "
                f"on {joined}."
            ),
            snapshots=snapshots,
        )
    if core_key in asserted:
        for key in members:
            snapshots[key] = _clear_primary_keys(snapshots[key])
    elif member_asserted:
        snapshots[core_key] = _clear_primary_keys(snapshots[core_key])
    return None


def _resolved_primary_key_plan(
    *,
    dataset_key: str,
    core_key: str,
    members: list[str],
    snapshots: dict[str, list[RegistryColumn]],
    asserted: set[str],
    proposal_type: str | None,
    column_name: str | None,
    turned_off: bool,
    origin: str,
) -> PrimaryKeyPlan | None:
    """Return a plan when a core-plus-member schema does not have one key."""
    member_asserted = [key for key in members if key in asserted]
    gaps: list[str] = []
    for key in members:
        resolved = _primary_key_names(snapshots[core_key]) + _primary_key_names(
            snapshots[key]
        )
        if len(resolved) == 1:
            continue
        if len(resolved) > 1:
            core_names = ", ".join(_primary_key_names(snapshots[core_key]))
            member_names = ", ".join(_primary_key_names(snapshots[key]))
            return PrimaryKeyPlan(
                valid=False,
                message=(
                    f"{key} has a primary key on {core_key} ({core_names}) and "
                    f"on {key} ({member_names}). Keep one of them."
                ),
                snapshots=snapshots,
            )
        gaps.append(key)
    if not members:
        if len(_primary_key_names(snapshots[core_key])) == 1:
            return None
        gaps = [core_key]
    if not gaps:
        return None
    return _missing_primary_key_plan(
        snapshots=snapshots,
        dataset_key=dataset_key,
        core_key=core_key,
        gaps=gaps,
        member_asserted=member_asserted,
        proposal_type=proposal_type,
        column_name=column_name,
        turned_off=turned_off,
        origin=origin,
        offer_core=not member_asserted,
    )


def _finalize_primary_keys(
    *,
    dataset_key: str,
    core_key: str | None,
    snapshots: dict[str, list[RegistryColumn]],
    asserted: set[str],
    proposal_type: str | None,
    column_name: str | None,
    turned_off: bool,
    origin: str,
) -> PrimaryKeyPlan:
    """Leave every resolved schema with one primary key.

    The key sits on the core schema, and every member uses it, or the core has
    none and each member has its own. Members are not combined with each other.
    """
    if core_key is None or core_key not in snapshots:
        return _standalone_primary_key_plan(
            dataset_key=dataset_key,
            snapshots=snapshots,
            proposal_type=proposal_type,
            column_name=column_name,
            turned_off=turned_off,
            origin=origin,
        )
    members = [key for key in snapshots if key != core_key]
    conflict = _clear_opposite_primary_key(
        core_key=core_key,
        members=members,
        snapshots=snapshots,
        asserted=asserted,
    )
    if conflict is not None:
        return conflict
    multiple = _multiple_primary_key_plan(snapshots)
    if multiple is not None:
        return multiple
    gaps = _resolved_primary_key_plan(
        dataset_key=dataset_key,
        core_key=core_key,
        members=members,
        snapshots=snapshots,
        asserted=asserted,
        proposal_type=proposal_type,
        column_name=column_name,
        turned_off=turned_off,
        origin=origin,
    )
    if gaps is not None:
        return gaps
    return PrimaryKeyPlan(valid=True, message=None, snapshots=snapshots)


def _asserted_schemas(
    before: dict[str, list[RegistryColumn]],
    after: dict[str, list[RegistryColumn]],
    replacements: dict[str, str],
) -> set[str]:
    asserted = set(replacements)
    for key, columns in after.items():
        gained = set(_primary_key_names(columns)) - set(
            _primary_key_names(before.get(key, []))
        )
        if gained:
            asserted.add(key)
    return asserted


def plan_primary_key_change(
    *,
    dataset_key: str,
    core_key: str | None,
    columns_by_key: dict[str, list[RegistryColumn]],
    proposal_type: str,
    column_name: str,
    after_state: dict[str, Any] | None,
    replacements: dict[str, str],
) -> PrimaryKeyPlan:
    """Apply one column change, then keep a single primary key on each resolved schema."""
    if dataset_key not in columns_by_key:
        return PrimaryKeyPlan(
            valid=False,
            message=f"Schema '{dataset_key}' was not found",
            snapshots={},
        )
    unknown = sorted(key for key in replacements if key not in columns_by_key)
    if unknown:
        joined = ", ".join(unknown)
        return PrimaryKeyPlan(
            valid=False,
            message=f"Unknown schema: {joined}",
            snapshots={},
        )
    before = {key: _copy_columns(columns) for key, columns in columns_by_key.items()}
    snapshots = {key: _copy_columns(columns) for key, columns in before.items()}
    was_primary = column_name in set(_primary_key_names(before[dataset_key]))
    try:
        snapshots[dataset_key] = apply_column_change(
            snapshots[dataset_key], proposal_type, column_name, after_state
        )
    except ValidationError:
        return PrimaryKeyPlan(
            valid=False,
            message="Column definition is invalid",
            snapshots=snapshots,
        )
    for key, chosen in replacements.items():
        if not any(column.name == chosen for column in snapshots[key]):
            return PrimaryKeyPlan(
                valid=False,
                message=f"Column '{chosen}' is not on schema {key}",
                snapshots=snapshots,
            )
        snapshots[key] = _set_only_primary_key(snapshots[key], chosen)
    turned_off = (
        proposal_type == "edit"
        and was_primary
        and after_state is not None
        and after_state.get("primary_key") is False
    )
    return _finalize_primary_keys(
        dataset_key=dataset_key,
        core_key=core_key,
        snapshots=snapshots,
        asserted=_asserted_schemas(before, snapshots, replacements),
        proposal_type=proposal_type,
        column_name=column_name,
        turned_off=turned_off,
        origin="proposal",
    )


def plan_primary_key_snapshot(
    *,
    dataset_key: str,
    core_key: str | None,
    columns_by_key: dict[str, list[RegistryColumn]],
    imported_columns: list[RegistryColumn],
) -> PrimaryKeyPlan:
    """Check a full column snapshot, including a CSV import."""
    before = {key: _copy_columns(columns) for key, columns in columns_by_key.items()}
    snapshots = {key: _copy_columns(columns) for key, columns in before.items()}
    snapshots[dataset_key] = _copy_columns(imported_columns)
    names = _primary_key_names(snapshots[dataset_key])
    if len(names) > 1:
        joined = ", ".join(names)
        return PrimaryKeyPlan(
            valid=False,
            message=(
                f"Schema '{dataset_key}' has more than one primary key ({joined})."
            ),
            snapshots=snapshots,
        )
    return _finalize_primary_keys(
        dataset_key=dataset_key,
        core_key=core_key,
        snapshots=snapshots,
        asserted=_asserted_schemas(before, snapshots, {}),
        proposal_type=None,
        column_name=None,
        turned_off=False,
        origin="import",
    )


async def _load_primary_key_scope(
    db: AsyncSession, dataset: SchemaDataset
) -> tuple[str | None, dict[str, list[RegistryColumn]], dict[str, SchemaDataset]]:
    """Columns that share a primary key with this schema.

    A core schema shares its key with every member. Members of a group with no
    core each keep their own key, so they are checked on their own.
    """
    if dataset.group_id is None:
        columns = await get_registry_columns(db, dataset.key)
        return None, {dataset.key: columns}, {dataset.key: dataset}

    datasets = list(
        await db.scalars(
            select(SchemaDataset)
            .where(
                SchemaDataset.group_id == dataset.group_id,
                SchemaDataset.archived_at.is_(None),
            )
            .order_by(SchemaDataset.key)
        )
    )
    core = next((item for item in datasets if item.role == "core"), None)
    if core is None:
        columns = await get_registry_columns(db, dataset.key)
        return None, {dataset.key: columns}, {dataset.key: dataset}

    columns_by_key: dict[str, list[RegistryColumn]] = {}
    datasets_by_key: dict[str, SchemaDataset] = {}
    for item in datasets:
        columns_by_key[item.key] = await get_registry_columns(db, item.key)
        datasets_by_key[item.key] = item
    return core.key, columns_by_key, datasets_by_key


def _preview_response(plan: PrimaryKeyPlan) -> PrimaryKeyPreviewResponse:
    return PrimaryKeyPreviewResponse(
        valid=plan.valid,
        message=plan.message,
        schema_choices=[
            PrimaryKeyChoiceResponse(
                dataset_key=choice.dataset_key, columns=list(choice.columns)
            )
            for choice in plan.schema_choices
        ],
        core_choice=(
            None
            if plan.core_choice is None
            else PrimaryKeyChoiceResponse(
                dataset_key=plan.core_choice.dataset_key,
                columns=list(plan.core_choice.columns),
            )
        ),
    )


async def preview_primary_key_change(
    db: AsyncSession,
    *,
    dataset_key: str,
    proposal_type: str,
    column_name: str,
    after_state: dict | None,
    replacements: dict[str, str],
) -> PrimaryKeyPreviewResponse:
    dataset = await get_dataset_by_key(db, dataset_key)
    core_key, columns_by_key, _datasets = await _load_primary_key_scope(db, dataset)
    plan = plan_primary_key_change(
        dataset_key=dataset.key,
        core_key=core_key,
        columns_by_key=columns_by_key,
        proposal_type=proposal_type,
        column_name=column_name,
        after_state=after_state,
        replacements=replacements,
    )
    return _preview_response(plan)


async def _primary_key_replacements(
    db: AsyncSession, proposal: SchemaProposal
) -> dict[str, str]:
    rows = list(
        await db.execute(
            select(SchemaProposalTarget, SchemaDataset)
            .join(
                SchemaDataset,
                SchemaDataset.id == SchemaProposalTarget.dataset_id,
            )
            .where(
                SchemaProposalTarget.proposal_id == proposal.id,
                SchemaProposalTarget.operation == "set_primary_key",
            )
        )
    )
    replacements: dict[str, str] = {}
    for target, target_dataset in rows:
        current = await get_current_version_number(db, target_dataset)
        if target.expected_version != current:
            raise ValueError(
                f"Schema '{target_dataset.key}' changed after this proposal "
                "was submitted. Submit it again."
            )
        name = (target.after_state or {}).get("name")
        if not isinstance(name, str) or not name:
            raise ValueError(f"Primary key column for {target_dataset.key} is missing")
        replacements[target_dataset.key] = name
    return replacements


async def _publish_primary_key_plan(
    db: AsyncSession,
    *,
    datasets_by_key: dict[str, SchemaDataset],
    original: dict[str, list[RegistryColumn]],
    plan: PrimaryKeyPlan,
    source: str,
    actor_id: str,
    actor_email: str,
    proposal_id: str | None,
    always_publish: set[str],
) -> dict[str, SchemaVersion]:
    versions: dict[str, SchemaVersion] = {}
    for key in sorted(plan.snapshots):
        columns = plan.snapshots[key]
        if key not in always_publish and _same_columns(original.get(key, []), columns):
            continue
        versions[key] = await publish_schema_version(
            db,
            datasets_by_key[key],
            columns,
            source=source,
            actor_id=actor_id,
            actor_email=actor_email,
            proposal_id=proposal_id,
        )
    return versions


async def _lock_primary_key_scope(db: AsyncSession, dataset: SchemaDataset) -> None:
    if dataset.group_id is None:
        await db.scalar(
            select(SchemaDataset)
            .where(SchemaDataset.id == dataset.id)
            .with_for_update()
        )
        return
    await db.scalars(
        select(SchemaDataset)
        .where(
            SchemaDataset.group_id == dataset.group_id,
            SchemaDataset.archived_at.is_(None),
        )
        .order_by(SchemaDataset.key)
        .with_for_update()
    )


async def _publish_primary_key_snapshot(
    db: AsyncSession,
    dataset: SchemaDataset,
    columns: list[RegistryColumn],
    *,
    source: str,
    actor_id: str,
    actor_email: str,
    publish_dataset: bool,
) -> tuple[str | None, bool]:
    """Publish a snapshot and the primary-key updates it forces on the group."""
    await _lock_primary_key_scope(db, dataset)
    core_key, original, datasets_by_key = await _load_primary_key_scope(db, dataset)
    plan = plan_primary_key_snapshot(
        dataset_key=dataset.key,
        core_key=core_key,
        columns_by_key=original,
        imported_columns=columns,
    )
    if not plan.valid:
        return plan.message, False
    changed_others = [
        key
        for key, columns in plan.snapshots.items()
        if key != dataset.key and not _same_columns(original.get(key, []), columns)
    ]
    if changed_others:
        joined = ", ".join(sorted(changed_others))
        return (
            f"This file would change the primary key on {joined}. A resolved "
            "schema has one primary key, on the core schema or on the member "
            "schema. Make that change in a proposal so every dataset is updated "
            "together.",
            False,
        )
    versions = await _publish_primary_key_plan(
        db,
        datasets_by_key=datasets_by_key,
        original=original,
        plan=plan,
        source=source,
        actor_id=actor_id,
        actor_email=actor_email,
        proposal_id=None,
        always_publish={dataset.key} if publish_dataset else set(),
    )
    return None, bool(versions)


async def approve_proposal(
    db: AsyncSession,
    proposal_id: str,
    *,
    actor_id: str,
    actor_email: str,
) -> SchemaProposal:
    proposal = await db.scalar(
        select(SchemaProposal).where(SchemaProposal.id == proposal_id).with_for_update()
    )
    if proposal is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Proposal not found")
    if proposal.status != "pending":
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Proposal is not pending")
    if proposal.proposal_type == "promote":
        return await approve_promotion_proposal(
            db,
            proposal,
            actor_id=actor_id,
            actor_email=actor_email,
        )
    if proposal.proposal_type == "adjust":
        return await approve_adjustment_proposal(
            db,
            proposal,
            actor_id=actor_id,
            actor_email=actor_email,
        )
    if proposal.proposal_type == "placement":
        return await approve_placement_proposal(
            db,
            proposal,
            actor_id=actor_id,
            actor_email=actor_email,
        )

    dataset = await db.get(SchemaDataset, proposal.dataset_id)
    if dataset is None or dataset.archived_at is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="Archived schemas cannot be changed.",
        )
    if dataset.group_id is None:
        await db.scalar(
            select(SchemaDataset)
            .where(SchemaDataset.id == dataset.id)
            .with_for_update()
        )
    else:
        await db.scalars(
            select(SchemaDataset)
            .where(
                SchemaDataset.group_id == dataset.group_id,
                SchemaDataset.archived_at.is_(None),
            )
            .order_by(SchemaDataset.key)
            .with_for_update()
        )
    await _validate_column_ownership(
        db,
        dataset=dataset,
        column_name=proposal.column_name,
        proposal_type=proposal.proposal_type,
    )
    try:
        replacements = await _primary_key_replacements(db, proposal)
        core_key, original, datasets_by_key = await _load_primary_key_scope(db, dataset)
        plan = plan_primary_key_change(
            dataset_key=dataset.key,
            core_key=core_key,
            columns_by_key=original,
            proposal_type=proposal.proposal_type,
            column_name=proposal.column_name,
            after_state=proposal.after_state,
            replacements=replacements,
        )
        if not plan.valid:
            raise ValueError(
                plan.message or "This change does not leave one primary key"
            )
        versions = await _publish_primary_key_plan(
            db,
            datasets_by_key=datasets_by_key,
            original=original,
            plan=plan,
            source="proposal",
            actor_id=actor_id,
            actor_email=actor_email,
            proposal_id=proposal.id,
            always_publish={dataset.key},
        )
        version = versions[dataset.key]
    except Exception as err:  # noqa: BLE001
        await db.rollback()
        proposal = await get_proposal(db, proposal_id)
        proposal.status = "apply_failed"
        proposal.apply_error = str(err)
        db.add(
            SchemaProposalAuditLog(
                proposal_id=proposal.id,
                action="apply_failed",
                actor_id=actor_id,
                actor_email=actor_email,
            )
        )
        await db.commit()
        await db.refresh(proposal)
        return proposal

    proposal.status = "approved"
    proposal.schema_version = version.version
    db.add_all(
        [
            SchemaProposalAuditLog(
                proposal_id=proposal.id,
                action="approved",
                actor_id=actor_id,
                actor_email=actor_email,
            ),
            SchemaProposalAuditLog(
                proposal_id=proposal.id,
                action="applied",
                actor_id=actor_id,
                actor_email=actor_email,
            ),
        ]
    )
    await db.commit()
    await db.refresh(proposal)
    return proposal


async def approve_placement_proposal(
    db: AsyncSession,
    proposal: SchemaProposal,
    *,
    actor_id: str,
    actor_email: str,
) -> SchemaProposal:
    """Apply group/role placement only — does not publish a schema version."""
    dataset = await db.scalar(
        select(SchemaDataset)
        .where(SchemaDataset.id == proposal.dataset_id)
        .with_for_update()
    )
    if dataset is None or dataset.archived_at is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="The schema no longer exists or is archived.",
        )
    after = proposal.after_state or {}
    next_group_id = after.get("group_id") or None
    next_role = after.get("role")
    if next_role is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="Placement proposal is missing a target role.",
        )
    if not next_group_id:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="A schema must belong to a schema group",
        )

    current = await _placement_state(db, dataset)
    if proposal.before_state and (
        current["group_id"] != proposal.before_state.get("group_id")
        or current["role"] != proposal.before_state.get("role")
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=(
                f"{dataset.key} placement changed since this proposal was created. "
                "Create a new placement proposal."
            ),
        )

    await _validate_dataset_placement(
        db,
        group_id=next_group_id,
        role=next_role,
        exclude_dataset_id=dataset.id,
    )
    await _validate_placement_columns(
        db,
        dataset=dataset,
        group_id=next_group_id,
        role=next_role,
        exclude_dataset_id=dataset.id,
    )

    dataset.group_id = next_group_id
    dataset.role = next_role
    proposal.status = "approved"
    proposal.schema_version = None
    db.add_all(
        [
            SchemaProposalAuditLog(
                proposal_id=proposal.id,
                action="approved",
                actor_id=actor_id,
                actor_email=actor_email,
            ),
            SchemaProposalAuditLog(
                proposal_id=proposal.id,
                action="applied",
                actor_id=actor_id,
                actor_email=actor_email,
            ),
        ]
    )
    await db.commit()
    await db.refresh(proposal)
    return proposal


async def approve_promotion_proposal(  # noqa: C901
    db: AsyncSession,
    proposal: SchemaProposal,
    *,
    actor_id: str,
    actor_email: str,
) -> SchemaProposal:
    proposal_id = proposal.id
    targets = list(
        await db.scalars(
            select(SchemaProposalTarget)
            .where(SchemaProposalTarget.proposal_id == proposal_id)
            .order_by(SchemaProposalTarget.dataset_id)
        )
    )
    if not targets:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="Promotion proposal has no target schemas.",
        )
    source = await db.get(SchemaDataset, proposal.dataset_id)
    if source is None or source.archived_at is not None or source.group_id is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="The source member schema no longer exists or is archived.",
        )
    group = await db.scalar(
        select(DatasetGroup).where(DatasetGroup.id == source.group_id).with_for_update()
    )
    if group is None or group.archived_at is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="The source schema group no longer exists or is archived.",
        )
    target_ids = [target.dataset_id for target in targets]
    datasets = list(
        await db.scalars(
            select(SchemaDataset)
            .where(SchemaDataset.id.in_(target_ids))
            .order_by(SchemaDataset.key)
            .with_for_update()
        )
    )
    dataset_by_id = {dataset.id: dataset for dataset in datasets}
    if len(dataset_by_id) != len(target_ids) or any(
        dataset.archived_at is not None for dataset in datasets
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail="An affected schema no longer exists or is archived.",
        )

    preview = await get_promotion_preview(
        db,
        source.key,
        proposal.column_name,
        exclude_proposal_id=proposal.id,
    )
    if not preview.can_promote:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=preview.blockers)

    # Do not require exact expected_version matches. Unrelated publishes
    # (including approving another pending promotion) bump versions and would
    # otherwise force users to recreate every remaining proposal. Conflict
    # detection below is column-state based instead.
    for target in targets:
        dataset = dataset_by_id[target.dataset_id]
        current_column = await get_registry_column(
            db, dataset.key, proposal.column_name
        )
        if target.operation == "add" and current_column is not None:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=f"{dataset.key} already owns {proposal.column_name}.",
            )
        if target.operation == "delete" and (
            current_column is None or current_column.model_dump() != target.before_state
        ):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=f"{dataset.key} has a different column definition.",
            )
        if target.operation == "inherit" and current_column is not None:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=f"{dataset.key} now owns {proposal.column_name}.",
            )

    try:
        for target in targets:
            if target.operation == "inherit":
                continue
            dataset = dataset_by_id[target.dataset_id]
            columns = await get_registry_columns(db, dataset.key)
            updated_columns = apply_column_change(
                columns,
                target.operation,
                proposal.column_name,
                target.after_state,
            )
            await publish_schema_version(
                db,
                dataset,
                updated_columns,
                source="promotion",
                actor_id=actor_id,
                actor_email=actor_email,
                proposal_id=proposal.id,
            )
    except Exception as err:  # noqa: BLE001
        await db.rollback()
        failed_proposal = await get_proposal(db, proposal_id)
        failed_proposal.status = "apply_failed"
        failed_proposal.apply_error = str(err)
        db.add(
            SchemaProposalAuditLog(
                proposal_id=failed_proposal.id,
                action="apply_failed",
                actor_id=actor_id,
                actor_email=actor_email,
            )
        )
        await db.commit()
        await db.refresh(failed_proposal)
        return failed_proposal

    proposal.status = "approved"
    proposal.schema_version = None
    db.add_all(
        [
            SchemaProposalAuditLog(
                proposal_id=proposal.id,
                action="approved",
                actor_id=actor_id,
                actor_email=actor_email,
            ),
            SchemaProposalAuditLog(
                proposal_id=proposal.id,
                action="applied",
                actor_id=actor_id,
                actor_email=actor_email,
            ),
        ]
    )
    await db.commit()
    await db.refresh(proposal)
    return proposal


async def get_column_history(
    db: AsyncSession, dataset_key: str, column_name: str
) -> list[SchemaProposal]:
    dataset = await get_dataset_by_key(db, dataset_key)
    return list(
        await db.scalars(
            select(SchemaProposal)
            .where(
                SchemaProposal.dataset_id == dataset.id,
                SchemaProposal.column_name == column_name,
            )
            .order_by(SchemaProposal.created.desc())
        )
    )


async def list_audit_log(
    db: AsyncSession,
    *,
    dataset_key: str | None = None,
    column_name: str | None = None,
    actor_id: str | None = None,
    action: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[SchemaProposalAuditLog]:
    query = (
        select(SchemaProposalAuditLog)
        .join(SchemaProposal, SchemaProposalAuditLog.proposal_id == SchemaProposal.id)
        .options(
            selectinload(SchemaProposalAuditLog.proposal).selectinload(
                SchemaProposal.dataset
            )
        )
        .order_by(SchemaProposalAuditLog.created.desc())
        .limit(limit)
        .offset(offset)
    )
    if dataset_key:
        dataset = await get_dataset_by_key(db, dataset_key)
        query = query.where(SchemaProposal.dataset_id == dataset.id)
    if column_name:
        query = query.where(SchemaProposal.column_name == column_name)
    if actor_id:
        query = query.where(SchemaProposalAuditLog.actor_id == actor_id)
    if action:
        query = query.where(SchemaProposalAuditLog.action == action)

    logs = list(await db.scalars(query))
    for log in logs:
        log.dataset_key = log.proposal.dataset.key
        log.column_name = log.proposal.column_name
    return logs


# ---------------------------------------------------------------------------
# Bulk CSV import — upserts columns directly (bypasses individual proposal
# review, same trust level as the admin-only backfill scripts).
# ---------------------------------------------------------------------------

_IMPORT_BOOL_FIELDS = {
    "is_nullable",
    "is_important",
    "is_system_generated",
    "primary_key",
    "is_mandatory",
    "is_unique",
}
_IMPORT_INT_FIELDS = {"precision_min"}
_IMPORT_FLOAT_FIELDS = {"range_min", "range_max"}


def _coerce_import_value(field: str, raw: str) -> Any:
    if field in _IMPORT_BOOL_FIELDS:
        return raw.strip().lower() in ("true", "1", "yes")
    if field in _IMPORT_INT_FIELDS:
        return int(raw)
    if field in _IMPORT_FLOAT_FIELDS:
        return float(raw)
    if field == "data_type" and raw.strip().lower() == "int":
        return "integer"
    return raw


def _parse_import_state(row: dict[str, str]) -> dict[str, Any]:
    state: dict[str, Any] = {}
    for field, raw in row.items():
        if field == "name" or field not in REGISTRY_COLUMN_FIELDS:
            continue
        if raw is None or raw.strip() == "":
            continue
        state[field] = _coerce_import_value(field, raw)
    return state


async def _get_import_column_owners(
    db: AsyncSession,
    dataset: SchemaDataset,
) -> dict[str, str]:
    """Return columns owned by the other side of a core/member relationship."""
    if dataset.group_id is None:
        return {}
    if dataset.role == "member":
        core = await get_group_core(db, dataset)
        if core is None:
            return {}
        return {
            column.name: core.key for column in await get_registry_columns(db, core.key)
        }

    owners: dict[str, str] = {}
    members = await db.scalars(
        select(SchemaDataset).where(
            SchemaDataset.group_id == dataset.group_id,
            SchemaDataset.role == "member",
        )
    )
    for member in members:
        for column in await get_registry_columns(db, member.key):
            owners.setdefault(column.name, member.key)
    return owners


def parse_csv_import(
    csv_bytes: bytes,
    existing_columns: list[RegistryColumn],
    inherited_owners: dict[str, str],
) -> tuple[list[RegistryColumn], DatasetImportResponse]:
    reader = csv.DictReader(io.StringIO(csv_bytes.decode("utf-8-sig")))
    if not reader.fieldnames or "name" not in reader.fieldnames:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, detail="CSV must have a 'name' column"
        )

    columns = [column.model_copy(deep=True) for column in existing_columns]
    positions = {column.name: index for index, column in enumerate(columns)}
    counts = {"created": 0, "updated": 0, "skipped": 0}
    errors: list[DatasetImportError] = []
    seen_names: set[str] = set()

    for row_number, row in enumerate(reader, start=2):
        name = (row.get("name") or "").strip()
        if not name:
            counts["skipped"] += 1
            continue
        if name in seen_names:
            errors.append(
                DatasetImportError(
                    row=row_number,
                    detail=f"Column '{name}' appears more than once in the CSV",
                )
            )
            continue
        seen_names.add(name)
        if name not in positions and name in inherited_owners:
            errors.append(
                DatasetImportError(
                    row=row_number,
                    detail=(
                        f"Column '{name}' is already owned by "
                        f"{inherited_owners[name]}"
                    ),
                )
            )
            continue
        try:
            state = _parse_import_state(row)
            if name not in positions:
                if "data_type" not in state:
                    raise ValueError("'data_type' is required for new columns")
                columns.append(RegistryColumn(name=name, **state))
                positions[name] = len(columns) - 1
                counts["created"] += 1
            elif not state:
                counts["skipped"] += 1
            else:
                current = columns[positions[name]].model_dump()
                current.update(state)
                current["name"] = name
                columns[positions[name]] = RegistryColumn(**current)
                counts["updated"] += 1
        except (ValidationError, ValueError, TypeError) as err:
            errors.append(DatasetImportError(row=row_number, detail=f"{name}: {err}"))

    return columns, DatasetImportResponse(**counts, errors=errors)


async def import_columns_from_csv(
    db: AsyncSession,
    *,
    dataset_key: str,
    csv_bytes: bytes,
    actor_id: str,
    actor_email: str,
) -> DatasetImportResponse:
    dataset = await db.scalar(
        select(SchemaDataset).where(SchemaDataset.key == dataset_key)
    )
    if dataset is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Dataset not found")
    await _lock_primary_key_scope(db, dataset)
    existing = await get_registry_columns(db, dataset_key)
    inherited_owners = await _get_import_column_owners(db, dataset)
    columns, result = parse_csv_import(csv_bytes, existing, inherited_owners)
    if result.errors:
        return result
    message, published = await _publish_primary_key_snapshot(
        db,
        dataset,
        columns,
        source="csv_import",
        actor_id=actor_id,
        actor_email=actor_email,
        publish_dataset=bool(
            result.created or result.updated or dataset.current_version_id is None
        ),
    )
    if message:
        result.errors.append(DatasetImportError(row=0, detail=message))
        result.created = 0
        result.updated = 0
        return result
    if published:
        await db.commit()
    return result


async def update_column_group(
    db: AsyncSession,
    *,
    dataset_key: str,
    action: str,
    name: str,
    new_name: str | None,
    actor_id: str,
    actor_email: str,
) -> ColumnGroupUpdateResponse:
    """Rename or clear column_group across owned columns, publishing a new version."""
    dataset = await db.scalar(
        select(SchemaDataset).where(SchemaDataset.key == dataset_key).with_for_update()
    )
    if dataset is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Dataset not found")
    if dataset.archived_at is not None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Cannot update column groups on an archived schema",
        )

    columns = await get_registry_columns(db, dataset_key)
    target_name = new_name if action == "rename" else None
    updated = 0
    next_columns: list[RegistryColumn] = []
    for column in columns:
        if column.column_group != name:
            next_columns.append(column)
            continue
        state = column.model_dump()
        state["column_group"] = target_name
        next_columns.append(RegistryColumn(**state))
        updated += 1

    if updated == 0:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail=f"No owned columns use column group '{name}'",
        )

    await publish_schema_version(
        db,
        dataset,
        next_columns,
        source="column_group_update",
        actor_id=actor_id,
        actor_email=actor_email,
    )
    await db.commit()
    return ColumnGroupUpdateResponse(
        updated=updated,
        name=name,
        new_name=target_name,
    )
