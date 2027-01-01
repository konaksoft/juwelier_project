"""Şube yönetimi. Şubeleri merkez mağazanın yöneticisi görür ve düzenler; açma, bağlama ve erişim verme platformundur."""
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST

from apps.accounts.models import Users, UserStoreAccess
from apps.accounts.store_context import choose_store, switchable_stores
from apps.activity_logs.views import write_log
from apps.banking.bank_views import get_bank_balance_qs
from apps.roles.decorators import MENU_STORE, has_menu
from apps.settings.models import StoreConfiguration
from apps.stock_management.models import StockSnapshot
from apps.store_transfers.models import StoreTransfer
from apps.stores.access import can_view_all_stores, platform_admin_required
from apps.stores.models import StoreModule, Stores
from apps.stores.services import open_default_accounts, sync_store_modules

ZERO = Decimal('0')
TYPES = ('BRANCH', 'MOBILE')
TEXTS = (('title', 255), ('branch_code', 20), ('phone', 30), ('email', 150), ('address', 500), ('postal_code', 10), ('city', 100))


class BranchError(Exception):
    pass


def _answer(view):
    """Kaydeden uçlar: hata metni 400 ile, başarı {'result': True} ile döner."""
    def wrapped(request, *args, **kwargs):
        try:
            with transaction.atomic():
                view(request, *args, **kwargs)
        except BranchError as error:
            return JsonResponse({'result': False, 'error_msg': str(error)}, status=400)
        return JsonResponse({'result': True})
    return login_required(require_POST(wrapped))


def _main(request, main_id):
    """Merkez mağaza: platform yönetimi hepsine, mağaza yöneticisi yalnız içinde bulunduğu merkeze erişir."""
    main = get_object_or_404(Stores, pk=main_id, is_deleted=False, parent_store__isnull=True)
    if can_view_all_stores(request.user):
        return main
    if main.pk != request.user.store_id:
        raise Http404
    if not has_menu(request.user, MENU_STORE):
        raise PermissionDenied
    return main


def branches_of(main):
    return Stores.objects.filter(parent_store=main, company_id=main.company_id, is_deleted=False).order_by('title')


def _branch(request, branch_id):
    branch = get_object_or_404(Stores.objects.select_related('parent_store'), pk=branch_id, is_deleted=False,
                               parent_store__isnull=False)
    main = _main(request, branch.parent_store_id)
    if branch.company_id != main.company_id:
        raise Http404
    return main, branch


def staff_of(store):
    """Mağazada çalışanlar ve başka mağazadan erişimi olanlar."""
    return (Users.objects.filter(Q(store=store) | Q(store_accesses__store=store, store_accesses__is_active=True),
                                 is_active=True).exclude(is_deleted=True).exclude(is_superuser=True).distinct())


def _fill(branch, data):
    """Formdaki alanları şubeye yazar."""
    for name, limit in TEXTS:
        if name in data:
            setattr(branch, name, data[name].strip()[:limit] or None)
    if not branch.title:
        raise BranchError(_('Şube adı boş olamaz.'))
    others = Stores.objects.exclude(pk=branch.pk)
    if branch.branch_code and others.filter(branch_code__iexact=branch.branch_code).exists():
        raise BranchError(_('Bu şube kodu kullanılıyor.'))
    if branch.email and others.filter(email__iexact=branch.email).exists():
        raise BranchError(_('Bu e-posta başka bir mağazada kayıtlı.'))
    branch.allows_inbound_transfer = data.get('allows_inbound_transfer') == '1'
    branch.transfer_auto_approve = data.get('transfer_auto_approve') == '1'


