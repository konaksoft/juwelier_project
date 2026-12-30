"""Bütün raporları kaydeder ve kategorilerini verir."""
from django.utils.translation import gettext_lazy as _lazy

from . import cash, operations, parties, profit, stock  # noqa: F401  (raporları kaydeder)
from .engine import REGISTRY  # noqa: F401

CATEGORIES = (
    ('profit', _lazy('Kâr ve Maliyet'), 'fa-chart-line'),
    ('assets', _lazy('Varlık ve Stok'), 'fa-boxes-stacked'),
    ('cash', _lazy('Kasa ve Finans'), 'fa-building-columns'),
    ('customers', _lazy('Müşteri'), 'fa-users'),
    ('suppliers', _lazy('Tedarikçi'), 'fa-truck-field'),
    ('operations', _lazy('İşlemler'), 'fa-right-left'),
    ('staff', _lazy('Personel ve Mağaza'), 'fa-user-tie'),
    ('control', _lazy('Kontrol'), 'fa-shield-halved'),
)
