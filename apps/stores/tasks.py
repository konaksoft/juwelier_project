"""Mağaza görevleri: süresi dolan demo mağazaları EXPIRED yapar."""
from celery import shared_task


@shared_task(name='stores.expire_demo_stores')
def expire_demo_stores_task():
    """Saatlik: bitiş tarihi geçmiş DEMO mağazalar EXPIRED olur (idempotent)."""
    from apps.stores.services import expire_demo_stores
    return expire_demo_stores()
