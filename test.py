    platform_instances: Mapped[list["CachedMissionPlatform"]] = relationship(
        lazy="selectin",
        order_by="CachedMissionPlatform.position",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    sensors: Mapped[list["CachedMissionSensor"]] = relationship(
        lazy="selectin",
        order_by="CachedMissionSensor.position",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

class CachedMissionPlatform(Base):
    __tablename__ = "cached_mission_platform"
    __table_args__ = (
        UniqueConstraint(
            "mission_id", "platform_type", "platform_instance_id",
            name="uq_cached_mission_platform",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    mission_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("cached_mission.id", ondelete="CASCADE"), nullable=False
    )
    platform_type: Mapped[enums.EnvironmentEnum | None] = mapped_column(
        SAEnum(enums.EnvironmentEnum), nullable=True
    )
    platform_instance_id: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    position: Mapped[int] = mapped_column(Integer)


class CachedMissionSensor(Base):
    __tablename__ = "cached_mission_sensor"
    __table_args__ = (
        UniqueConstraint("mission_id", "sensor_id", name="uq_cached_mission_sensor"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    mission_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("cached_mission.id", ondelete="CASCADE"), nullable=False
    )
    sensor_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("cached_sensor_catalog.id", ondelete="CASCADE"), index=True
    )
    platform_type: Mapped[enums.EnvironmentEnum | None] = mapped_column(
        SAEnum(enums.EnvironmentEnum), nullable=True
    )
    platform_instance_id: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    position: Mapped[int] = mapped_column(Integer)


    import os
from uuid import UUID
from sqlalchemy import delete, func
from app.models.nec.nec_models import CachedMissionPlatform, CachedMissionSensor


    async def _get_last_updated_map(self, nec_session: AsyncSession) -> dict[str, datetime | None]:
        row = await self._get_last_sync_log(nec_session)
        if row is None:
            return {key: None for key in NMDB_TO_NEC_MAPPING}

        timestamps = {
            key: getattr(row, cfg["sync_log_field"])
            for key, cfg in NMDB_TO_NEC_MAPPING.items()
        }
        # Never resume a partial mission snapshot from a timestamp-only checkpoint.
        if row.sync_status == SyncStatus.INTERRUPTED or os.getenv("NEC_FORCE_FULL_MISSIONS") == "1":
            timestamps["mission"] = None
        return timestamps


    async def _replace_mission_assignments(
        self,
        nec_session: AsyncSession,
        chunk: list[dict[str, Any]],
    ) -> None:
        """Replace complete assignment lists within the caller's mission transaction."""
        mission_ids = [UUID(str(row["id"])) for row in chunk]
        if len(set(mission_ids)) != len(mission_ids):
            raise ValueError("Duplicate mission in sync chunk")

        for key, child in (
            ("platform_instances", CachedMissionPlatform),
            ("sensors", CachedMissionSensor),
        ):
            table = child.__table__
            values: list[dict[str, Any]] = []
            for mission_id, parent in zip(mission_ids, chunk, strict=True):
                assignments = parent.get(key)
                if not isinstance(assignments, list):
                    raise ValueError(f"Expected a complete {key} array for mission {mission_id}")
                for position, item in enumerate(assignments):
                    if not isinstance(item, dict) or UUID(str(item["mission_id"])) != mission_id:
                        raise ValueError(f"Invalid {key} assignment for mission {mission_id}")

                    row = dict(item, id=UUID(str(item["id"])), mission_id=mission_id, position=position)
                    if child is CachedMissionSensor:
                        row["sensor_id"] = UUID(str(item["sensor_id"]))
                    else:
                        # These two fields can be null but must be in the response.
                        if not {"platform_type", "platform_instance_id"} <= item.keys():
                            raise ValueError(f"Incomplete platform assignment for mission {mission_id}")

                    normalized = await self._fix_datetime(child, row)
                    if normalized is None:
                        raise ValueError(f"Invalid {key} assignment for mission {mission_id}")
                    values.append(await self._fix_enum(child, normalized))

            # An explicit [] clears this collection even when values is empty.
            await nec_session.execute(delete(table).where(table.c.mission_id.in_(mission_ids)))
            if values:
                await nec_session.execute(insert(table), values)

                                stmt = insert(table).values(fixed)
                changes = {
                    col.name: stmt.excluded[col.name]
                    for col in table.columns if not col.primary_key
                }
                if model is CachedMission:
                    # The public mission response can omit audit fields.
                    for name in ("created_by", "updated_by"):
                        changes[name] = func.coalesce(stmt.excluded[name], table.c[name])

                upsert_stmt = stmt.on_conflict_do_update(
                    index_elements=[pk_col],
                    set_=changes,
                )
                await nec_session.execute(upsert_stmt)
                if model is CachedMission:
                    await self._replace_mission_assignments(nec_session, chunk)


                    from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


def upgrade() -> None:
    # The public API may omit created_by. Never invent an audit identity.
    op.alter_column("cached_mission", "created_by", existing_type=sa.String(255), nullable=True)

    # Reuse the existing enum that backs cached_sensor_catalog.platform_type.
    platform_type = postgresql.ENUM(name="environmentenum", create_type=False)
    for table, is_sensor in (
        ("cached_mission_platform", False),
        ("cached_mission_sensor", True),
    ):
        extras = (
            [
                sa.Column(
                    "sensor_id", postgresql.UUID(as_uuid=True),
                    sa.ForeignKey("cached_sensor_catalog.id", ondelete="CASCADE"), nullable=False,
                ),
                sa.UniqueConstraint("mission_id", "sensor_id", name="uq_cached_mission_sensor"),
            ]
            if is_sensor else
            [
                sa.UniqueConstraint(
                    "mission_id", "platform_type", "platform_instance_id",
                    name="uq_cached_mission_platform",
                ),
            ]
        )
        op.create_table(
            table,
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column(
                "mission_id", postgresql.UUID(as_uuid=True),
                sa.ForeignKey("cached_mission.id", ondelete="CASCADE"), nullable=False,
            ),
            sa.Column("platform_type", platform_type, nullable=True),
            sa.Column("platform_instance_id", sa.String(128), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=is_sensor),
            sa.Column("position", sa.Integer(), nullable=False),
            *extras,
        )
    op.create_index(
        "ix_cached_mission_sensor_sensor_id", "cached_mission_sensor", ["sensor_id"]
    )


def downgrade() -> None:
    # Fail before dropping assignment data if the old constraint is no longer valid.
    op.alter_column("cached_mission", "created_by", existing_type=sa.String(255), nullable=False)
    op.drop_table("cached_mission_sensor")
    op.drop_table("cached_mission_platform")