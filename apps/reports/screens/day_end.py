from django.shortcuts import render
from django.urls import path
from django.views.decorators.http import require_GET

from ..pages import page_required


@page_required('day_end')
@require_GET
def index(request):
    return render(request, 'management/reports/day_end.html', {})


urlpatterns = [
    path('day-end/', index, name='day_end'),
]
