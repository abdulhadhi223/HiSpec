async def upload_edb(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    force: bool = Query(False),
    deletion_mode: EntityDeletionMode = Query(
        EntityDeletionMode.TO_BE_REMOVED,
        description=(
            "to_be_removed removes explicitly marked entities. "
            "missing_record replaces all existing NRD data."
        ),
    ),
    db: Session = Depends(get_db),
) -> list[UploadResponse]:

    results = await UploadService.process_edb_upload(
        file,
        db,
        force,
        deletion_mode=deletion_mode,
    )

    if any(r.is_valid and not r.duplicate for r in results):
        background_tasks.add_task(
            dirty_detection.run_dirty_cleanup_background
        )

    return results


for tag, handler in mappings:
    for el in _fa(technical, tag):
        if delete_if_marked(
            db,
            TECHNICAL_MODELS[tag],
            el,
            deletion_mode,
        ):
            continue

        handler(db, el, upload_id)
        counts[tag] = counts.get(tag, 0) + 1


if deletion_mode == EntityDeletionMode.MISSING_RECORD:
    clear_previous_nrd(
        db,
        NrdUploadLog,
        upload_log.id,
        CONTENT_TABLES,
    )


old_ids = select(NrdUploadLog.id).where(
    NrdUploadLog.id != upload_log.id
)