def _join(main, branch, kind):
    """Mağazayı merkeze bağlar ve merkezin yöneticilerine şubeye girme izni verir."""
    if kind not in TYPES:
        raise BranchError(_('Şube tipi geçersiz.'))
    if main.company_id is None:
        raise BranchError(_('Merkez mağazanın firması yok. Önce mağazayı bir firmaya bağlayın.'))
    if (branch.pk == main.pk or branch.company_id != main.company_id or branch.parent_store_id
            or branch.child_branches.exists()):
        raise BranchError(_('Bu mağaza şube olarak bağlanamaz.'))
    branch.parent_store, branch.branch_type = main, kind
    branch.save(update_fields=['parent_store', 'branch_type'])
    managers = Users.objects.filter(
        store=main, is_active=True, role__is_active=True, role__is_deleted=False,
        role__roledetail__permission__code=MENU_STORE, role__roledetail__status=True)
    for user in managers.exclude(is_deleted=True).distinct():
        _give_access(user, branch, None)


def _give_access(user, branch, giver):
    UserStoreAccess.objects.update_or_create(
        user=user, store=branch, defaults={'is_active': True, 'is_primary': False, 'granted_by': giver})


@login_required
@require_GET
def index(request, main_id=None):
    if main_id is None:
        store = request.user.store
        if store is None:
            return redirect('stores:index')
        if store.parent_store_id:  # şubedeyken yönetim merkezden yapılır
            home = switchable_stores(request.user).filter(pk=store.parent_store_id).first()
            return render(request, 'management/stores/branches.html', {'main': None, 'home': home})
        main_id = store.pk
    main = _main(request, main_id)
    stores = [main, *branches_of(main)]
    pending = dict(StoreTransfer.objects.filter(destination_store__in=stores, status=StoreTransfer.Status.IN_TRANSIT)
                   .order_by().values_list('destination_store').annotate(Count('pk')))
    grams = dict(StockSnapshot.objects.filter(store__in=stores, product__is_deleted=False)
                 .order_by().values_list('store').annotate(Sum('stock_gram')))
    reachable = set(switchable_stores(request.user).values_list('pk', flat=True))
    for store in stores:
        store.staff_count, store.pending = staff_of(store).count(), pending.get(store.pk, 0)
        store.gram, store.can_enter = grams.get(store.pk) or ZERO, store.pk in reachable
    platform = can_view_all_stores(request.user)
    return render(request, 'management/stores/branches.html', {
        'main': main, 'stores': stores, 'platform': platform,
        'candidates': Stores.objects.filter(company_id=main.company_id, parent_store__isnull=True, is_deleted=False,
                                            child_branches__isnull=True).exclude(pk=main.pk).order_by('title')
        if platform and main.company_id else [],
    })


@login_required
@require_GET
def detail(request, branch_id):
    main, branch = _branch(request, branch_id)
    stock = StockSnapshot.objects.filter(store=branch, product__is_deleted=False).exclude(
        stock_gram=0, stock_pieces=0).select_related('product')
    groups = {}
    for row in stock:
        group = groups.setdefault(row.product.get_material_type_display(), {'gram': ZERO, 'pieces': 0})
        group['gram'] += row.stock_gram or ZERO
        group['pieces'] += row.stock_pieces or 0
    accounts = list(get_bank_balance_qs(branch).filter(is_active=True).order_by('account_type', 'name'))
    for account in accounts:
        account.balance = account.total_in - account.total_out
    transfers = StoreTransfer.objects.filter(Q(source_store=branch) | Q(destination_store=branch)).select_related(
        'source_store', 'destination_store').order_by('-created_on')[:50]
    staff = list(staff_of(branch).select_related('role', 'store').order_by('first_name', 'username'))
    platform = can_view_all_stores(request.user)
    return render(request, 'management/stores/branch.html', {
        'main': main, 'branch': branch, 'platform': platform, 'groups': groups, 'accounts': accounts,
        'products': stock.order_by('-stock_gram')[:30], 'transfers': transfers, 'staff': staff,
        'can_enter': switchable_stores(request.user).filter(pk=branch.pk).exists(),
        'people': Users.objects.filter(store__company_id=main.company_id, is_active=True)
        .exclude(is_deleted=True).exclude(pk__in=[user.pk for user in staff]).order_by('first_name', 'username')
        if platform else [],
    })


