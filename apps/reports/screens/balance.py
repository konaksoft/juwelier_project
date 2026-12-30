from django.shortcuts import render
from django.urls import path
from django.views.decorators.http import require_GET

from ..pages import page_required


@page_required('balance')
@require_GET
def index(request):
    return render(request, 'management/reports/balance.html', {})


urlpatterns = [
    path('balance/', index, name='balance'),
]
