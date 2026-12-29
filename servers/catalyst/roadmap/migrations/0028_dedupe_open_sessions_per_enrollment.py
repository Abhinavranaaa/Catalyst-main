from django.db import migrations

# SESS-01 revision, migration step (2): the new one_open_session_per_enrollment
# constraint (next migration) requires at most one open row (READY or
# IN_PROGRESS at this point — GENERATING doesn't exist until the next
# migration) per enrollment. Rows with no enrollment (pre-MC-01 backfill
# window) are left alone — they predate the per-enrollment invariant and
# there's no enrollment to key a dedupe on.


def dedupe(apps, schema_editor):
    DailySession = apps.get_model('roadmap', 'DailySession')
    open_rows = (
        DailySession.objects
        .filter(status__in=['READY', 'IN_PROGRESS'], enrollment__isnull=False)
        .order_by('enrollment_id', '-generated_at')
    )

    seen_enrollments = set()
    stale_ids = []
    for row in open_rows:
        if row.enrollment_id in seen_enrollments:
            stale_ids.append(row.pk)
        else:
            seen_enrollments.add(row.enrollment_id)

    if stale_ids:
        DailySession.objects.filter(pk__in=stale_ids).update(status='SUPERSEDED')


def noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('roadmap', '0027_normalize_legacy_in_progress_claims'),
    ]

    operations = [
        migrations.RunPython(dedupe, noop),
    ]