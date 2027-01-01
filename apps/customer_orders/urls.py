from django.urls import path

from apps.customer_orders import views

app_name = 'customer_orders'

urlpatterns = [
    path('', views.index, name='index'),
    path('list/', views.order_list, name='list'),
    path('products/', views.product_search, name='products'),
    path('basket/', views.basket, name='basket'),
    path('save/', views.save, name='save'),
    path('<uuid:order_id>/', views.detail, name='detail'),
    path('<uuid:order_id>/detail/', views.detail_page, name='detail-page'),
    path('<uuid:order_id>/status/', views.change_status, name='status'),
    path('<uuid:order_id>/item-ready/', views.item_ready, name='item-ready'),
    path('<uuid:order_id>/item-image/', views.item_image, name='item-image'),
    path('<uuid:order_id>/procure/', views.procure, name='procure'),
    path('<uuid:order_id>/procure-cancel/', views.cancel_procurement, name='procure-cancel'),
    path('<uuid:order_id>/collect/', views.collect, name='collect'),
    path('<uuid:order_id>/deliver/', views.deliver, name='deliver'),
    path('<uuid:order_id>/transfer/', views.transfer, name='transfer'),
    path('<uuid:order_id>/refund/', views.refund, name='refund'),
    path('<uuid:order_id>/reverse-payment/', views.reverse_payment, name='reverse-payment'),
    path('<uuid:order_id>/cancel-item/', views.cancel_item, name='cancel-item'),
    path('<uuid:order_id>/cancel/', views.cancel, name='cancel'),
    path('<uuid:order_id>/cancel-remainder/', views.cancel_remainder, name='cancel-remainder'),
    path('<uuid:order_id>/receipt/', views.receipt, name='receipt'),
    path('track/<str:token>/', views.public_track, name='track'),
]
