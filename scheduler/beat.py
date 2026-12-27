from api.app.interfaces.queue import app

app.conf.beat_schedule = {
    "retention": {"task": "hub.jobs.retention", "schedule": 86400.0},
    "dispatch": {"task": "hub.jobs.dispatch", "schedule": 5.0},
    "renew-watches": {"task": "hub.jobs.renew_watches", "schedule": 3600.0},
    "observe-mail": {"task": "hub.jobs.schedule_sync", "schedule": 45.0},
}
