"""Ürün fotoğraf galerisi.

`Products.image` bütün ekranların, etiketlerin ve raporların okuduğu ana fotoğraf olarak kalır; galeri onu tamamlar.
Ana fotoğraf ayrıca işaretlenmez: dosyası `Products.image` ile aynı olan satır ana fotoğraftır.
"""
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from apps.helpers.image_resize import process_image
from apps.helpers.uploads import InvalidUpload
from apps.products.models import ProductImage, Products
from apps.roles.decorators import role_required

MAX_PHOTOS = 12
PLACEHOLDERS = ('default/', 'Products/user.png')
DEFAULT_IMAGE = Products._meta.get_field('image').default


def _product(request, product_id, lock=False):
    products = Products.objects.select_for_update() if lock else Products.objects
    return get_object_or_404(products, pk=product_id, store=request.user.store, is_deleted=False)


def _has_photo(product):
    return bool(product.image) and not product.image.name.startswith(PLACEHOLDERS)


def _adopt_main_photo(product, user):
    """Galeriden önce ya da ürün formundan yüklenen ana fotoğraf da galeride yer alır."""
    if _has_photo(product) and not product.photos.filter(image=product.image.name).exists():
        ProductImage.objects.create(product=product, image=product.image.name, created_by=user)


def _set_main(product, name):
    product.image = name
    Products.objects.filter(pk=product.pk).update(image=name)


def _answer(product):
    main = product.image.name if _has_photo(product) else ''
    photos = [{'id': str(photo.pk), 'url': photo.image.url, 'main': photo.image.name == main} for photo in product.photos.all()]
    if main and not any(photo['main'] for photo in photos):
        photos.insert(0, {'id': '', 'url': product.image.url, 'main': True})
    return JsonResponse({'result': True, 'photos': sorted(photos, key=lambda photo: not photo['main']), 'limit': MAX_PHOTOS})


@login_required(login_url='login')
@role_required('GOLD_PURCHASES_GOLD_PURCHASES_INDEX')
def photos(request, product_id):
    return _answer(_product(request, product_id))


@login_required(login_url='login')
@role_required('GOLD_PURCHASES_GOLD_PURCHASE_ADD')
@require_POST
def add_photos(request, product_id):
    uploads = request.FILES.getlist('photos')
    try:
        with transaction.atomic():
            product = _product(request, product_id, lock=True)
            _adopt_main_photo(product, request.user)
            if not uploads or product.photos.count() + len(uploads) > MAX_PHOTOS:
                return JsonResponse({'result': False, 'error_msg': _('Bir üründe en fazla %(count)s fotoğraf olabilir.')
                                     % {'count': MAX_PHOTOS} if uploads else _('Fotoğraf seçin.')}, status=400)
            for upload in uploads:
                filename, content = process_image(upload)
                photo = ProductImage(product=product, created_by=request.user)
                photo.image.save(filename, content, save=False)
                photo.save()
                if not _has_photo(product):
                    _set_main(product, photo.image.name)
    except InvalidUpload as error:
        return JsonResponse({'result': False, 'error_msg': str(error)}, status=400)
    return _answer(product)


@login_required(login_url='login')
@role_required('GOLD_PURCHASES_GOLD_PURCHASE_ADD')
@require_POST
@transaction.atomic
def main_photo(request, product_id, photo_id):
    product = _product(request, product_id, lock=True)
    _adopt_main_photo(product, request.user)
    _set_main(product, get_object_or_404(product.photos, pk=photo_id).image.name)
    return _answer(product)


@login_required(login_url='login')
@role_required('GOLD_PURCHASES_GOLD_PURCHASE_ADD')
@require_POST
@transaction.atomic
def delete_photo(request, product_id, photo_id):
    """Dosya diskte kalır: eski bir yedek ya da fatura hâlâ ona bakıyor olabilir."""
    product = _product(request, product_id, lock=True)
    photo = get_object_or_404(product.photos, pk=photo_id)
    name = photo.image.name
    photo.delete()
    if product.image and product.image.name == name:
        other = product.photos.first()
        _set_main(product, other.image.name if other else DEFAULT_IMAGE)
    return _answer(product)
