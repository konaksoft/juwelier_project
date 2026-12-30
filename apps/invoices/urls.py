from django.urls import path

from apps.invoices import views

app_name = 'invoices'

urlpatterns = [
    path('index', views.index, name='index'),
    path('new', views.new, name='new'),
    path('settings', views.settings_view, name='settings'),
    path('from-sale', views.from_sale, name='from-sale'),
    path('<uuid:invoice_id>/', views.detail, name='detail'),
    path('<uuid:invoice_id>/issue', views.issue, name='issue'),
    path('<uuid:invoice_id>/cancel', views.cancel, name='cancel'),
    path('<uuid:invoice_id>/delete', views.delete, name='delete'),
    path('<uuid:invoice_id>/pdf', views.pdf, name='pdf'),
    path('<uuid:invoice_id>/xrechnung', views.xrechnung, name='xrechnung'),
]
