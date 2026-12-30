from django.shortcuts import render
from django.urls import path
from django.views.decorators.http import require_GET

from ..pages import page_required


@page_required('daily_stock')
@require_GET
def index(request):
    return render(request, 'management/reports/daily_stock.html', {})


urlpatterns = [
    path('daily-stock/', index, name='daily_stock'),
]
