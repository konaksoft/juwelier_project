# Canlı sunucuda (juwelier_plus_live) elle üretilip uygulanmış migration'ın
# repodaki karşılığı. Adı ve içeriği canlıdaki kayıtla aynı olmalı.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("process", "0001_initial"),
    ]

    operations = [
        migrations.AlterField(
            model_name="payment",
            name="payment_type",
            field=models.CharField(
                choices=[
                    ("CASH", "Nakit"),
                    ("CREDIT_CARD", "Kredi Kartı"),
                    ("TRANSFER", "Havale / EFT"),
                    ("COMMISSION", "Komisyon"),
                    ("ADJUSTMENT", "Bakiye Düzeltme / Açılış"),
                    ("EXPENSE", "Manuel Gider"),
                ],
                max_length=20,
            ),
        ),
    ]
