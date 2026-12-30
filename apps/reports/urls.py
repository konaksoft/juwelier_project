from django.urls import path

from apps.roles.decorators import MENU_DASHBOARD, menu_required

from .views import center, party_list, run

app_name = 'reports'

reports = menu_required(MENU_DASHBOARD)

urlpatterns = [
    path('', reports(center), name='center'),
    path('parties/<str:picker>/', reports(party_list), name='parties'),
    path('<slug:key>/<str:output>/', reports(run), name='run'),
]
