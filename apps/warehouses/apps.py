from django.apps import AppConfig


class WarehousesConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.warehouses'
    verbose_name = 'Depo ve Gişe'

    def ready(self):
        from django.db.models.signals import post_save

        from apps.stock_management.models import StockLedger
        from apps.warehouses.stock import on_ledger_entry
        post_save.connect(on_ledger_entry, sender=StockLedger, dispatch_uid='warehouse_stock_from_ledger')
