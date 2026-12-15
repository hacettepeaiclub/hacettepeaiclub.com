"""cafe agreement texts: percentages -> sentences, drop Container Coffee

Revision ID: d9f1b3a6e742
Revises: c7e3a91d4b20
Create Date: 2026-12-15 00:00:00.000000

İçerik göçü (şema değişmez). `sponsor.discount` alanı artık yalnızca bir
yüzde değil, kafeyle yapılan anlaşmanın düz metnidir ve indirim sayfasında
olduğu gibi gösterilir. Bu göç:

  1. İndirim kategorisindeki kayıtlarda yalın yüzdeleri ("10", "%10", "15")
     metne çevirir: "%10 indirim".
  2. Coffee de Madrid'in metnini saat dilimli anlaşmayla değiştirir.
  3. Container Coffee'yi siler (anlaşma sona erdi). Logo dosyası
     static/uploads altında kaldığı için gerekirse admin panelinden
     tekrar eklenebilir.

Kayıtlar id ile değil ad ile bulunur; id'ler ortamdan ortama değişebilir.
Hepsi yalnızca `is_discount` işaretli kategorilerle sınırlıdır, böylece
başka kategorideki aynı adlı bir kayda dokunulmaz. Göç tekrar çalışsa da
sonuç değişmez.
"""
import re
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd9f1b3a6e742'
down_revision: Union[str, Sequence[str], None] = 'c7e3a91d4b20'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

MADRID_TEXT = (
    "Hafta içi 12.00 - 19.00 saatleri arasında %25 indirim. "
    "Hafta içi 19.00 - 23.30 saatleri ve hafta sonu %40 indirim."
)

#: "10", "%10", "10%", "12,5" gibi yalnızca bir orandan oluşan değerler.
BARE_PERCENT = re.compile(r"^%?\s*(\d+(?:[.,]\d+)?)\s*%?$")

DISCOUNT_SPONSORS = """
    SELECT s.id, s.name, s.discount
    FROM sponsor s
    JOIN sponsorcategory c ON c.id = s.category_id
    WHERE c.is_discount = true
"""


def _has_column(table: str, column: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return False
    return column in {col["name"] for col in inspector.get_columns(table)}


def upgrade() -> None:
    # Önceki göçler çalışmadıysa (sütunlar yoksa) yapılacak bir şey yok.
    if not (_has_column('sponsor', 'discount') and _has_column('sponsorcategory', 'is_discount')):
        return

    bind = op.get_bind()
    rows = bind.execute(sa.text(DISCOUNT_SPONSORS)).fetchall()

    for sponsor_id, name, discount in rows:
        lowered = (name or "").lower()

        if "container" in lowered:
            bind.execute(sa.text("DELETE FROM sponsor WHERE id = :id"), {"id": sponsor_id})
            continue

        if "madrid" in lowered:
            new_text = MADRID_TEXT
        else:
            match = BARE_PERCENT.match((discount or "").strip())
            if not match:
                continue  # zaten metin ya da boş: dokunma
            new_text = f"%{match.group(1)} indirim"

        if new_text != discount:
            bind.execute(
                sa.text("UPDATE sponsor SET discount = :text WHERE id = :id"),
                {"text": new_text, "id": sponsor_id},
            )


def downgrade() -> None:
    # İçerik göçü: eski yüzdeler ve silinen kayıt geri üretilmez.
    # Gerekirse admin panelinden düzenlenir.
    pass
