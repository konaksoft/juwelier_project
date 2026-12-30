# Rapor Merkezi (`apps/reports`)

Türkiye sürümündeki raporların Almanya karşılığı. Üst çubuktaki **Raporlar** düğmesi açılır menüdür; menüdeki her
rapor kendi sayfasında açılır. `/reports/` Rapor Merkezi'dir. Doğrudan rapor bağlantısı: `/reports/#bank_balance`.

## Yapı

| Dosya | İş |
|---|---|
| `pages.py` | Kendi sayfası olan raporlar (`PAGES`): menü, adres ve yetki aynı listeden çıkar. `pick_store` = `?store=` |
| `screens/*.py` + `templates/management/reports/*.html` | Bu sayfaların görünümleri |
| `engine.py` | Dönem, mağaza bağlamı, sayı/tarih biçimi, süzgeç (`Context.narrow`), Excel ve PDF yazımı, `@report` kaydı |
| `profit.py` · `stock.py` · `cash.py` · `parties.py` · `operations.py` · `documents.py` | Pencerede açılan raporların hesapları |
| `position.py` · `patron_data.py` · `overview.py` | Varlık/bilanço, Patron Ekranı ve Rapor Merkezi üst bölümünün hesapları |
| `access.py` | Hangi raporu kim açar: Raporlar menüsü + `menus` + paket yetkisi (`permission`) |
| `registry.py` | Rapor Merkezi'ndeki kategoriler, gruplar ve satırlar |

Yeni pencere raporu: `@report('anahtar', _lazy('Başlık'), 'kategori', …)` ile `Report` döndüren bir fonksiyon yaz ve
anahtarı `registry.py` içindeki kategoriye ekle. Ekran, Excel, PDF ve yetki kendiliğinden gelir; test her raporu üç
biçimde açar. Yeni sayfa: `PAGES`'e satır, `screens/`'e görünüm (`@page_required('anahtar')`).

Süzgeçler sunucudadır (`f_<sütun>=değer`); kart, toplam, PDF ve Excel aynı süzülmüş satırlardan hesaplanır.
Görünüm `static/management/css/kp-report-center.css` içindedir (Türkiye sürümünden taşındı).

## Hesap kuralları

- Ciro KDV hariçtir: `amount − vat_amount`. Yalnız `COMPLETED` işlemler sayılır.
- Maliyeti kayıtlı olmayan satış kâra girmez, sayısı notta yazılır. Eksik maliyet tahmin edilmez.
- Sipariş ödemesi ve şubeler arası transfer `Payment` oluşturmaz; `cash.book_moves` / `account_lines` onları kasa
  defterinden ekler. Kasaya bakan yeni rapor `payments` ile birlikte `book_moves` da okur. Yoldaki para gönderen
  şubede "Şubeler arası yolda" satırıdır.
- Brüt kâr iadelerden öncedir. Maliyeti kayıtlı iadeler "İade Sonrası Kâr" kartında düşülür.
- Bedeli has olan toptan satışta tutar yazılmaz; ciro maliyet + kârdır.
- Kasa bacağı (`bank_account` dolu) ve döviz ürünleri mal raporlarına girmez.
- Kasa bakiyesi onaylı ve iptal edilmemiş `Payment` kayıtlarından gelir. Her hesap kendi para birimindedir.
- Müşteri bakiyesi yalnız o mağazanın `CustomerLedger` satırlarıdır. Tedarikçi bakiyesi birim birim tutulur.
- Emanet stok değildir. Dönem stoğu `StockLedger`, güncel stok `StockSnapshot` üzerindendir.
- Ana para birimi `StoreConfiguration.primary_currency`; kodda sabit € yazılmaz.