@_answer
def edit(request, branch_id):
    _main_store, branch = _branch(request, branch_id)
    _fill(branch, request.POST)
    branch.save(update_fields=[name for name, _limit in TEXTS] + ['allows_inbound_transfer', 'transfer_auto_approve'])
    write_log(request, 'Şubeler', f'{branch.title} şubesi düzenlendi.')


@_answer
def toggle(request, branch_id):
    _main_store, branch = _branch(request, branch_id)
    branch.is_branch_active = request.POST.get('active') == '1'
    branch.save(update_fields=['is_branch_active'])
    write_log(request, 'Şubeler', f"{branch.title} şubesi {'açıldı' if branch.is_branch_active else 'kapatıldı'}.")


@platform_admin_required
def _add(request, main_id):
    from apps.stores.views import _add_protected_products_to_inventory, _generate_unique_store_id
    main = _main(request, main_id)
    branch = Stores(store_id=_generate_unique_store_id(), company=main.company, package=main.package,
                    country=main.country, status=main.status, demo_expires_at=main.demo_expires_at,
                    is_active=main.is_active)
    _fill(branch, request.POST)
    branch.save()
    config = StoreConfiguration.objects.filter(store=main).values('language_code', 'timezone_code').first()
    if config:
        StoreConfiguration.objects.filter(store=branch).update(**config)
    _add_protected_products_to_inventory(branch)
    open_default_accounts(branch)
    sync_store_modules(branch, StoreModule.objects.filter(store=main).values_list('module_id', flat=True))
    _join(main, branch, request.POST.get('branch_type'))
    write_log(request, 'Şubeler', f'{main.title} merkezine {branch.title} şubesi açıldı.')


@platform_admin_required
def _attach(request, main_id):
    main = _main(request, main_id)
    branch = Stores.objects.filter(pk=request.POST.get('store') or None, is_deleted=False).first()
    if branch is None:
        raise BranchError(_('Mağaza bulunamadı.'))
    _join(main, branch, request.POST.get('branch_type'))
    write_log(request, 'Şubeler', f'{branch.title} mağazası {main.title} merkezine bağlandı.')


@platform_admin_required
def _detach(request, branch_id):
    main, branch = _branch(request, branch_id)
    if StoreTransfer.objects.filter(Q(source_store=branch) | Q(destination_store=branch),
                                    status=StoreTransfer.Status.IN_TRANSIT).exists():
        raise BranchError(_('Yolda transfer varken şube ayrılamaz.'))
    branch.parent_store, branch.branch_type = None, 'MAIN'
    branch.save(update_fields=['parent_store', 'branch_type'])
    UserStoreAccess.objects.filter(store=branch).exclude(user__store=branch).update(is_active=False)
    write_log(request, 'Şubeler', f'{branch.title} şubesi {main.title} merkezinden ayrıldı.')


@platform_admin_required
def _access(request, branch_id):
    """Firmanın bir kullanıcısına şubeye girme izni verir ya da izni kaldırır."""
    main, branch = _branch(request, branch_id)
    number = request.POST.get('user') or ''
    user = Users.objects.filter(pk=number, store__company_id=main.company_id).first() if number.isdigit() else None
    if user is None or user.store_id == branch.pk:
        raise BranchError(_('Kullanıcı bulunamadı.'))
    if request.POST.get('active') == '1':
        _give_access(user, branch, request.user)
    else:
        UserStoreAccess.objects.filter(user=user, store=branch).update(is_active=False)
    write_log(request, 'Şubeler', f"{user.username}: {branch.title} erişimi "
                                  f"{'verildi' if request.POST.get('active') == '1' else 'kaldırıldı'}.")


add, attach, detach, access = (_answer(view) for view in (_add, _attach, _detach, _access))


@login_required
@require_POST
def switch(request):
    """Üst çubuktaki şube seçimi."""
    store = next((store for store in switchable_stores(request.user) if str(store.pk) == request.POST.get('store')), None)
    if store is None:
        return JsonResponse({'result': False, 'error_msg': _('Bu şubeye erişiminiz yok.')}, status=403)
    return choose_store(JsonResponse({'result': True}), request.user, store)
