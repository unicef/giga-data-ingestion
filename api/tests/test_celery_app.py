from data_ingestion.celery import celery


def test_finalize_signal_handlers_do_not_fail():
    responses = celery.on_after_finalize.send(sender=celery)

    assert [r for _, r in responses if isinstance(r, Exception)] == []


def test_scheduled_tasks_are_registered():
    celery.loader.import_default_modules()

    scheduled = {entry["task"] for entry in celery.conf.beat_schedule.values()}
    assert scheduled
    assert scheduled <= set(celery.tasks)
