# FILE: apps/stores/services.py
from decimal import Decimal, ROUND_HALF_UP
from django.utils.translation import gettext as _kpt, override
from django.db import transaction
from apps.products.models import Products
from apps.stores.access import price_products
from apps.stores.models import StorePriceCache, Stores, StoreModule
from apps.crm.packages.models import SaaSModule, PackagePermissionMatrix

def open_default_accounts(store):
    """Yeni mağazanın nakit, banka ve kart kasası; kasasız mağaza ödeme alamaz. Kasası olana dokunmaz."""
    from apps.banking.models import BankAccount
    from apps.settings.models import StoreConfiguration
    if BankAccount.objects.filter(store=store).exists():
        return
    config = StoreConfiguration.objects.filter(store=store).first()
    with override(config.language_code if config else None):
        names = (('CASH', _kpt('Nakit Kasa')), ('BANK', _kpt('Banka Hesabı')), ('POS', _kpt('POS Kasası')))
    for account_type, name in names:
        BankAccount.objects.create(store=store, name=name, account_type=account_type,
                                   currency=(config and config.primary_currency) or 'EUR')


def round2(v: Decimal) -> Decimal:
    return (v or Decimal('0')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
from decimal import Decimal, ROUND_HALF_UP

def round3(v: Decimal) -> Decimal:
    return (v or Decimal('0')).quantize(Decimal('0.001'), rounding=ROUND_HALF_UP)

def compute_store_has_tl(store, use_cache: bool = True):
    """
    Has Altın 24 Ayar ürününün global EUR alış/satış fiyatlarını döndürür.
    Mağazanın marjı ya da elle girdiği has kuru uygulanmış döner.
    """
    has_prod = price_products(store).filter(name__iexact='Has Altın 24 Ayar').first()
    base_buy = Decimal(has_prod.buy_price_eur or 0) if has_prod else Decimal('0')
    base_sale = Decimal(has_prod.sale_price_eur or 0) if has_prod else Decimal('0')
    # Almanya: "Has Altın 24 Ayar" ürünü yoksa/fiyatı boşsa Kitco spot (€/gr)
    if base_sale <= 0:
        from apps.live_board.services.kitco_price import kitco_gold_per_gram
        base_buy, base_sale = kitco_gold_per_gram('EUR')
    from apps.stores.gold_rate import store_gold_rate
    base_buy, base_sale = store_gold_rate(store, base_buy, base_sale)
    return round2(base_buy), round2(base_sale)

def update_store_has_cache_for_all_stores():
    stores = Stores.objects.filter(is_deleted=False)
    for s in stores:
        update_store_has_cache(s)


def update_store_has_cache(store):
    buy, sale = compute_store_has_tl(store, use_cache=False)
    StorePriceCache.objects.update_or_create(store=store, defaults={'has_buy_eur': buy, 'has_sale_eur': sale})


# ─────────────────────────────────────────────────────────
#  Faz 12.3: Store Efektif Yetki Havuzu Servisleri
# ─────────────────────────────────────────────────────────

def get_store_effective_permission_ids(store):
    """
    Bir mağazanın efektif (birleşik) yetki havuzunu döndürür.

    Hesaplama mantığı (ADDİTİVE UNION):
        Efektif Yetkiler = Çekirdek Modül Yetkileri
                           ∪ Paket Yetkileri (varsa)
                           ∪ Mağaza Modül Yetkileri (StoreModule)

    1. Çekirdek Modül Yetkileri:
       is_core=True olan modüllerin yetkileri her zaman dahildir.

    2. Paket Yetkileri (opsiyonel):
       Eğer mağazanın paketi varsa, PackagePermissionMatrix(available=True)
       kayıtlarının permission_id değerleri toplanır.

    3. Mağaza Modül Yetkileri:
       StoreModule üzerinden mağazaya atanmış modüller tespit edilir.
       Her modülün collect_all_permissions() sonucu (bağımlılıklar dahil)
       toplanır. Paketsiz mağazalarda bu tek yetki kaynağıdır.

    4. Üç kümenin birleşimi (union) döndürülür.

    Parametreler:
        store: apps.stores.models.Stores instance

    Returns:
        set: Permission UUID seti (efektif yetki havuzu)
    """
    if not store:
        return set()

    # ── 1. Çekirdek Modül Yetkileri (her zaman dahil) ──
    core_perm_ids = set()
    core_modules = SaaSModule.objects.filter(is_core=True, is_active=True)
    for cm in core_modules:
        core_perm_ids |= cm.collect_all_permissions()

    # ── 2. Paket Yetkileri (opsiyonel) ──
    package_perm_ids = set()
    if store.package_id:
        package_perm_ids = set(
            PackagePermissionMatrix.objects.filter(
                package_id=store.package_id,
                available=True,
            ).values_list('permission_id', flat=True)
        )

    # ── 3. Mağaza Modül Yetkileri (StoreModule) ──
    store_module_perm_ids = set()
    store_module_ids = set(
        StoreModule.objects.filter(store=store)
        .values_list('module_id', flat=True)
    )
    if store_module_ids:
        for module in SaaSModule.objects.filter(id__in=store_module_ids, is_active=True):
            store_module_perm_ids |= module.collect_all_permissions()

    # ── 4. Birleşim (ADDITIVE UNION) ──
    return core_perm_ids | package_perm_ids | store_module_perm_ids


def sync_store_modules(store, module_ids):
    """
    Bir mağazanın modül listesini günceller.

    Mevcut StoreModule kayıtlarını yeni listeyle karşılaştırır:
    - Listede olup tabloda olmayanları ekler.
    - Tabloda olup listede olmayanları siler.
    - Çekirdek modüller her zaman dahildir, StoreModule'e eklenmez.
    - Paketin zaten içerdiği modüller StoreModule'e eklenmez (gereksiz).

    Paketsiz mağazalarda: Tüm seçilen modüller (çekirdek hariç) StoreModule'e
    yazılır. Bu durumda modül seçimi ana yetki kaynağıdır.

    Parametreler:
        store:      apps.stores.models.Stores instance
        module_ids: list/set — atanacak SaaSModule UUID'leri

    Returns:
        dict: {'added': int, 'removed': int, 'skipped_in_package': int}
    """
    from apps.crm.packages.models import PackageModule

    requested_ids = set(module_ids) if module_ids else set()

    # Çekirdek modüller her zaman dahildir; StoreModule'e yazmaya gerek yok
    core_ids = set(
        SaaSModule.objects.filter(is_core=True, is_active=True)
        .values_list('id', flat=True)
    )

    # Paketin zaten içerdiği modülleri bul (bunlar da StoreModule'e eklenmez)
    package_module_ids = set()
    if store.package_id:
        package_module_ids = set(
            PackageModule.objects.filter(package_id=store.package_id)
            .values_list('module_id', flat=True)
        )

    # Çekirdek + Paketteki modülleri birleştir → StoreModule'den hariç tut
    excluded_ids = core_ids | package_module_ids

    # Hariç tutulanları çıkar
    skipped = requested_ids & excluded_ids
    effective_ids = requested_ids - excluded_ids

    # Mevcut StoreModule kayıtlarını bul
    current_ids = set(
        StoreModule.objects.filter(store=store)
        .values_list('module_id', flat=True)
    )

    to_add = effective_ids - current_ids
    to_remove = current_ids - effective_ids

    removed = 0
    if to_remove:
        removed = StoreModule.objects.filter(
            store=store, module_id__in=to_remove
        ).delete()[0]

    added = 0
    for mid in to_add:
        StoreModule.objects.create(store=store, module_id=mid)
        added += 1

    return {
        'added': added,
        'removed': removed,
        'skipped_in_package': len(skipped),
    }


# ─────────────────────────────────────────────────────────
#  Faz 12.7 (Faz D): Teklif Kabul → Otomatik Mağaza Oluşturma
# ─────────────────────────────────────────────────────────

def auto_create_store_from_proposal(proposal):
    """
    Teklif kabul edildiğinde otomatik olarak pasif (is_active=False) bir
    mağaza oluşturur ve teklifin modül kalemlerini mağazaya atar.

    İş Mantığı:
    1. Eğer proposal.company yoksa:
       - proposal.lead varsa → Lead bilgileriyle yeni Company oluşturulur
       - Hiçbiri yoksa → None döndürür (mağaza oluşturulamaz)
    2. Firmanın zaten aktif bir mağazası varsa → mevcut mağazayı döndürür
       (tekrar oluşturmaz)
    3. Store(is_active=False) oluşturulur
    4. ProposalItems'taki module FK'lar → sync_store_modules ile atanır
    5. Korumalı ürünler envantere eklenir

    Parametreler:
        proposal: apps.crm.proposals.models.Proposals instance

    Returns:
        Stores instance veya None
    """
    import random
    from apps.stores.models import Stores, Company

    # ── 1. Firma Kontrolü / Oluşturma ──
    company = proposal.company

    if not company:
        lead = proposal.lead
        if not lead:
            return None

        # Lead bilgilerinden firma oluştur
        company = Company.objects.create(
            title=lead.business_name or lead.full_name or "Yeni Firma",
            phone=lead.phone or None,
            email=lead.email or None,
            city=lead.city or None,
            district=lead.district or None,
        )
        # Proposal'a firmayı bağla
        proposal.company = company
        proposal.save(update_fields=['company'])

    # ── 2. Firma altında zaten mağaza varsa tekrar oluşturma ──
    existing_store = Stores.objects.filter(
        company=company, is_deleted=False
    ).first()
    if existing_store:
        # Mevcut mağazanın modüllerini güncelle (eksik varsa ekle)
        module_ids = list(
            proposal.items.filter(module__isnull=False)
            .values_list('module_id', flat=True)
        )
        if module_ids:
            sync_store_modules(existing_store, module_ids)
        return existing_store

    # ── 3. Benzersiz Mağaza ID Oluştur ──
    def _gen_store_id():
        while True:
            s_id = str(random.randint(10 ** 10, 10 ** 11 - 1))
            if not Stores.objects.filter(store_id=s_id).exists():
                return s_id

    # ── 4. Pasif Mağaza Oluştur ──
    store = Stores.objects.create(
        store_id=_gen_store_id(),
        company=company,
        title=company.title or "Yeni Mağaza",
        email=company.email or None,
        phone=company.phone or None,
        address=company.address or None,
        city=company.city or None,
        district=company.district or None,
        postal_code=company.postal_code or None,
        country=company.country or "Deutschland",
        is_active=False,
    )

    # ── 5. Korumalı Ürünleri Envantere Ekle ──
    try:
        from apps.inventories.models import StockSnapshot
        protected_products = Products.objects.filter(is_protected=True)
        snapshots = []
        for product in protected_products:
            if not StockSnapshot.objects.filter(product=product, store=store).exists():
                snapshots.append(
                    StockSnapshot(
                        product=product,
                        store=store,
                        stock_pieces=0,
                        stock_gram=Decimal('0.0000'),
                    )
                )
        if snapshots:
            StockSnapshot.objects.bulk_create(snapshots)
    except Exception:
        pass  # Envanter modülü yoksa veya hata varsa sessizce devam et

    # ── 6. Modülleri Ata ──
    module_ids = list(
        proposal.items.filter(module__isnull=False)
        .values_list('module_id', flat=True)
    )
    if module_ids:
        sync_store_modules(store, module_ids)

    return store


# ─────────────────────────────────────────────────────────────────────────────
#  FAZ 19 — Hızlı Onboarding (Fast-Track) Servisleri
#
#  Üç ana servis:
#    1) create_demo_store()        → Gölge sipariş + DEMO mağaza üretir
#    2) convert_demo_to_active()   → DEMO/PENDING_PAYMENT → ACTIVE dönüşümü
#    3) expire_demo_stores()       → Süresi dolan demoları EXPIRED'e çeker
#
#  SSOT: Tüm akışlar Stores.objects.create() üzerinden ilerler; bu sayede
#        post_save sinyalleri (StoreConfiguration + 3 varsayılan kasa) otomatik
#        tetiklenir. Servisler idempotent ve transaction.atomic() korumalıdır.
# ─────────────────────────────────────────────────────────────────────────────

DEMO_DEFAULT_DURATION_DAYS = 14
DEMO_PACKAGE_FALLBACK_CODE = 'demo'
DEMO_MODULE_SLUG = 'demo-access'


def _get_or_resolve_demo_package():
    """
    Demo paketini bulur. Sıralama:
      1) is_demo=True olan ilk aktif paket
      2) code='demo' olan paket (geriye dönük güvence)
      3) None — admin paneli üzerinden manuel oluşturulmalı
    """
    from apps.crm.packages.models import Packages
    pkg = Packages.objects.filter(is_demo=True, is_active=True).order_by('order', 'name').first()
    if pkg:
        return pkg
    return Packages.objects.filter(code=DEMO_PACKAGE_FALLBACK_CODE, is_active=True).first()


def _get_demo_module():
    """
    DEMO erişim modülünü döndürür (slug='demo-access'). Yoksa None.
    Bu modülün permissions'ı, DEMO mağazalarda dekoratörün çekeceği
    efektif yetki kümesidir.
    """
    from apps.crm.packages.models import SaaSModule
    return SaaSModule.objects.filter(slug=DEMO_MODULE_SLUG, is_active=True).first()


def create_demo_store(
    *,
    first_name: str,
    last_name: str,
    phone: str,
    email: str = '',
    business_name: str,
    city: str = '',
    module_ids=None,
    created_by=None,
    duration_days: int = DEMO_DEFAULT_DURATION_DAYS,
    package=None,
):
    """
    FAZ 19 — Fast-Track ana servisi.

    package: yönetici bir paket seçtiyse demo mağaza o paketin ekranlarını görür;
    seçilmediyse demo paketi kullanılır.

    Gölge Lead + Gölge Proposal + Stores(status='DEMO') üretir. Mevcut
    `auto_create_store_from_proposal()` akışını yeniden kullanır; böylece
    SSOT korunur (tek mağaza oluşturma yolu).

    8 Adım:
      1. Firma çakışma kontrolü (mevcut Company + Stores)
      2. Yoksa yeni Company oluştur
      3. Gölge Lead oluştur (status='won', channel='other' — fallback)
      4. Gölge Proposal + ProposalItems oluştur (title='[DEMO] ...')
      5. auto_create_store_from_proposal() ile mağazayı üret
      6. status='DEMO', is_active=True, package=demo_paketi, demo_expires_at
      7. PackageApplication varsa proposal_created'e güncelle
      8. (Bildirimler view katmanında / opsiyonel)

    Returns:
        dict: {'store': Stores, 'proposal': Proposals|None, 'lead': Lead|None,
               'is_new': bool, 'error': str|None}
    """
    import logging
    from datetime import date as _date
    from django.utils import timezone
    from apps.stores.models import Stores, Company

    log = logging.getLogger(__name__)

    if not phone or not business_name:
        return {'store': None, 'proposal': None, 'lead': None,
                'is_new': False, 'error': _kpt('Telefon ve firma/mağaza adı zorunludur.')}

    duration_days = int(duration_days or DEMO_DEFAULT_DURATION_DAYS)
    if duration_days < 1:
        duration_days = DEMO_DEFAULT_DURATION_DAYS

    demo_package = _get_or_resolve_demo_package()
    demo_module = _get_demo_module()
    selected_package = package if getattr(package, 'pk', None) else None
    target_package = selected_package or demo_package

    # Modül listesi: explicit verilmediyse demo-access modülü kullanılır
    requested_module_ids = list(module_ids) if module_ids else []
    if not requested_module_ids and demo_module:
        requested_module_ids = [str(demo_module.id)]

    with transaction.atomic():
        # ── Adım 1: Firma Çakışma Kontrolü ──
        company = Company.objects.filter(phone=phone, is_deleted=False).first()
        existing_store = None
        if company:
            existing_store = Stores.objects.filter(
                company=company, is_deleted=False
            ).first()

        # Aktif/demo/ödeme bekleyen mağaza varsa engelle
        if existing_store and existing_store.status in ('DEMO', 'ACTIVE', 'PENDING_PAYMENT'):
            return {
                'store': existing_store, 'proposal': None, 'lead': None,
                'is_new': False,
                'error': _kpt('Bu telefona ait zaten aktif bir demo ya da gerçek bir mağaza var. Demo ise Demo Mağazalar ekranından süresini uzatın.')
            }

        # EXPIRED mağaza varsa reaktive et (yeni kayıt açma)
        if existing_store and existing_store.status == 'EXPIRED':
            from apps.stores.models import DemoStoreExtension
            old_expires_at, old_status = existing_store.demo_expires_at, existing_store.status
            existing_store.status = 'DEMO'
            existing_store.is_active = True
            existing_store.demo_expires_at = timezone.now() + timezone.timedelta(days=duration_days)
            existing_store.demo_converted_at = None
            existing_store.onboarding_source = 'fast_track'
            if target_package:
                existing_store.package = target_package
            existing_store.save(update_fields=[
                'status', 'is_active', 'demo_expires_at',
                'demo_converted_at', 'onboarding_source', 'package',
            ])
            DemoStoreExtension.objects.create(
                store=existing_store, action=DemoStoreExtension.ACTION_REACTIVATE,
                days=duration_days, old_expires_at=old_expires_at,
                new_expires_at=existing_store.demo_expires_at, old_status=old_status,
                new_status=existing_store.status,
                performed_by=created_by if getattr(created_by, 'pk', None) else None,
            )
            if requested_module_ids:
                sync_store_modules(existing_store, requested_module_ids)
            log.info(
                "create_demo_store: EXPIRED mağaza reaktive edildi. store_id=%s",
                existing_store.store_id
            )
            return {
                'store': existing_store, 'proposal': None, 'lead': None,
                'is_new': False, 'error': None,
            }

        # ── Adım 2: Firma Oluştur ──
        if not company:
            company = Company.objects.create(
                title=business_name,
                phone=phone or None,
                email=email or None,
                city=city or None,
                country='Deutschland',
            )

        # ── Adım 3: Gölge Lead Oluştur ──
        lead = None
        try:
            from apps.crm.leads.models import Lead, PackageApplication

            # PackageApplication varsa lead'ini yeniden kullan
            pa = PackageApplication.objects.filter(phone=phone, status='pending').first()
            if pa and pa.lead_id:
                lead = pa.lead
            else:
                # 'fast_track' channel'ı henüz CHANNELS'a eklenmediyse
                # 'other' fallback ile devam et (migration gerektirmez).
                channel_value = 'other'
                try:
                    channel_codes = {c[0] for c in Lead.CHANNELS}
                    if 'fast_track' in channel_codes:
                        channel_value = 'fast_track'
                except Exception:
                    pass

                lead = Lead.objects.create(
                    full_name=f"{first_name} {last_name}".strip() or business_name,
                    business_name=business_name,
                    phone=phone or None,
                    email=email or None,
                    city=city or None,
                    status='won',
                    channel=channel_value,
                    created_by=created_by,
                    store=None,
                )
                if pa and not pa.lead_id:
                    pa.lead = lead
                    pa.save(update_fields=['lead'])
        except Exception as exc:
            log.warning(
                "create_demo_store: Gölge Lead oluşturulamadı, devam ediliyor. err=%s", exc
            )
            lead = None

        # ── Adım 4: Gölge Proposal Oluştur ──
        proposal = None
        try:
            from apps.crm.proposals.models import Proposals, ProposalItems
            from apps.crm.packages.models import SaaSModule

            proposal = Proposals.objects.create(
                company=company,
                lead=lead,
                created_by=created_by,
                title=f"[DEMO] {business_name}",
                status='accepted',
                currency='EUR',
                notes='Otomatik oluşturulmuş demo teklifi. Fast-Track akışı.',
                discount_amount=Decimal('0.00'),
                tax_rate=Decimal('0.00'),
                date=_date.today(),
            )

            for mid in requested_module_ids:
                try:
                    module = SaaSModule.objects.get(id=mid)
                except SaaSModule.DoesNotExist:
                    continue
                ProposalItems.objects.create(
                    proposal=proposal,
                    module=module,
                    description=module.name,
                    quantity=1,
                    unit_price=Decimal('0.00'),
                    maintenance_included=False,
                )
        except Exception as exc:
            # Proposal oluşturulamasa bile mağaza oluşmalı (gölge sipariş opsiyonel kalsın)
            log.warning(
                "create_demo_store: Gölge Proposal oluşturulamadı, devam ediliyor. err=%s", exc
            )
            proposal = None

        # ── Adım 5: Mağaza Oluştur ──
        if proposal:
            store = auto_create_store_from_proposal(proposal)
        else:
            # Proposal yoksa elle oluştur (auto_create_store_from_proposal proposal bekliyor)
            import random
            def _gen_store_id():
                while True:
                    s_id = str(random.randint(10 ** 10, 10 ** 11 - 1))
                    if not Stores.objects.filter(store_id=s_id).exists():
                        return s_id

            store = Stores.objects.create(
                store_id=_gen_store_id(),
                company=company,
                title=business_name,
                email=email or None,
                phone=phone or None,
                city=city or None,
                country='Deutschland',
                is_active=False,
            )
            if requested_module_ids:
                sync_store_modules(store, requested_module_ids)

        if not store:
            return {'store': None, 'proposal': proposal, 'lead': lead,
                    'is_new': False, 'error': _kpt('Mağaza oluşturulamadı.')}

        # ── Adım 6: Demo Statüsü Atama ──
        store.status = 'DEMO'
        store.is_active = True
        if target_package:
            store.package = target_package
        store.demo_expires_at = timezone.now() + timezone.timedelta(days=duration_days)
        store.onboarding_source = 'fast_track'
        store.save(update_fields=[
            'status', 'is_active', 'package',
            'demo_expires_at', 'onboarding_source',
        ])

        # ── Adım 7: PackageApplication Güncelleme ──
        try:
            from apps.crm.leads.models import PackageApplication
            qs = PackageApplication.objects.filter(phone=phone, status='pending')
            update_fields = {'status': 'proposal_created'}
            if lead:
                update_fields['lead'] = lead
            if proposal:
                update_fields['proposal'] = proposal
            qs.update(**update_fields)
        except Exception as exc:
            log.warning(
                "create_demo_store: PackageApplication güncellenemedi. err=%s", exc
            )

        log.info(
            "create_demo_store: DEMO mağaza oluşturuldu. store_id=%s expires_at=%s",
            store.store_id, store.demo_expires_at
        )

        return {
            'store': store,
            'proposal': proposal,
            'lead': lead,
            'is_new': True,
            'error': None,
        }


def convert_demo_to_active(
    store,
    package,
    module_ids=None,
    subscription_start=None,
    converted_by=None,
):
    """
    FAZ 19 — DEMO/PENDING_PAYMENT mağazayı ACTIVE'e dönüştürür.

    - Demo modüllerini StoreModule'den temizler
    - Yeni gerçek paketi ve modülleri atar
    - status='ACTIVE', is_active=True, demo_expires_at=None
    - demo_converted_at damgalanır

    Mağaza verileri (ürün, müşteri, satış) korunur. store.id değişmez.

    Returns:
        Stores instance (güncellenmiş)
    Raises:
        ValueError — store.status uygun değilse
    """
    import logging
    from datetime import date as _date
    from django.utils import timezone
    from apps.crm.packages.models import SaaSModule
    from apps.stores.models import StoreModule

    log = logging.getLogger(__name__)

    if not store:
        raise ValueError("store parametresi zorunlu.")
    if store.status not in ('DEMO', 'PENDING_PAYMENT', 'EXPIRED'):
        raise ValueError(
            f"Yalnızca DEMO/PENDING_PAYMENT/EXPIRED mağazalar dönüştürülebilir "
            f"(mevcut: {store.status})."
        )
    if not package:
        raise ValueError("package parametresi zorunlu.")
    if getattr(package, 'is_demo', False):
        raise ValueError("Hedef paket demo paketi olamaz.")

    if subscription_start is None:
        subscription_start = _date.today()

    requested_module_ids = list(module_ids) if module_ids else []

    with transaction.atomic():
        # ── Adım 1: Demo modüllerini temizle ──
        demo_module_ids = list(
            SaaSModule.objects.filter(slug=DEMO_MODULE_SLUG)
            .values_list('id', flat=True)
        )
        if demo_module_ids:
            StoreModule.objects.filter(
                store=store, module_id__in=demo_module_ids
            ).delete()

        # ── Adım 2: Paketi ve modülleri ata ──
        store.package = package
        # sync_store_modules paket içindeki modülleri zaten hariç tutar.
        sync_store_modules(store, requested_module_ids)

        # ── Adım 3: Statü güncelle ──
        store.status = 'ACTIVE'
        store.is_active = True
        store.subscription_start = subscription_start
        store.demo_expires_at = None
        store.demo_converted_at = timezone.now()
        store.save(update_fields=[
            'package', 'status', 'is_active',
            'subscription_start', 'demo_expires_at', 'demo_converted_at',
        ])

        # ── Adım 4: Lead bağlıysa won'a çek ──
        try:
            from apps.crm.leads.models import Lead
            Lead.objects.filter(
                package_applications__proposal__company=store.company
            ).update(status='won')
        except Exception as exc:
            log.warning(
                "convert_demo_to_active: Lead güncellenemedi. err=%s", exc
            )

    log.info(
        "convert_demo_to_active: store_id=%s package=%s converted_by=%s",
        store.store_id, package.code,
        getattr(converted_by, 'username', None)
    )
    return store


def expire_demo_stores():
    """
    FAZ 19 — Süresi dolan DEMO mağazaları otomatik EXPIRED'e çeker.

    Cron / management komutu (`expire_demos`) tarafından çağrılır.
    Idempotent: Süresi dolmamış kayıtlara dokunmaz; aynı mağaza ikinci kez
    işlenmez.

    Returns:
        dict: {'expired_count': int, 'store_ids': list[str]}
    """
    import logging
    from django.utils import timezone
    from apps.stores.models import Stores

    log = logging.getLogger(__name__)

    now = timezone.now()
    qs = Stores.objects.filter(
        status='DEMO',
        demo_expires_at__lt=now,
        is_deleted=False,
    )

    expired_ids = []
    for store in qs:
        try:
            with transaction.atomic():
                store.status = 'EXPIRED'
                store.is_active = False
                store.save(update_fields=['status', 'is_active'])
            expired_ids.append(store.store_id or str(store.id))
        except Exception as exc:
            log.exception(
                "expire_demo_stores: Mağaza EXPIRED'e çekilemedi. store_id=%s err=%s",
                getattr(store, 'store_id', None), exc
            )

    if expired_ids:
        log.info(
            "expire_demo_stores: %d mağaza süresi doldu. ids=%s",
            len(expired_ids), expired_ids
        )

    return {'expired_count': len(expired_ids), 'store_ids': expired_ids}


# ─────────────────────────────────────────────────────────────────────────────
#  DEMO SÜRE UZATMA + DEMO PERSONELİ
#
#  Demo mağaza açılırken tek bir personel (mağaza yöneticisi) kullanıcısı açılır,
#  `secrets` ile güçlü bir parola üretilir; Users.password hash'li, platform
#  yöneticisi için paylaşılacak kopya DemoStoreAccess'te şifreli tutulur.
# ─────────────────────────────────────────────────────────────────────────────
import logging as _demo_logging

_demo_log = _demo_logging.getLogger(__name__)

#: Demo personeline verilecek rol: gerçek mağazalardaki ortak mağaza yöneticisi rolü
DEMO_ROLE_NAMES = ('Mağaza Admin', 'Mağaza Yöneticisi')
DEMO_STORE_ROLE_NAME = 'Mağaza Yöneticisi'


class DemoExtendError(ValueError):
    """Uzatma reddedildi; mesaj kullanıcıya gösterilebilir."""


def extend_demo_store(store_pk, days, *, performed_by=None):
    """Demo süresini uzatır; her uzatma DemoStoreExtension'a yazılır.

    - Süre dolmamışsa mevcut bitişe eklenir, dolmuşsa şimdiden başlar.
    - EXPIRED demo yeniden DEMO olur ve girişe açılır.
    - Askıya alınmış demo ve demo olmayan (gerçek) mağaza uzatılmaz.
    Satır kilitlenir; iki eşzamanlı uzatma birbirini ezmez.
    """
    from datetime import timedelta
    from django.utils import timezone
    from apps.stores.demo_mode import DEMO_MAX_DAYS, DEMO_MIN_DAYS, is_demo_account_store
    from apps.stores.models import DemoStoreExtension

    try:
        days = int(days)
    except (TypeError, ValueError):
        raise DemoExtendError(_kpt('Geçersiz gün sayısı.'))
    if days < DEMO_MIN_DAYS or days > DEMO_MAX_DAYS:
        raise DemoExtendError(_kpt('Uzatma süresi %(min)s ile %(max)s gün arasında olmalıdır.') % {'min': DEMO_MIN_DAYS, 'max': DEMO_MAX_DAYS})

    with transaction.atomic():
        store = Stores.objects.select_for_update().filter(pk=store_pk, is_deleted=False).first()
        if store is None:
            raise DemoExtendError(_kpt('Mağaza bulunamadı.'))
        if not is_demo_account_store(store):
            raise DemoExtendError(_kpt('Yalnız demo mağazaların süresi uzatılabilir.'))
        if store.status == 'SUSPENDED':
            raise DemoExtendError(_kpt('Bu demo mağaza askıya alınmış; süre uzatma askıyı kaldırmaz.'))

        now = timezone.now()
        old_expires_at, old_status = store.demo_expires_at, store.status
        if store.status == 'DEMO' and old_expires_at and old_expires_at > now:
            new_expires_at = old_expires_at + timedelta(days=days)
        else:
            new_expires_at = now + timedelta(days=days)

        update_fields = ['demo_expires_at']
        store.demo_expires_at = new_expires_at
        if store.status == 'EXPIRED':
            store.status = 'DEMO'
            store.is_active = True
            update_fields += ['status', 'is_active']
        store.save(update_fields=update_fields)

        record = DemoStoreExtension.objects.create(
            store=store, action=DemoStoreExtension.ACTION_EXTEND, days=days,
            old_expires_at=old_expires_at, new_expires_at=new_expires_at,
            old_status=old_status, new_status=store.status,
            performed_by=performed_by if getattr(performed_by, 'pk', None) else None,
            created_at=now,
        )

    _demo_log.info("extend_demo_store: store_id=%s +%s gün %s -> %s",
                   store.store_id, days, old_expires_at, new_expires_at)
    return record


# Karışması kolay karakterler (0/O, 1/l/I) yok: parola telefonda okunup elle yazılabilir.
_DEMO_PWD_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789'
DEMO_USERNAME_RE = r'^[a-z0-9][a-z0-9._-]{2,29}$'


def generate_demo_password(length: int = 10) -> str:
    """Kriptografik olarak güvenli, okunabilir demo parolası."""
    import secrets
    return ''.join(secrets.choice(_DEMO_PWD_ALPHABET) for _ in range(length))


def validate_demo_username(raw: str):
    """Yöneticinin girdiği demo kullanıcı adını doğrular → (ad, hata).

    Boş girdi ('', '') döner: otomatik üretilir. '@' yasak; e-posta biçimli bir
    kullanıcı adı başkasının e-postayla girişini gölgeleyebilir. Benzersizlik
    büyük/küçük harf duyarsız ve silinmiş kullanıcılar dahil.
    """
    import re
    from apps.accounts.models import Users

    name = (raw or '').strip().lower()
    if not name:
        return '', ''
    if not re.match(DEMO_USERNAME_RE, name):
        return name, _kpt('Kullanıcı adı 3-30 karakter olmalı; yalnız küçük harf, rakam, nokta, alt çizgi ve tire içerebilir ve harf/rakamla başlamalıdır.')
    if Users.objects.filter(username__iexact=name).exists():
        return name, _kpt('Bu kullanıcı adı zaten kullanımda.')
    return name, ''


def _unique_demo_username(base: str) -> str:
    """Çakışmayan bir kullanıcı adı üretir."""
    import re
    import secrets
    import uuid as _uuid
    from apps.accounts.models import Users

    slug = re.sub(r'[^a-z0-9]+', '', (base or '').lower())[:20] or 'demo'
    if len(slug) < 3:
        slug = f'demo{slug}'
    candidate = slug
    if not Users.objects.filter(username__iexact=candidate).exists():
        return candidate
    for _ in range(20):
        candidate = f"{slug}{secrets.randbelow(9000) + 1000}"
        if not Users.objects.filter(username__iexact=candidate).exists():
            return candidate
    return f"{slug}{_uuid.uuid4().hex[:8]}"


def _demo_store_role(store):
    """Demo personelinin rolü.

    Gerçek mağazalar ortak 'Mağaza Admin' rolünü kullanır; demo da aynısını alır,
    böylece demo kullanıcı satın alacağı paketin ekranlarını görür (paket havuzu
    ayrıca mağaza düzeyinde sınırlar). Ortak rol yoksa mağazaya özel bir rol açılır
    ve yetkileri mağazanın paket havuzuyla doldurulur.
    """
    from apps.roles.models import Roles, RoleDetail

    role = (Roles.objects.filter(category='STORE', store__isnull=True, is_active=True,
                                 is_deleted=False, name__in=DEMO_ROLE_NAMES)
            .order_by('name').first())
    if role is not None:
        return role

    role, _ = Roles.objects.get_or_create(
        name=DEMO_STORE_ROLE_NAME, category='STORE', store=store,
        defaults={'is_active': True, 'is_deleted': False},
    )
    pool_ids = set(get_store_effective_permission_ids(store) or set())
    have = set(RoleDetail.objects.filter(role=role).values_list('permission_id', flat=True))
    RoleDetail.objects.bulk_create(
        [RoleDetail(role=role, permission_id=pid, status=True) for pid in pool_ids - have],
        ignore_conflicts=True)
    RoleDetail.objects.filter(role=role, permission_id__in=pool_ids).update(status=True)
    return role


def ensure_demo_store_personnel(store, *, first_name='', last_name='', email='', phone='',
                                rotate_password=False, desired_username=''):
    """Demo mağaza için tek personel kullanıcısını garanti eder.

    rotate_password=True mevcut kullanıcının parolasını yeniler. desired_username
    yalnız yeni kullanıcı açılırken kullanılır (önce validate_demo_username).
    E-posta isteğe bağlıdır; boşsa sahte adres üretilmez.

    Döner: {access, user, username, password, created, error}; password düz
    parola olarak yalnız bu çağrıya döner (ekran/e-posta için).
    """
    from apps.accounts.models import Users
    from apps.stores.models import DemoStoreAccess

    if store is None:
        return {'access': None, 'user': None, 'username': '', 'password': '',
                'created': False, 'error': 'store'}

    with transaction.atomic():
        access, _ = DemoStoreAccess.objects.select_for_update().get_or_create(store=store)
        user = access.user
        if user is None or user.is_deleted:
            user = (Users.objects.filter(store=store, is_deleted=False)
                    .order_by('date_joined').first())

        raw_password = generate_demo_password()
        created = False
        role = _demo_store_role(store)

        if user is None:
            username = (desired_username or '').strip().lower() or _unique_demo_username(
                (store.title or '').replace(' ', '') or (store.store_id or 'demo'))
            user = Users(
                username=username,
                email=(email or store.email or '').strip(),
                first_name=(first_name or '').strip(),
                last_name=(last_name or '').strip(),
                mobile_phone=(phone or '').strip() or None,
                store=store, role=role,
                is_active=True, is_staff=False, is_superuser=False,
            )
            user.set_password(raw_password)
            user.save()
            created = True
        else:
            if rotate_password or not access.password:
                user.set_password(raw_password)
                user.save(update_fields=['password'])
            else:
                raw_password = access.password
            if user.role_id is None:
                user.role = role
                user.save(update_fields=['role'])

        access.user = user
        access.username = user.username
        access.password = raw_password
        access.save(update_fields=['user', 'username', 'password_enc', 'updated_at'])

    _demo_log.info("ensure_demo_store_personnel: store_id=%s user=%s created=%s",
                   store.store_id, user.username, created)
    return {'access': access, 'user': user, 'username': user.username,
            'password': raw_password, 'created': created, 'error': None}
