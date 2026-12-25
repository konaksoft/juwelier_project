from django.db import models
from django.utils.translation import gettext_lazy as _lazy

class Testimonial(models.Model):
    full_name = models.CharField(max_length=100, verbose_name=_lazy("Ad Soyad"))
    company_name = models.CharField(max_length=100, verbose_name=_lazy("Kuyumcu/Firma Adı"))
    logo = models.ImageField(upload_to='testimonials/', verbose_name=_lazy("Firma Logosu"))
    message = models.TextField(verbose_name=_lazy("Müşteri Yorumu"), max_length=300)
    is_active = models.BooleanField(default=True, verbose_name=_lazy("Yayında mı?"))
    created_at = models.DateTimeField(auto_now_add=True, verbose_name=_lazy("Oluşturulma Tarihi"))
    order = models.IntegerField(default=0, verbose_name=_lazy("Sıralama"))

    class Meta:
        verbose_name = _lazy("Referans / Müşteri Yorumu")
        verbose_name_plural = _lazy("Referanslar")
        ordering = ['order', '-created_at']

    def __str__(self):
        return self.company_name