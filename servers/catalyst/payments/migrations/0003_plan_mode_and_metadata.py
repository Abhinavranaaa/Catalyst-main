from django.db import migrations, models


# PAY-08: Plan gains plan_key/mode (Razorpay plan ids differ per mode, and a
# plan can't be edited after creation, so the same logical plan gets one row
# per mode) plus amount_paise/currency/period/interval (PAY-09 needs these;
# amount_paise replaces the old Decimal `price` as the source of truth since
# Razorpay's API and webhooks are paise-denominated).
#
# Backfill assumption: any Plan rows that exist before this migration predate
# seed_plans/PAY-08 entirely (the only prior writer was seed_test_subscription,
# a test-only placeholder) — so they're backfilled as mode="test" with
# plan_key copied from their razorpay_plan_id (unique, so safe as a fallback
# key) and amount_paise derived from the old price field.

def backfill_plan_metadata(apps, schema_editor):
    Plan = apps.get_model('payments', 'Plan')
    for plan in Plan.objects.all():
        plan.plan_key = plan.plan_key or plan.razorpay_plan_id
        plan.mode = plan.mode or 'test'
        if plan.amount_paise is None:
            plan.amount_paise = int(round((plan.price or 0) * 100))
        plan.save(update_fields=['plan_key', 'mode', 'amount_paise'])


def noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('payments', '0002_processedwebhookevent'),
    ]

    operations = [
        migrations.AddField(
            model_name='plan',
            name='plan_key',
            field=models.CharField(max_length=100, null=True, blank=True),
        ),
        migrations.AddField(
            model_name='plan',
            name='mode',
            field=models.CharField(
                max_length=10,
                choices=[('test', 'Test'), ('live', 'Live')],
                null=True, blank=True,
            ),
        ),
        migrations.AddField(
            model_name='plan',
            name='amount_paise',
            field=models.PositiveIntegerField(null=True, blank=True),
        ),
        migrations.AddField(
            model_name='plan',
            name='currency',
            field=models.CharField(max_length=3, default='INR'),
        ),
        migrations.AddField(
            model_name='plan',
            name='period',
            field=models.CharField(max_length=20, default='monthly'),
        ),
        migrations.AddField(
            model_name='plan',
            name='interval',
            field=models.PositiveIntegerField(default=1),
        ),
        migrations.RunPython(backfill_plan_metadata, noop),
        migrations.AlterField(
            model_name='plan',
            name='plan_key',
            field=models.CharField(max_length=100),
        ),
        migrations.AlterField(
            model_name='plan',
            name='mode',
            field=models.CharField(max_length=10, choices=[('test', 'Test'), ('live', 'Live')]),
        ),
        migrations.AlterField(
            model_name='plan',
            name='amount_paise',
            field=models.PositiveIntegerField(),
        ),
        migrations.AlterUniqueTogether(
            name='plan',
            unique_together={('plan_key', 'mode')},
        ),
        migrations.RemoveField(
            model_name='plan',
            name='price',
        ),
    ]