class _LinkRemovals:
    """
    Handle explicit link deletions during TO_BE_REMOVED ingestion.

    Collect marked links separately from parent entities.
    Prevent marked links from being upserted.
    Preserve active links.
    Delete marked links before checking parent references.
    """

    def __init__(self) -> None:
        self.marked: dict[type[Any], set[str]] = {}
        self.active: set[tuple[type[Any], str]] = set()

    def _is_removal(
        self,
        node: etree._Element,
        models: Mapping[str, Any],
    ) -> bool:
        """
        Identify whether a link is marked for removal.
        """

        tag = etree.QName(node).localname
        model = models.get(tag)

        key = _field(node, "ObjectId")

        # Preserve active links.
        if _field(node, "ToBeRemoved").upper() not in {
            "TRUE",
            "1",
        }:
            if model is not None and key:
                self.active.add((model, key))

            return False

        # Validate the marked link.
        if not key:
            raise invalid(
                f"Missing ObjectId for a marked {tag} link."
            )

        if (
            model is None
            or not hasattr(model, "object_id")
            or not hasattr(model, "upload_id")
        ):
            raise invalid(
                f"Missing link model or identity mapping for {tag}."
            )

        # Collect the link's own ObjectId for deletion.
        self.marked.setdefault(model, set()).add(key)

        return True

    def prepare(
        self,
        data: bytes,
        registry: Any,
    ) -> bytes:
        """
        Collect links marked for deletion.

        Remove marked links from the XML passed to the
        normal ingestion handlers.

        Preserve the original uploaded XML.
        """

        root = parse_root(data)

        changed = False

        for name, group in (
            ("TechnicalRelations", registry.technical),
            ("TacticalRelations", registry.tactical),
        ):
            for container in root.iter("{*}" + name):
                models = group.get(name, {})

                if not isinstance(models, Mapping):
                    raise invalid(
                        f"Expected a relation mapping for {name}."
                    )

                for node in list(container):
                    if (
                        isinstance(node.tag, str)
                        and self._is_removal(node, models)
                    ):
                        container.remove(node)
                        changed = True

        return (
            etree.tostring(root, encoding="UTF-8")
            if changed
            else data
        )

    def apply(
        self,
        db: Session,
        upload_id: int,
        protected: set[Table],
    ) -> None:
        """
        Hard-delete explicitly marked links.

        Preserve links that also appear as active
        within the incoming upload.
        """

        for model, marked in self.marked.items():
            keys = sorted(
                key
                for key in marked
                if (model, key) not in self.active
            )

            if not keys:
                continue

            count = self._delete_links(
                db,
                model,
                keys,
                protected,
            )

            logger.info(
                "NRD link removal upload_id=%s "
                "model=%s requested=%d deleted=%d",
                upload_id,
                model.__name__,
                len(keys),
                count,
            )

    @staticmethod
    def _delete_links(
        db: Session,
        model: Any,
        keys: list[str],
        protected: set[Table],
    ) -> int:
        """
        Delete imported links using their own ObjectIds.

        Process records in batches to avoid large queries.
        """

        if model.__table__ in protected:
            raise invalid(
                "Link deletion would change another NRD section."
            )

        count = 0

        for start in range(0, len(keys), 1000):
            stmt = select(model).where(
                model.upload_id.is_not(None),
                model.object_id.in_(
                    keys[start : start + 1000]
                ),
            )

            with db.no_autoflush:
                for row in db.scalars(stmt):
                    db.delete(row)
                    count += 1

                if protected and db.deleted:
                    _protect_references(
                        db,
                        protected,
                    )

            db.flush()

        return count


