import uuid

from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _


class DayEndClosing(models.Model):
    """Mağazanın gün sonu kapanışı: günün fişleri, tahsilatı ve belgeleri bu özetle kapatıldı.

    Tek kasanın sayımı `banking.DailyCashClose` kaydıdır. `summary` kapatma anında dondurulur; sonradan gelen
    ödeme ya da fatura onu değiştirmez. Kapatma ve açma olayları `history` listesine eklenir, silinmez.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey('stores.Stores', on_delete=models.CASCADE, related_name='day_end_closings',
                              verbose_name=_('Mağaza'))
    date = models.DateField(_('Gün'))
    is_closed = models.BooleanField(_('Kapalı'), default=True)
    open_count = models.PositiveIntegerField(_('Kapatma anındaki açık fiş'), default=0)
    summary = models.JSONField(_('Kapanış özeti'), default=dict, blank=True)
    history = models.JSONField(_('Kapatma ve açma geçmişi'), default=list, blank=True)

    class Meta:
        db_table = 'KP_DayEndClosings'
        verbose_name = _('Gün Sonu Kapanışı')
        verbose_name_plural = _('Gün Sonu Kapanışları')
        ordering = ['-date']
        constraints = [models.UniqueConstraint(fields=['store', 'date'], name='kp_day_end_store_date_uniq')]

    def record(self, closed, user, note):
        self.is_closed = closed
        self.history = [*self.history, {
            'closed': closed, 'note': note, 'at': timezone.now().isoformat(timespec='seconds'), 'user_id': str(user.pk),
            'user': f'{user.first_name or ""} {user.last_name or ""}'.strip() or user.username}]


class StaffBonusRate(models.Model):
    """Prim oranı (%). `employee` boşsa mağazanın genel oranıdır, doluysa o kişinin özel oranı."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey('stores.Stores', on_delete=models.CASCADE, related_name='staff_bonus_rates',
                              verbose_name=_('Mağaza'))
    employee = models.ForeignKey('accounts.Users', on_delete=models.CASCADE, null=True, blank=True,
                                 related_name='bonus_rates', verbose_name=_('Personel'))
    rate = models.DecimalField(_('Prim oranı (%)'), max_digits=5, decimal_places=2, default=0)
    updated_by = models.ForeignKey('accounts.Users', on_delete=models.SET_NULL, null=True, related_name='+')
    updated_on = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'KP_StaffBonusRates'
        verbose_name = _('Personel Prim Oranı')
        verbose_name_plural = _('Personel Prim Oranları')
        constraints = [
            models.UniqueConstraint(fields=['store', 'employee'], name='kp_bonus_rate_employee_uniq'),
            models.UniqueConstraint(fields=['store'], condition=models.Q(employee__isnull=True),
                                    name='kp_bonus_rate_store_uniq')]


class StaffBonusPayment(models.Model):
    """Ödenmiş prim: dönemin o günkü rakamları ve bağlı gider kaydı.

    Para hareketi gider kaydındadır; iptal durumu oradaki `is_reversed` alanından okunur.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey('stores.Stores', on_delete=models.PROTECT, related_name='staff_bonus_payments',
                              verbose_name=_('Mağaza'))
    employee = models.ForeignKey('accounts.Users', on_delete=models.PROTECT, related_name='bonus_payments',
                                 verbose_name=_('Personel'))
    start = models.DateField(_('Dönem başı'))
    end = models.DateField(_('Dönem sonu'))
    profit = models.DecimalField(_('Dönem kârı'), max_digits=15, decimal_places=2)
    rate = models.DecimalField(_('Prim oranı (%)'), max_digits=5, decimal_places=2)
    bonus = models.DecimalField(_('Hesaplanan prim'), max_digits=15, decimal_places=2)
    paid = models.DecimalField(_('Ödenen'), max_digits=15, decimal_places=2)
    note = models.CharField(_('Not'), max_length=120, blank=True, default='')
    entry = models.OneToOneField('banking.IncomeExpenseLedger', on_delete=models.PROTECT,
                                 related_name='staff_bonus_payment', verbose_name=_('Gider kaydı'))
    created_by = models.ForeignKey('accounts.Users', on_delete=models.SET_NULL, null=True, related_name='+')
    created_on = models.DateTimeField(_('Ödeme zamanı'), auto_now_add=True)

    class Meta:
        db_table = 'KP_StaffBonusPayments'
        verbose_name = _('Personel Prim Ödemesi')
        verbose_name_plural = _('Personel Prim Ödemeleri')
        ordering = ['-created_on']


class WhatsAppReportSchedule(models.Model):
    """Mağazanın her gün WhatsApp ile giden raporu. Rapor, ayarı son kaydeden kişinin yetkisiyle üretilir."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.OneToOneField('stores.Stores', on_delete=models.CASCADE, related_name='whatsapp_report',
                                 verbose_name=_('Mağaza'))
    is_active = models.BooleanField(_('Aktif'), default=False)
    report = models.CharField(_('Rapor'), max_length=40)
    send_at = models.TimeField(_('Gönderim saati'))
    phone = models.CharField(_('Telefon'), max_length=20)
    recipient = models.CharField(_('Alıcı'), max_length=80, blank=True, default='')
    with_summary = models.BooleanField(_('Özeti mesaja yaz'), default=True)
    sent_day = models.DateField(_('Son gönderilen gün'), null=True, blank=True)
    sent_at = models.DateTimeField(_('Son gönderim'), null=True, blank=True)
    error = models.CharField(_('Son hata'), max_length=500, blank=True, default='')
    user = models.ForeignKey('accounts.Users', on_delete=models.SET_NULL, null=True, related_name='+')
    updated_on = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'KP_WhatsAppReportSchedules'
        verbose_name = _('WhatsApp Rapor Ayarı')
        verbose_name_plural = _('WhatsApp Rapor Ayarları')


class WhatsAppReportLog(models.Model):
    """Her gönderim denemesi. Telefon numarası kısaltılmış yazılır."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey('stores.Stores', on_delete=models.CASCADE, related_name='whatsapp_report_logs',
                              verbose_name=_('Mağaza'))
    report = models.CharField(_('Rapor'), max_length=40)
    day = models.DateField(_('Gün'))
    phone = models.CharField(_('Telefon'), max_length=20)
    is_test = models.BooleanField(_('Deneme'), default=False)
    is_sent = models.BooleanField(_('Gönderildi'), default=False)
    text = models.TextField(_('Mesaj'), blank=True, default='')
    error = models.CharField(_('Hata'), max_length=500, blank=True, default='')
    user = models.ForeignKey('accounts.Users', on_delete=models.SET_NULL, null=True, related_name='+')
    created_on = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'KP_WhatsAppReportLogs'
        verbose_name = _('WhatsApp Rapor Gönderimi')
        verbose_name_plural = _('WhatsApp Rapor Gönderimleri')
        ordering = ['-created_on']
