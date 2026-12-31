from django.urls import path

from apps.warehouses import views

app_name = 'warehouses'

urlpatterns = [
    path('', views.index, name='index'),
    path('choose', views.choose, name='choose'),
    path('products', views.products, name='products'),
    path('save', views.save, name='create'),
    path('<uuid:warehouse_id>/', views.detail, name='detail'),
    path('<uuid:warehouse_id>/save', views.save, name='save'),
    path('<uuid:warehouse_id>/close', views.close, name='close'),
    path('transfers/create', views.transfer_create, name='transfer_create'),
    path('transfers/<uuid:transfer_id>/accept', views.transfer_accept, name='transfer_accept'),
    path('transfers/<uuid:transfer_id>/close', views.transfer_close, name='transfer_close'),
    path('transfers/<uuid:transfer_id>/reverse', views.transfer_reverse, name='transfer_reverse'),
    path('transfers/<uuid:transfer_id>/print', views.transfer_print, name='transfer_print'),
]
