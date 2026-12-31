"""Rapor görevleri."""
from celery import shared_task


@shared_task(name='reports.send_whatsapp_reports')
def send_whatsapp_reports():
    """Beş dakikada bir: saati gelen günlük WhatsApp raporları."""
    from .whatsapp import send_due
    return send_due()
