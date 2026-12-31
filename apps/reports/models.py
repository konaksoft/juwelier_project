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
