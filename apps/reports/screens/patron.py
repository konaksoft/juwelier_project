from django.shortcuts import render
from django.urls import path
from django.views.decorators.http import require_GET

from ..pages import page_required


@page_required('patron')
@require_GET
def index(request):
    return render(request, 'management/reports/patron.html', {})


urlpatterns = [
    path('patron/', index, name='patron'),
]
