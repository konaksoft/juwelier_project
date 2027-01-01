"""Geçmiş toptan işlemlere ve cari hareketlerine fiş kaydı açar; hiçbir tutar değişmez."""
from django.db import migrations
from django.db.models import Min


def forwards(apps, schema_editor):
    Process = apps.get_model('process', 'Process')
    Receipt = apps.get_model('process', 'WholesaleReceipt')
    Ledger = apps.get_model('suppliers', 'SupplierLedger')
    from apps.process.wholesale_receipt import kind_from_process_no

    seen, rows = set(), []
    groups = {}
    for p in (Process.objects.filter(process_type='WHOLESALE', store__isnull=False)
              .exclude(process_no__isnull=True).exclude(process_no='').order_by('date')
              .values('process_no', 'store_id', 'supplier_id', 'employee_id', 'is_status', 'is_deleted',
                      'date', 'product_id').iterator()):
        groups.setdefault((p['store_id'], p['process_no']), []).append(p)
    for (store_id, no), items in groups.items():
        live = [i for i in items if not i['is_deleted'] and i['is_status'] != 'CANCELED']
        if not live:
            # Hiç tamamlanmadan silinmiş sepet satırı fiş değildir; tedarikçisi yoktur.
            if not any(i['supplier_id'] for i in items):
                continue
            status = 'CANCELED'
        elif any(i['is_status'] == 'IN_PROGRESS' for i in live):
            status = 'DRAFT'
        else:
            status = 'PARTIAL' if any(i['supplier_id'] for i in items if i not in live) else 'COMPLETED'
        rows.append(Receipt(
            process_no=no, store_id=store_id, status=status,
            supplier_id=next((i['supplier_id'] for i in items if i['supplier_id']), None),
            employee_id=items[0]['employee_id'], created_at=items[0]['date'],
            kind='GOODS' if any(i['product_id'] for i in items) else 'PAYMENT',
            is_legacy=status != 'DRAFT'))
        seen.add((store_id, no))

    ledger = (Ledger.objects.filter(supplier__store__isnull=False).exclude(transaction_type='REVRS')
              .values('process_no', 'supplier__store_id', 'supplier_id')
              .annotate(first=Min('created_on')).order_by('first'))
    active = set(Ledger.objects.filter(is_active=True).values_list('supplier__store_id', 'process_no'))
    canceled = set(Ledger.objects.filter(transaction_type='REVRS').values_list('supplier__store_id', 'process_no'))
    for g in ledger:
        key = (g['supplier__store_id'], g['process_no'])
        if key in seen:
            continue
        seen.add(key)
        rows.append(Receipt(
            process_no=key[1], store_id=key[0], supplier_id=g['supplier_id'], created_at=g['first'],
            kind=kind_from_process_no(key[1]), is_legacy=True,
            status='CANCELED' if key in canceled and key not in active else 'COMPLETED'))
    Receipt.objects.bulk_create(rows, batch_size=500)


class Migration(migrations.Migration):
    dependencies = [
        ('process', '0004_wholesale_receipt'),
        ('suppliers', '0001_initial'),
    ]
    operations = [migrations.RunPython(forwards, migrations.RunPython.noop)]
