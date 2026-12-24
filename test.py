def _owners(log: Table) -> dict[Table, ForeignKey]:
    """
    Discover explicitly configured parent-child
    ownership relationships from SQLAlchemy metadata.
    """

    owners: dict[Table, ForeignKey] = {}

    for child in log.metadata.tables.values():
        for fk in child.foreign_keys:

            if fk.info.get("nrd_owned") is not True:
                continue

            if (
                child in owners
                or fk.constraint is None
                or len(fk.constraint.elements) != 1
            ):
                raise _unsafe(
                    f"Expected one simple ownership FK "
                    f"on {child.fullname}."
                )

            owners[child] = fk

    return owners


def _ordered_tables(
    roots: set[Table],
    owners: dict[Table, ForeignKey],
    forbidden: set[Table],
) -> tuple[Table, ...]:
    """
    Discover nested child tables and determine
    their foreign-key dependency order.
    """

    selected = roots.copy()

    while True:
        added = {
            child
            for child, fk in owners.items()
            if fk.column.table in selected
        } - selected

        if not added:
            break

        selected.update(added)

    if selected & forbidden:
        raise _unsafe(
            "NRD ownership crosses the protected upload scope."
        )

    graph: TopologicalSorter[Table] = TopologicalSorter()

    for table in sorted(selected, key=lambda t: t.fullname):

        parents = {
            fk.column.table
            for fk in table.foreign_keys
        } & selected

        graph.add(
            table,
            *sorted(
                parents,
                key=lambda t: t.fullname,
            ),
        )

    try:
        return tuple(graph.static_order())

    except CycleError as exc:
        raise _unsafe(
            "Cyclic NRD foreign keys require explicit handling."
        ) from exc




def _delete_plan(
    log: Table,
    current_upload_id: int,
    roots: set[Table],
    forbidden: set[Table],
) -> dict[Table, ColumnElement[bool]]:
    """
    Generate deletion filters for parent
    and nested child tables.
    """

    owners = _owners(log)

    ordered = _ordered_tables(
        roots,
        owners,
        forbidden,
    )

    old_ids = select(log.c.id).where(
        log.c.id != current_upload_id
    )

    plan: dict[Table, ColumnElement[bool]] = {}

    for table in ordered:

        fk = owners.get(table)

        # Root entities identified by upload_id
        if fk is None:

            if "upload_id" not in table.c:
                raise _unsafe(
                    f"No approved ownership path "
                    f"for {table.fullname}."
                )

            plan[table] = table.c.upload_id.in_(old_ids)

            continue

        # Nested child entities
        parent = fk.column.table

        if parent not in plan:
            raise _unsafe(
                f"Owner of {table.fullname} "
                f"is outside this replacement."
            )

        parent_keys = select(fk.column).where(
            plan[parent]
        )

        predicate: ColumnElement[bool] = (
            fk.parent.in_(parent_keys)
        )

        # Additional ownership verification
        # when the child also has upload_id
        if "upload_id" in table.c:
            predicate = (
                predicate
                & table.c.upload_id.in_(old_ids)
            )

        plan[table] = predicate

    return plan



def _check_delete_actions(
    db: Session,
    plan: dict[Table, ColumnElement[bool]],
) -> None:
    """
    Prevent database-driven modifications to
    unselected or partially selected tables.
    """

    conn = db.connection()

    if conn.dialect.name != "postgresql":
        raise _unsafe(
            "This NRD replacement requires "
            "PostgreSQL foreign key checks."
        )

    preparer = conn.dialect.identifier_preparer

    names: dict[str, Table] = {}

    for table in plan:

        schema = conn.schema_for_object(table)

        name = preparer.format_table(
            table,
            use_schema=False,
        )

        if schema is not None:
            name = (
                f"{preparer.quote_schema(schema)}."
                f"{name}"
            )

        names[name] = table

    for key, child_name in conn.execute(
        _MUTATING_FKS,
        {"tables": list(names)},
    ):

        if key is None:
            raise _unsafe(
                f"Database delete action could change "
                f"unselected table {child_name}."
            )

        table = names[key]

        outside = (
            select(1)
            .select_from(table)
            .where(plan[table].is_not(True))
            .limit(1)
        )

        if db.scalar(outside) is not None:
            raise _unsafe(
                f"Database delete action could change "
                f"retained rows in {child_name}."
            )




def clear_previous_nrd(
    db: Session,
    upload_log_model: type[Any],
    current_upload_id: int,
    tables: set[Table],
    *,
    protected: set[Table] | frozenset[Table] = frozenset(),
    standalone_links: frozenset[Table] = frozenset(),
) -> None:
    """
    Clear previous NRD content dynamically.

    Discover owned child entities.
    Resolve foreign-key dependencies.
    Delete child records before parent records.
    Preserve upload history.
    """

    log = _table(upload_log_model)

    if not tables or any(
        t.metadata is not log.metadata
        for t in tables
    ):
        raise _unsafe(
            "Select NRD roots from the upload log's "
            "SQLAlchemy metadata."
        )

    if standalone_links:
        raise _unsafe(
            "Use ownership FKs for link rows. "
            "Unfiltered deletes are disabled."
        )

    if (
        current_upload_id is None
        or db.get(
            upload_log_model,
            current_upload_id,
        ) is None
    ):
        raise _unsafe(
            "Create and flush the new upload log first."
        )

    # Discover entities and build deletion conditions
    plan = _delete_plan(
        log,
        current_upload_id,
        tables,
        set(protected) | {log},
    )

    # Verify PostgreSQL cascade dependencies
    _check_delete_actions(db, plan)

    # Delete deepest child records first
    for table in reversed(plan):

        db.execute(
            table.delete().where(
                plan[table]
            )
        )

    # Verify the selected root tables are cleared
    if any(
        db.scalar(
            select(1)
            .select_from(t)
            .limit(1)
        ) is not None
        for t in tables
    ):
        raise _unsafe(
            "Unexpected rows remain in a replacement root."
        )


