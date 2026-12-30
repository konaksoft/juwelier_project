"""Yüklenen dosyaların adresleri (/media/...).

Kimlik, imza, sözleşme, rapor, yedek ve destek eki gibi kişiye özel klasörler yalnız yetkili
oturuma verilir. Diğerleri (ürün görseli, logo) herkese açıktır; canlıda onları web sunucusu dağıtır.

Canlıda PRIVATE_FOLDERS altındaki adresler web sunucusundan doğrudan verilmemeli, Django'ya
yönlendirilmelidir; aksi halde buradaki denetim çalışmaz.
"""
import posixpath
import secrets

from django.conf import settings
from django.core.cache import cache
from django.db.models import Q
from django.http import Http404
from django.views.static import serve

from apps.stores.access import can_view_all_stores, scope_to_store

PRIVATE_FOLDERS = (
    'customers/identity/', 'contract_signatures/', 'signed_contracts/', 'companybackups/',
    'reports/', 'supports/', 'requests/', 'crm/', 'tmp/', 'customer_orders/',
)
INLINE_EXTENSIONS = ('.pdf', '.png', '.jpg', '.jpeg', '.webp', '.gif')
REPORT_OWNER_SECONDS = 24 * 60 * 60


def with_random_suffix(filename):
    """Dosya adını tahmin edilemez yapar: rapor.pdf -> rapor_3f9c….pdf"""
    stem, ext = posixpath.splitext(filename)
    return f'{stem}_{secrets.token_hex(8)}{ext}'


def remember_report_owner(task_id, user):
    cache.set(f'report_owner_{task_id}', user.pk, REPORT_OWNER_SECONDS)


def is_report_owner(task_id, user):
    return can_view_all_stores(user) or cache.get(f'report_owner_{task_id}') == user.pk


def _may_open(path, user):
    from apps.customer_orders.models import CustomerOrderItem
    from apps.customers.models import Customers
    from apps.dashboard.models import GeneratedReports
    from apps.definitions.contracts.models import ContractProcess
    from apps.supports.models import RequestMessage

    if can_view_all_stores(user):
        return True
    folder = path.lower()
    if folder.startswith('customers/identity/'):
        customers = Customers.objects.filter(Q(identification_front_image=path) | Q(identification_back_image=path))
        return scope_to_store(customers, user).exists()
    if folder.startswith('customer_orders/'):
        return CustomerOrderItem.objects.filter(image=path, order__store_id=user.store_id).exists()
    if folder.startswith('contract_signatures/'):
        company_id = getattr(user.store, 'company_id', None)
        return company_id is not None and ContractProcess.objects.filter(
            signature_image=path, company_id=company_id).exists()
    if folder.startswith('reports/'):
        report = GeneratedReports.objects.filter(file=path).first()
        return report is not None and is_report_owner(report.task_id, user)
    if folder.startswith(('supports/', 'requests/')):
        return RequestMessage.objects.filter(attachment=path, request__personel_request=user).exists()
    return False


def media_file(request, path):
    path = posixpath.normpath(path.replace('\\', '/')).lstrip('/')
    if not path.lower().startswith(PRIVATE_FOLDERS):
        if not settings.DEBUG:
            raise Http404
        return serve(request, path, document_root=settings.MEDIA_ROOT)

    if not request.user.is_authenticated or not _may_open(path, request.user):
        raise Http404
    response = serve(request, path, document_root=settings.MEDIA_ROOT)
    response['Cache-Control'] = 'private, no-store'
    if not path.lower().endswith(INLINE_EXTENSIONS):
        response['Content-Disposition'] = 'attachment'
    return response
