from django.urls import path

from apps.invoices import views

app_name = 'invoices'

urlpatterns = [
    path('index', views.index, name='index'),
    path('overview', views.overview_page, name='overview'),
    path('data', views.data, name='data'),
    path('export/<str:what>.<str:output>', views.export, name='export'),
    path('action/<str:name>', views.action, name='action'),
    path('bulk-pdf', views.bulk_pdf, name='bulk-pdf'),
    path('buyers', views.buyers, name='buyers'),
    path('sales', views.sales, name='sales'),
    path('preview', views.preview, name='preview-new'),
    path('new', views.new, name='new'),
    path('settings', views.settings_view, name='settings'),
    path('settings/sample', views.settings_sample, name='settings-sample'),
    path('from-sale', views.from_sale, name='from-sale'),
    path('<uuid:invoice_id>/', views.detail, name='detail'),
    path('<uuid:invoice_id>/issue', views.issue, name='issue'),
    path('<uuid:invoice_id>/cancel', views.cancel, name='cancel'),
    path('<uuid:invoice_id>/correct', views.correct, name='correct'),
    path('<uuid:invoice_id>/delete', views.delete, name='delete'),
    path('<uuid:invoice_id>/preview', views.preview, name='preview'),
    path('<uuid:invoice_id>/pdf', views.pdf, name='pdf'),
    path('<uuid:invoice_id>/xrechnung', views.xrechnung, name='xrechnung'),
]
