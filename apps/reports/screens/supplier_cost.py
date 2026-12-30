from django.shortcuts import render
from django.urls import path
from django.views.decorators.http import require_GET

from ..pages import page_required


@page_required('supplier_cost')
@require_GET
def index(request):
    return render(request, 'management/reports/supplier_cost.html', {})


@page_required('supplier_cost_all')
@require_GET
def compare(request):
    return render(request, 'management/reports/supplier_cost_all.html', {})


urlpatterns = [
    path('supplier-cost/', index, name='supplier_cost'),
    path('supplier-cost/all/', compare, name='supplier_cost_all'),
]
