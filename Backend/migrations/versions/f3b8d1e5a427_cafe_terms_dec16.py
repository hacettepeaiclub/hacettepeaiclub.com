"""cafe terms update: drop Coffee Lab, Arena %30, Geyik food rates

Revision ID: f3b8d1e5a427
Revises: e2a6c4f8b913
Create Date: 2026-12-16 00:00:00.000000

İçerik göçü (şema değişmez). Kafe anlaşmalarındaki güncel değişiklikler:

  * Coffee Lab: anlaşma sona erdi, silinir (logo dosyası static/uploads
    altında kalır; gerekirse admin panelinden tekrar eklenebilir).
  * Arena (Game Center / Cafe): %30.
  * Geyik Cafe: yemeklerde; üyelere %10, yönetim kuruluna %15.

`discount` biçimi için bkz. Frontend/js/discount-terms.js. Kayıtlar id ile
değil ad ile ve yalnızca `is_discount` işaretli kategorilerde aranır; id'ler
ortamdan ortama değişebilir. Tekrar çalışsa da sonuç değişmez.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f3b8d1e5a427'
down_revision: Union[str, Sequence[str], None] = 'e2a6c4f8b913'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: Ad parçası (küçük harf) → yeni anlaşma metni. None: kaydı sil.
CHANGES = {
    "coffee lab": None,
    "arena": "%30 indirim",
    "geyik": "Yemeklerde | %10 | %15",
}


def _has_column(table: str, column: str) -> bool:
    inspector = sa.inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return False
    return column in {col["name"] for col in inspector.get_columns(table)}


def upgrade() -> None:
    if not (_has_column('sponsor', 'discount') and _has_column('sponsorcategory', 'is_discount')):
        return

    bind = op.get_bind()
    rows = bind.execute(sa.text("""
        SELECT s.id, s.name, s.discount
        FROM sponsor s
        JOIN sponsorcategory c ON c.id = s.category_id
        WHERE c.is_discount = true
    """)).fetchall()

    for sponsor_id, name, discount in rows:
        lowered = (name or "").lower()
        for fragment, new_text in CHANGES.items():
            if fragment not in lowered:
                continue
            if new_text is None:
                bind.execute(sa.text("DELETE FROM sponsor WHERE id = :id"), {"id": sponsor_id})
            elif new_text != discount:
                bind.execute(
                    sa.text("UPDATE sponsor SET discount = :text WHERE id = :id"),
                    {"text": new_text, "id": sponsor_id},
                )
            break


def downgrade() -> None:
    # İçerik göçü: eski metinler ve silinen kayıt geri üretilmez.
    pass
