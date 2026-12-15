"""Coffee de Madrid: sentence -> tariff table rows (with board member rate)

Revision ID: e2a6c4f8b913
Revises: d9f1b3a6e742
Create Date: 2026-12-15 00:00:00.000000

İçerik göçü (şema değişmez). İndirim sayfası `sponsor.discount` alanını artık
tablo olarak gösteriyor; her satır "Gün / saat | Üye oranı | Yönetim kurulu
oranı" (bkz. Frontend/js/discount-terms.js). Bu göç Coffee de Madrid'in cümle
hâlindeki metnini bu biçime çevirir ve yönetim kuruluna özel %50'yi (önceden
sayfada sabit kodluydu) veriye taşır:

    Hafta içi 12.00 - 19.00 | %25
    Hafta içi 19.00 - 23.00 | %40 | %50
    Hafta sonu | %40 | %50

Oranlar ve akşam diliminin bitiş saati mevcut metinden okunur; admin
panelinde yapılmış değişiklikler (ör. 23.30 → 23.00) korunur. Metin zaten
tablo biçimindeyse ("|" içeriyorsa) ya da beklenen kalıba uymuyorsa hiçbir
şeye dokunulmaz; o durumda admin panelinden elle düzenlenir.
"""
import re
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e2a6c4f8b913'
down_revision: Union[str, Sequence[str], None] = 'd9f1b3a6e742'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: Yönetim kurulu üyelerine %40 indirimler yerine uygulanan oran.
BOARD_RATE = "%50"

#: "Hafta içi 12.00 - 19.00 ... %25 ... 19.00 - 23.00 ... hafta sonu %40"
SENTENCE = re.compile(
    r"12[.:]00\s*-\s*19[.:]00.*?%\s*(\d+)"          # gündüz oranı
    r".*?19[.:]00\s*-\s*(\d{1,2}[.:]\d{2})"         # akşam diliminin bitişi
    r".*?hafta\s+sonu.*?%\s*(\d+)",                 # akşam + hafta sonu oranı
    re.IGNORECASE | re.DOTALL,
)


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
        text = discount or ""
        if "madrid" not in (name or "").lower() or "|" in text:
            continue

        match = SENTENCE.search(text)
        if not match:
            continue

        day_rate, evening_end, evening_rate = match.groups()
        evening_end = evening_end.replace(":", ".")
        table = "\n".join([
            f"Hafta içi 12.00 - 19.00 | %{day_rate}",
            f"Hafta içi 19.00 - {evening_end} | %{evening_rate} | {BOARD_RATE}",
            f"Hafta sonu | %{evening_rate} | {BOARD_RATE}",
        ])
        bind.execute(
            sa.text("UPDATE sponsor SET discount = :text WHERE id = :id"),
            {"text": table, "id": sponsor_id},
        )


def downgrade() -> None:
    # İçerik göçü: eski cümle geri üretilmez; gerekirse admin panelinden düzenlenir.
    pass
