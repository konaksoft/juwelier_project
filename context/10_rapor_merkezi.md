# Rapor Merkezi (`apps/reports`)

Adres `/reports/`, menüde "Rapor Merkezi". Doğrudan rapor bağlantısı: `/reports/#bank_balance`.
`/dashboard/index` içindeki eski PDF raporları "Hazır PDF Raporları" sekmesinde durur.

## Yapı

| Dosya | İş |
|---|---|
| `engine.py` | Dönem, mağaza bağlamı, sayı/tarih biçimi, Excel ve PDF yazımı, `@report` kaydı |
| `profit.py` · `stock.py` · `cash.py` · `parties.py` · `operations.py` | Rapor hesapları |
| `access.py` | Hangi raporu kim açar: Raporlar menüsü + `menus` + paket yetkisi (`permission`) |
| `registry.py` | Kategoriler |

Yeni rapor: `@report('anahtar', _lazy('Başlık'), 'kategori', …)` ile `Report` döndüren bir fonksiyon yaz.
Liste, ekran, Excel, PDF ve yetki kendiliğinden gelir. Testte her rapor üç biçimde açılır.

## Hesap kuralları

- Ciro KDV hariçtir: `amount − vat_amount`. Yalnız `COMPLETED` işlemler sayılır.
- Maliyeti kayıtlı olmayan satış kâra girmez, sayısı notta yazılır. Eksik maliyet tahmin edilmez.
- İade kârdan düşülmez (iade maliyeti işlemde kayıtlı değildir), ayrı gösterilir.
- Kasa bacağı (`bank_account` dolu) ve döviz ürünleri mal raporlarına girmez.
- Kasa bakiyesi onaylı ve iptal edilmemiş `Payment` kayıtlarından gelir. Her hesap kendi para birimindedir.
- Müşteri bakiyesi yalnız o mağazanın `CustomerLedger` satırlarıdır. Tedarikçi bakiyesi birim birim tutulur.
- Emanet stok değildir. Dönem stoğu `StockLedger`, güncel stok `StockSnapshot` üzerindendir.
- Ana para birimi `StoreConfiguration.primary_currency`; kodda sabit € yazılmaz.
