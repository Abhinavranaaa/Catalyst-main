from django.db import migrations

# SESS-01 revision, migration step (1): legacy IN_PROGRESS rows predate the
# GENERATING status — every one of them was actually a generation claim
# (claim_generation_slot used to set IN_PROGRESS, not a "student started"
# marker; nothing in the old code ever set IN_PROGRESS for that). Normalize
# before the dedupe step below runs, so a stale empty claim can't win
# "keep latest" and end up blocking its enrollment forever as an open row.


def normalize(apps, schema_editor):
    DailySession = apps.get_model('roadmap', 'DailySession')
    DailySession.objects.filter(status='IN_PROGRESS', payload_json={}).update(status='SUPERSEDED')
    DailySession.objects.filter(status='IN_PROGRESS').exclude(payload_json={}).update(status='READY')


def noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('roadmap', '0026_dailysession_available_on_dailysession_session_date_and_more'),
    ]

    operations = [
        migrations.RunPython(normalize, noop),
    ]