class Changes:
    """
    Track incoming entities and apply the selected
    deletion policy after ingestion.
    """

    def __init__(
        self,
        mode: Mode | None,
    ) -> None:
        self.mode = mode

        # NEW: Track explicit link removals.
        self.links = _LinkRemovals()

        self.ids: dict[
            tuple[type[Any], int | None],
            set[str],
        ] = {}

        self.sections: set[str] = set()

    def rows(
        self,
        section: str,
        model: type[Any],
        elements: Iterable[etree._Element],
        dictionary_id: int | None = None,
    ) -> Iterable[etree._Element]:
        """
        Collect ObjectIds and determine which entities
        should proceed through normal ingestion.
        """

        if (section == "Dictionaries") != (
            dictionary_id is not None
        ):
            raise invalid(
                "Missing dictionary scope."
            )

        ids = self.ids.setdefault(
            (model, dictionary_id),
            set(),
        )

        for el in elements:
            key = _field(el, "ObjectId")

            if not key:
                raise invalid(
                    f"Missing ObjectId in {section}."
                )

            self.sections.add(section)

            marked = _field(
                el,
                "ToBeRemoved",
            ).upper() in {
                "TRUE",
                "1",
            }

            # Collect explicitly marked entities.
            if (
                self.mode == Mode.TO_BE_REMOVED
                and marked
            ):
                ids.add(key)
                continue

            # Collect incoming ObjectIds for comparison.
            if self.mode == Mode.MISSING_RECORD:
                ids.add(key)

            yield el

    def finish(
        self,
        db: Session,
        upload_id: int,
        protected: set[Table],
        *,
        registry: Any,
        files: list[tuple[str, bytes]],
    ) -> None:
        """
        Apply deletions after all XML files are processed.

        Delete marked links first.
        Check remaining active references.
        Delete eligible parent entities.
        """

        db.flush()

        # First ingestion or full EDB replacement.
        if self.mode is None:
            return

        # NEW: Delete marked links before parent checks.
        if self.mode == Mode.TO_BE_REMOVED:
            self.links.apply(
                db,
                upload_id,
                protected,
            )

        targets: list[Any] = []

        for (model, dictionary_id), ids in self.ids.items():
            if (
                not ids
                and self.mode == Mode.TO_BE_REMOVED
            ):
                continue

            scope = model.upload_id.is_not(None)

            if dictionary_id is not None:
                scope = scope & (
                    model.dictionary_type_id
                    == dictionary_id
                )

            # Compare existing and incoming ObjectIds.
            if self.mode == Mode.MISSING_RECORD:
                stored = set(
                    db.scalars(
                        select(model.object_id).where(
                            scope
                        )
                    )
                )

                if (
                    None in stored
                    or not ids.issubset(stored)
                ):
                    raise invalid(
                        "An incoming ObjectId "
                        "was not ingested."
                    )

                ids = stored - ids

            keys = list(ids)

            for start in range(0, len(keys), 1000):
                match = model.object_id.in_(
                    keys[start : start + 1000]
                )

                targets.extend(
                    db.scalars(
                        select(model).where(
                            scope,
                            match,
                        )
                    )
                )

        # Existing active-link protection.
        if (
            self.mode == Mode.TO_BE_REMOVED
            and targets
        ):
            targets = _unlinked_targets(
                db,
                targets,
                upload_id,
                registry,
                files,
            )

        # Delete only eligible entities.
        _remove_targets(
            db,
            targets,
            upload_id,
            protected,
        )


def ingest_validated(
    db: Session,
    upload_log: Any,
    files: list[tuple[str, bytes]],
    mode: Mode,
    *,
    is_edb: bool,
    registry: Any,
    extra: tuple[type[Any], ...],
    ingest: Any,
) -> dict[str, int]:
    """
    Ingest validated NRD XML or EDB content.

    Support initial ingestion, explicit removals,
    missing-record comparison and full EDB replacement.
    """

    if (
        not files
        or (not is_edb and len(files) != 1)
        or not upload_log.is_valid
    ):
        raise invalid(
            "Expected one valid XML or a validated EDB."
        )

    sections = (
        check_snapshot(
            files,
            registry,
            is_edb,
        )
        if mode == Mode.MISSING_RECORD
        else None
    )

    tables = content_tables(
        registry,
        upload_log.__table__,
        *extra,
    )

    existing = has_data(
        db,
        tables,
    )

    # Full EDB replacement.
    if (
        is_edb
        and mode == Mode.MISSING_RECORD
    ):
        logger.debug(
            "Full EDB replacement tables %s",
            sorted(
                table.fullname
                for table in tables
            ),
        )

        if existing:
            purge_nrd_data(
                db,
                tables,
            )

        existing = False

    # Disable deletion during initial ingestion.
    changes = Changes(
        mode if existing else None
    )

    totals: dict[str, int] = {}

    for _, data in files:

        # NEW: Collect explicitly marked links and
        # exclude them from normal relation upserts.
        if changes.mode == Mode.TO_BE_REMOVED:
            data = changes.links.prepare(
                data,
                registry,
            )

        counts = ingest(
            data,
            upload_log,
            db,
            changes,
        )

        for tag, count in counts.items():
            totals[tag] = (
                totals.get(tag, 0) + count
            )

    if (
        sections is not None
        and sections != changes.sections
    ):
        raise invalid(
            "The parser did not ingest "
            "all required sections."
        )

    protected = (
        _protected(
            registry,
            extra,
            changes.sections,
        )
        if not is_edb
        else set()
    )

    # Apply link removals and parent deletions.
    changes.finish(
        db,
        upload_log.id,
        protected,
        registry=registry,
        files=files,
    )

    return totals



