from django.core.management.base import BaseCommand

from payments.constants import PLAN_DEFINITIONS, PLAN_ENTITLEMENTS
from payments.models import Plan, PlanEntitlement


class Command(BaseCommand):
    help = (
        "PAY-08: idempotently record Plan + PlanEntitlement rows for the given "
        "mode from PLAN_DEFINITIONS/PLAN_ENTITLEMENTS. These plans already exist "
        "on Razorpay — this command never calls the Razorpay create-plan API, it "
        "only stores the known razorpay_plan_id for this mode and wires up "
        "entitlements. A plan_key with no id configured for --mode is skipped."
    )

    def add_arguments(self, parser):
        parser.add_argument("--mode", choices=["test", "live"], required=True)

    def handle(self, *args, **options):
        mode = options["mode"]

        for plan_key, definition in PLAN_DEFINITIONS.items():
            razorpay_plan_id = definition["razorpay_plan_id"].get(mode)
            if not razorpay_plan_id:
                self.stdout.write(self.style.WARNING(
                    f"Skipping {plan_key} — no razorpay_plan_id configured for mode={mode}"
                ))
                continue

            plan, created = Plan.objects.update_or_create(
                plan_key=plan_key,
                mode=mode,
                defaults={
                    "razorpay_plan_id": razorpay_plan_id,
                    "name": definition["name"],
                    "amount_paise": definition["amount_paise"],
                    "currency": definition["currency"],
                    "period": definition["period"],
                    "interval": definition["interval"],
                    "is_active": True,
                },
            )
            self.stdout.write(self.style.SUCCESS(
                f"Plan {'created' if created else 'updated'}: {plan_key} ({mode}) -> {razorpay_plan_id}"
            ))

            for entitlement_key in PLAN_ENTITLEMENTS.get(plan_key, []):
                _, ent_created = PlanEntitlement.objects.get_or_create(
                    plan=plan, entitlement_key=entitlement_key,
                )
                if ent_created:
                    self.stdout.write(self.style.SUCCESS(f"  + entitlement {entitlement_key}"))