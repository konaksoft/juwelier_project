from django.urls import path

from apps.roles.decorators import MENU_DASHBOARD, menu_required

from .screens import (
    activity, assets, balance, branches, daily_stock, day_end, expenses, patron, staff, supplier_cost, whatsapp,
)
from .views import center, party_list, run, summary

app_name = 'reports'

reports = menu_required(MENU_DASHBOARD)

urlpatterns = [
    path('', reports(center), name='center'),
    path('overview/', reports(summary), name='overview'),
    path('parties/<str:picker>/', reports(party_list), name='parties'),
    *assets.urlpatterns, *daily_stock.urlpatterns, *staff.urlpatterns, *patron.urlpatterns, *balance.urlpatterns,
    *activity.urlpatterns, *branches.urlpatterns, *day_end.urlpatterns, *expenses.urlpatterns,
    *supplier_cost.urlpatterns, *whatsapp.urlpatterns,
    path('run/<slug:key>/<str:output>/', reports(run), name='run'),
]
