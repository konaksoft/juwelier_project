from django.apps import AppConfig
from django.db import transaction
from django.db.models.signals import post_save


def _process_saved(instance, raw=False, **kwargs):
    if raw or instance.transaction_type != 'PURCHASE' or instance.is_status != 'CANCELED':
        return
    from apps.customer_orders.procurement import on_purchase_canceled
    with transaction.atomic():
        on_purchase_canceled(instance)


class CustomerOrdersConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.customer_orders'

    def ready(self):
        post_save.connect(_process_saved, sender='process.Process', dispatch_uid='customer_orders_purchase_canceled')
