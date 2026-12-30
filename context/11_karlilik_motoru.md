# Kârlılık motoru (`apps/process/profit_engine.py`)

Tek kâr hesabı buradadır. Perakende, toptan, hızlı satış ve sipariş teslimi kendi hesabını yapmaz, motoru çağırır.
Türkiye sürümündeki kurallar euro esasına ve Alman KDV'sine uyarlanmıştır.

## Hesap

| Değer | Anlamı | Alan (`Process`) |
|---|---|---|
| Toplam kâr | KDV'siz satış − ödenen maliyet | `gross_profit` (= `net_profit`), has karşılığı `gross_profit_hs` |
| Alış kârı | karttaki alış fiyatı × miktar − ödenen | `purchase_profit_eur`, kart değeri `reference_buy_eur` |
| Satış kârı | toplam kâr − alışta zaten tanınmış pay | `gross_profit − recognized_profit_eur` |
| Maliyet | satış anındaki ortalama maliyet | `cost_amount_eur`, `cost_amount_hs`, kaynağı `profit_source` |

- Alış kârı alışta doğar, mal satıldıkça payı satıştan düşülür. Stok bitince alış kârı + satış kârı = satış − ödenen.
- `gross_profit` alış payını da içerir. Alış kârı ile `gross_profit` **toplanmaz**; toplam için
  `total_profit` (dönemde doğan kâr) ya da `gross` (satılan malın kârı) kullanılır.
- KDV cironun dışındadır, kârdan ikinci kez düşülmez. Hızlı satışta fiyat KDV dahildir, vergi satıra ayrılır.
- Kart alış fiyatı alışla değişmez; mağazaya özel fiyat varsa o geçerlidir. Barkodlu parça geri alınırsa kart
  maliyeti ödenen toplam olur.
- Döviz, saat, pırlanta, barkodlu parça, hurda ve bilezik havuzunda alış kârı yoktur: kârın tamamı satışta görünür.
- Barkodlu parçada stok maliyeti gram başınadır, parçanın maliyeti gram × birim maliyettir.
- Bedeli has olan toptan satışta kâr hasta doğar ve o anki has satış kuruyla euroya çevrilir.
- İade satışın tersidir: kâr geri alınır, mal satıldığı maliyetle stoğa döner. Asıl satış bulunamazsa kâr değişmez.
- Şube transferinde bekleyen alış kârı malla gider (`StoreTransferItem.purchase_profit_eur`).
- Bilinmeyen maliyet tahmin edilmez: `cost_amount_eur = 0`, `profit_source = 'UNKNOWN'`; özet bunu ayrıca sayar.
- Değerler işlem anında yazılır; kâr hesabındaki hata işlemi durdurmaz.

## Raporlar için

```python
from apps.process import profit_engine as engine
engine.summary(store, start, end)            # revenue, cost, gross, gross_hs, purchase_profit, sale_profit,
                                             # total_profit, returns, expenses, other_income, net_profit, unknown
engine.breakdown(store, 'customer', start, end)  # product, category, employee, customer, receipt
engine.components(process)                   # tek satır: total, purchase, sale, reference, cost, total_hs, source
```

`end` hariçtir. İadeler `gross` ve `cost` içinden düşülmüştür. Giderler `IncomeExpenseLedger` defterindendir;
POS komisyonu oraya yazılmadığı için `net_profit` içinde yoktur.

## Eski kayıtlar

`python manage.py recalculate_profit [--store <id>]` eski perakende satışlardaki iki hatayı (ikinci KDV kesintisi,
barkodlu parçada gram maliyeti) listeler; yalnız `--fix` ile yazar. Eski alışlara alış kârı yazılmaz.
