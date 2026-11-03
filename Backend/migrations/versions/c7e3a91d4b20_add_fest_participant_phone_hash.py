"""AI FEST'26: katılımcıya telefon özeti (yoklama telefonla verilir)

Revision ID: c7e3a91d4b20
Revises: b5c8e2f4a1d7
Create Date: 2026-11-03 00:00:00.000000

Yoklama artık yalnızca cep telefonu numarasıyla veriliyor. Numara düz metin
saklanmaz; HMAC özeti `phone_hash` sütununda tutulur. Mevcut kayıtlar için
sütun boş kalır — katılımcı Excel'i /yonetim/ panelinden tekrar yüklenince dolar.
İşlemler "varsa atla" mantığıyla yazılmıştır.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
import sqlmodel


revision: str = 'c7e3a91d4b20'
down_revision: Union[str, Sequence[str], None] = 'b5c8e2f4a1d7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = 'fest_participant'
INDEX = 'ix_fest_participant_phone_hash'


def _columns() -> set:
    return {c['name'] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}


def _indexes() -> set:
    return {ix['name'] for ix in sa.inspect(op.get_bind()).get_indexes(TABLE)}


def upgrade() -> None:
    if 'phone_hash' not in _columns():
        op.add_column(TABLE, sa.Column('phone_hash', sqlmodel.sql.sqltypes.AutoString(), nullable=True))
    if INDEX not in _indexes():
        op.create_index(INDEX, TABLE, ['phone_hash'], unique=False)


def downgrade() -> None:
    if INDEX in _indexes():
        op.drop_index(INDEX, table_name=TABLE)
    if 'phone_hash' in _columns():
        op.drop_column(TABLE, 'phone_hash')
