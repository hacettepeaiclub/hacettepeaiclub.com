"""AI FEST'26 — katılımcı listesi, oturum yoklaması ve sahne çekilişi.

Akış:
  1. Admin, etkinlik kayıt sisteminden indirdiği katılımcı Excel'ini AI Fest
     yönetim panelinden (`/yonetim/`) `POST /aifest/participants/import` ile
     yükler. Liste tam senkronize edilir (members.py ile aynı mantık).
  2. Katılımcı, AI Fest sitesinden (/yoklama) cep telefonu numarasını yazar; adı
     ekranda görünür (`POST /aifest/lookup`) ve `POST /aifest/checkin` ile yoklama
     verir. Panelden açılırsa salondaki oturum kodu da istenir.
  3. Sahnede `/cekilis/` sayfası, seçilen oturuma yoklama verenler arasından
     çekiliş yapar ve kazananı `POST /aifest/raffle/{oturum}/winners` ile kaydeder.
  4. `GET /aifest/export` yoklama ve çekiliş sonuçlarını Excel olarak indirir.

Gizlilik notu: TC / okul numarası ve telefon düz metin saklanmaz (HMAC özetleri;
TC'nin son 3, telefonun son 4 hanesi tutulur). Katılımcıya hiçbir zaman liste
dökülmez; yoklama yanıtı yalnızca kişinin ilk adını içerir. Listeleme, çekiliş
ve dışa aktarma rotaları JWT ister.
"""

import hashlib
import hmac
import io
import re
import secrets
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

from fastapi import (APIRouter, Depends, File, HTTPException, Request,
                     UploadFile, status)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from database import get_session
from models import FestCheckIn, FestParticipant, FestRaffleWinner, FestSession, SiteSetting
from routers.members import ALLOWED_EXTENSIONS, MAX_FILE_SIZE, MAX_FILE_SIZE_MB, tr_lower, tr_title
from security import SECRET_KEY, get_current_user, limiter

router = APIRouter(
    prefix="/aifest",
    tags=["AI FEST'26 (Yoklama / Çekiliş)"]
)

TIMEZONE = ZoneInfo("Europe/Istanbul")

#: Kodlu oturumlar "auto" modda başlangıçtan bu kadar önce açılır…
OPEN_BEFORE = timedelta(minutes=10)
#: …ve bitişten bu kadar sonra kapanır.
CLOSE_AFTER = timedelta(minutes=20)

#: Yalnızca bu "Durum" değerlerindeki kayıtlar yoklama verebilir (küçük harf).
#: Boş küme = listedeki herkes. Örn. sadece asiller için: {"asil"}
ALLOWED_STATUSES: set = set()

#: Aynı katılımcı için art arda yanlış oturum kodu denemesi sınırı.
MAX_CODE_FAILURES = 10
CODE_LOCK_SECONDS = 10 * 60

#: Program — AI Fest sitesindeki src/data/program.ts ile aynı ID'ler.
#: Saat ve kodlar ilk kullanımda veritabanına yazılır; sonrasında yönetim
#: panelinden değiştirilir (buradaki değerler yalnızca başlangıç değeridir).
FEST_SESSIONS = [
    ("d1-s1", "2026-11-03", "10:00", "10:45", "1. Gün · 1. Oturum — Merve Benlikaş Demirbağ (Ford Otosan)"),
    ("d1-s2", "2026-11-03", "11:00", "11:45", "1. Gün · 2. Oturum — Bahar Serçin Halefoğlu (ALSE Data)"),
    ("d1-s3", "2026-11-03", "12:30", "13:15", "1. Gün · 3. Oturum — TUSAŞ Oturumu"),
    ("d1-s4", "2026-11-03", "13:30", "14:15", "1. Gün · 4. Oturum — Fatih Hattatoğlu (Wise Maple)"),
    ("d1-s5", "2026-11-03", "14:45", "15:30", "1. Gün · 5. Oturum — Dr. Sinan Onur Altınuç (Prometheus AI)"),
    ("d1-s6", "2026-11-03", "15:45", "16:30", "1. Gün · 6. Oturum — Prof. Dr. Süleyman Tosun (Yapay Zeka Odaklı Yonga Tasarımı)"),
    ("d2-s1", "2026-11-04", "10:00", "10:45", "2. Gün · 1. Oturum — Prof. Dr. Çağdaş Hakan Aladağ"),
    ("d2-s2", "2026-11-04", "11:00", "11:45", "2. Gün · 2. Oturum — Ata Seren & Azra Melis Ertan (HAVELSAN & Trendyol)"),
    ("d2-s3", "2026-11-04", "12:30", "13:15", "2. Gün · 3. Oturum — Serhat Özcan (ASELSAN Oturumu)"),
    ("d2-s4", "2026-11-04", "13:30", "14:15", "2. Gün · 4. Oturum — Ege Mert Gülderen (DeePix)"),
    ("d2-s5", "2026-11-04", "14:45", "15:30", "2. Gün · 5. Oturum — Aytaç Mestçi (MarkeFront)"),
    ("d2-s6", "2026-11-04", "15:45", "16:30", "2. Gün · 6. Oturum — Burak Tunca (PayTR)"),
]

SESSION_MODES = {"auto", "open", "closed"}
CODE_PATTERN = re.compile(r"^\d{4,6}$")


# ---------------------------------------------------------------------------
#  Yardımcılar
# ---------------------------------------------------------------------------
def now_local() -> datetime:
    """Europe/Istanbul yerel saati (oturum saatleri de bu biçimde saklanır)."""
    return datetime.now(TIMEZONE).replace(tzinfo=None)


def digits(value) -> str:
    """Hücre/girdi değerindeki rakamlar. Excel'de sayı olarak tutulan
    numaralar float gelebilir (5527980835.0); ondalık kısım atılır."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return re.sub(r"\D", "", str(value))


def hash_id(id_number: str) -> str:
    """TC / okul numarasının HMAC-SHA256 özeti.

    DİKKAT: SECRET_KEY değişirse özetler de değişir; etkinlik süresince
    değiştirmeyin (değişirse Excel'i tekrar yüklemek gerekir).
    """
    return hmac.new(SECRET_KEY.encode(), id_number.encode(), hashlib.sha256).hexdigest()


def normalize_phone(value) -> str:
    """Cep telefonunu 10 haneye indirger (5XXXXXXXXX). Excel'de 5321112233,
    "0532 111 22 33", "+90 532…" gibi biçimler gelebilir. Geçersizse ""."""
    number = digits(value)
    # Türkiye cep numaraları 5 ile başlar; önündeki 90 / 0 / 0090 / "+90 0" gibi ekleri at.
    if len(number) > 10 and number.startswith("0090"):
        number = number[4:]
    if len(number) > 10 and number.startswith("90"):
        number = number[2:]
    number = number.lstrip("0") if len(number) > 10 else number
    return number if len(number) == 10 and number.startswith("5") else ""


def hash_phone(phone10: str) -> str:
    """Telefonun HMAC özeti — numara düz metin saklanmaz, yoklamada bununla eşleşilir."""
    return hash_id(f"tel:{phone10}")


def first_name(full_name: str) -> str:
    return (full_name or "").split(" ")[0]


def random_code() -> str:
    return f"{secrets.randbelow(9000) + 1000}"


async def ensure_sessions(session: AsyncSession) -> None:
    """Programdaki oturumlar veritabanında yoksa (rastgele kodla) oluşturur.

    Var olan oturumların yalnızca başlığı FEST_SESSIONS ile eşitlenir (program
    değişince panel ve Excel güncel kalsın); kod, mod ve saatler panelden
    yönetildiği için dokunulmaz.
    """
    existing = {s.id: s for s in (await session.execute(select(FestSession))).scalars().all()}
    changed = False

    for order, (sid, day, start, end, title) in enumerate(FEST_SESSIONS):
        current = existing.get(sid)
        if current is not None:
            if current.title != title:
                current.title = title
                session.add(current)
                changed = True
            continue
        changed = True
        session.add(FestSession(
            id=sid,
            title=title,
            starts_at=datetime.fromisoformat(f"{day}T{start}"),
            ends_at=datetime.fromisoformat(f"{day}T{end}"),
            code=random_code(),
            mode="auto",
            order_index=order,
        ))
    if not changed:
        return
    try:
        await session.commit()
    except IntegrityError:
        # Eşzamanlı iki istek aynı anda oluşturmaya çalıştıysa sorun değil.
        await session.rollback()


def session_is_open(fest_session: FestSession, now: datetime) -> Optional[str]:
    """Yoklama açıksa None, kapalıysa kullanıcıya gösterilecek gerekçe."""
    if fest_session.mode == "closed":
        return "Bu oturumun yoklaması kapalı."
    if fest_session.mode == "open":
        return None
    if now < fest_session.starts_at - OPEN_BEFORE:
        return "Bu oturumun yoklaması henüz açılmadı."
    if now > fest_session.ends_at + CLOSE_AFTER:
        return "Bu oturumun yoklama süresi doldu."
    return None


# Yanlış kod denemeleri (katılımcı başına). Tek süreçli uvicorn için yeterli;
# kampüs Wi-Fi'ında yüzlerce kişi aynı IP'den çıktığı için IP bazlı sıkı sınır
# konamıyor, kaba kuvvet bu sayaçla engelleniyor.
_code_failures: Dict[int, List[float]] = {}


def _recent_failures(participant_id: int) -> List[float]:
    cutoff = time.monotonic() - CODE_LOCK_SECONDS
    attempts = [t for t in _code_failures.get(participant_id, []) if t > cutoff]
    _code_failures[participant_id] = attempts
    return attempts


# ---------------------------------------------------------------------------
#  Excel ayrıştırma
# ---------------------------------------------------------------------------
def _cell_text(value) -> str:
    return "" if value is None else str(value).strip()


def _locate_header(rows: List[list]) -> tuple:
    """Başlık satırını ve sütunları bulur. Sütun sırası değişebilir; ilk 10
    satırda "Ad Soyad" ve "TC / Okul No" başlıkları aranır."""
    for index, row in enumerate(rows[:10]):
        labels = {pos: tr_lower(_cell_text(cell)) for pos, cell in enumerate(row)}

        def find(*needles):
            return next((pos for pos, text in labels.items() if any(n in text for n in needles)), None)

        columns = {
            "name": find("ad soyad", "adı soyadı"),
            "id": find("okul no", "tc"),
            "phone": find("gsm", "telefon"),
            "email": find("email", "e-posta", "eposta"),
            "type": find("tip"),
            "status": find("durum"),
        }
        if columns["name"] is not None and columns["phone"] is not None:
            return index, columns

    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail='Excel dosyasında "Ad Soyad" ve "GSM" başlıklı sütunlar bulunamadı. '
               'Lütfen kayıt sisteminden indirdiğiniz katılımcı listesini değiştirmeden yükleyin.'
    )


def parse_participant_workbook(content: bytes) -> tuple:
    """Katılımcı Excel'ini kayıtlara çevirir. @return (kayıtlar, özet)"""
    import openpyxl

    try:
        workbook = openpyxl.load_workbook(io.BytesIO(content), data_only=True, read_only=True)
    except Exception as exc:
        print(f"!!! AIFEST IMPORT PARSE ERROR !!!: {exc}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Excel dosyası okunamadı. Dosya bozuk olabilir ya da .xlsx biçiminde değil."
        )

    try:
        sheet = workbook.worksheets[0]
        rows = [list(row) for row in sheet.iter_rows(values_only=True)]
    finally:
        workbook.close()

    header_index, col = _locate_header(rows)

    def cell(row, key):
        position = col[key]
        return row[position] if position is not None and position < len(row) else None

    records: Dict[str, dict] = {}
    seen_phones: set = set()
    problems: List[dict] = []
    summary = {"file_rows": 0, "skipped_empty": 0, "skipped_invalid": 0, "duplicates": 0}

    for excel_row, row in enumerate(rows[header_index + 1:], start=header_index + 2):
        full_name = _cell_text(cell(row, "name"))
        if not full_name:
            summary["skipped_empty"] += 1
            continue
        summary["file_rows"] += 1

        id_number = digits(cell(row, "id"))
        phone = normalize_phone(cell(row, "phone"))
        if not phone:
            summary["skipped_invalid"] += 1
            problems.append({"row": excel_row, "name": tr_title(full_name),
                             "reason": "Cep telefonu boş ya da geçersiz (05XX XXX XX XX olmalı)"})
            continue

        # Kimlik: TC / okul no varsa o, yoksa telefon (eski yüklemelerle uyumlu kalsın diye TC öncelikli).
        key = id_number if len(id_number) >= 5 else f"tel:{phone}"
        if key in records or phone in seen_phones:
            summary["duplicates"] += 1
            problems.append({"row": excel_row, "name": tr_title(full_name),
                             "reason": "Aynı telefon / TC ile listede daha önce geçiyor (ilk satır alındı)"})
            continue
        seen_phones.add(phone)

        records[key] = {
            "id_hash": hash_id(key),
            "id_tail": (id_number if len(id_number) >= 5 else phone)[-3:],
            "full_name": tr_title(full_name),
            "email": _cell_text(cell(row, "email")).lower() or None,
            "phone_last4": phone[-4:],
            "phone_hash": hash_phone(phone),
            "participant_type": _cell_text(cell(row, "type")) or None,
            "status": _cell_text(cell(row, "status")) or None,
        }

    summary["problems"] = problems
    return list(records.values()), summary


# ---------------------------------------------------------------------------
#  Katılımcı listesi (admin)
# ---------------------------------------------------------------------------
@router.post("/participants/import")
async def import_participants(
        file: UploadFile = File(...),
        session: AsyncSession = Depends(get_session),
        current_user: str = Depends(get_current_user)
):
    """Katılımcı Excel'ini yükler ve listeyi TAM senkronize eder. Dosyada
    olmayanlar silinmez (yoklamaları bağlı), pasife alınır."""
    if not file.filename:
        raise HTTPException(status_code=400, detail="Dosya adı okunamadı. Lütfen dosyayı tekrar seçin.")

    extension = ("." + file.filename.rsplit(".", 1)[-1].lower()) if "." in file.filename else ""
    if extension not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Geçersiz dosya formatı ({extension or 'uzantısız'}). "
                   f"İzin verilenler: {', '.join(sorted(ALLOWED_EXTENSIONS))}"
        )

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Yüklenen dosya boş.")
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(status_code=413, detail=f"Dosya çok büyük. En fazla {MAX_FILE_SIZE_MB} MB yükleyebilirsiniz.")

    records, summary = parse_participant_workbook(content)
    if not records:
        raise HTTPException(
            status_code=400,
            detail="Dosyada geçerli katılımcı satırı bulunamadı; liste değiştirilmedi."
        )

    existing = {p.id_hash: p for p in (await session.execute(select(FestParticipant))).scalars().all()}
    now = datetime.now()
    added = updated = deactivated = 0

    for record in records:
        participant = existing.get(record["id_hash"])
        if participant is None:
            session.add(FestParticipant(**record, is_active=True, updated_at=now))
            added += 1
            continue

        changed = not participant.is_active or any(getattr(participant, k) != v for k, v in record.items())
        if changed:
            for key, value in record.items():
                setattr(participant, key, value)
            participant.is_active = True
            participant.updated_at = now
            session.add(participant)
            updated += 1

    incoming = {record["id_hash"] for record in records}
    for id_hash, participant in existing.items():
        if id_hash not in incoming and participant.is_active:
            participant.is_active = False
            participant.updated_at = now
            session.add(participant)
            deactivated += 1

    await session.commit()

    return {
        "message": f"{len(records)} katılımcı işlendi.",
        "parsed": len(records),
        "added": added,
        "updated": updated,
        "deactivated": deactivated,
        **summary,
    }


@router.get("/stats")
async def fest_stats(
        session: AsyncSession = Depends(get_session),
        current_user: str = Depends(get_current_user)
):
    """Yönetim paneli özeti: katılımcı sayıları ve oturum başına yoklama."""
    await ensure_sessions(session)

    active = await session.scalar(
        select(func.count()).select_from(FestParticipant).where(FestParticipant.is_active == True)  # noqa: E712
    )
    total = await session.scalar(select(func.count()).select_from(FestParticipant))
    last_updated = await session.scalar(select(func.max(FestParticipant.updated_at)))
    unique_attendees = await session.scalar(select(func.count(func.distinct(FestCheckIn.participant_id))))

    return {
        "participants_active": active or 0,
        "participants_total": total or 0,
        "last_updated": last_updated,
        "unique_attendees": unique_attendees or 0,
    }


# ---------------------------------------------------------------------------
#  Oturumlar (admin)
# ---------------------------------------------------------------------------
class SessionUpdate(BaseModel):
    code: Optional[str] = None
    mode: Optional[str] = None
    starts_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None


@router.get("/sessions")
async def list_sessions(
        session: AsyncSession = Depends(get_session),
        current_user: str = Depends(get_current_user)
):
    """Oturumlar, kodları ve yoklama sayıları — yalnızca yetkililer."""
    await ensure_sessions(session)

    counts = dict((await session.execute(
        select(FestCheckIn.session_id, func.count()).group_by(FestCheckIn.session_id)
    )).all())
    sessions = (await session.execute(select(FestSession).order_by(FestSession.order_index))).scalars().all()
    now = now_local()

    return [
        {
            "id": s.id,
            "title": s.title,
            "starts_at": s.starts_at,
            "ends_at": s.ends_at,
            "code": s.code,
            "mode": s.mode,
            "is_open": session_is_open(s, now) is None,
            "checkin_count": counts.get(s.id, 0),
        }
        for s in sessions
    ]


@router.put("/sessions/{session_id}")
async def update_session(
        session_id: str,
        data: SessionUpdate,
        session: AsyncSession = Depends(get_session),
        current_user: str = Depends(get_current_user)
):
    await ensure_sessions(session)
    fest_session = await session.get(FestSession, session_id)
    if not fest_session:
        raise HTTPException(status_code=404, detail="Oturum bulunamadı.")

    if data.code is not None:
        if not CODE_PATTERN.match(data.code):
            raise HTTPException(status_code=400, detail="Oturum kodu 4-6 haneli bir sayı olmalı.")
        fest_session.code = data.code
    if data.mode is not None:
        if data.mode not in SESSION_MODES:
            raise HTTPException(status_code=400, detail="Geçersiz mod. auto / open / closed olmalı.")
        fest_session.mode = data.mode
    if data.starts_at is not None:
        fest_session.starts_at = data.starts_at.replace(tzinfo=None)
    if data.ends_at is not None:
        fest_session.ends_at = data.ends_at.replace(tzinfo=None)
    if fest_session.ends_at <= fest_session.starts_at:
        raise HTTPException(status_code=400, detail="Bitiş saati başlangıçtan sonra olmalı.")

    session.add(fest_session)
    await session.commit()
    return {"message": "Oturum güncellendi."}


# ---------------------------------------------------------------------------
#  Yoklama (herkese açık)
# ---------------------------------------------------------------------------
class CheckInRequest(BaseModel):
    session_id: str = Field(max_length=20)
    phone: str = Field(max_length=20)
    # Yalnızca /yonetim/ panelinde "Oturum kodu iste" açıksa zorunlu.
    code: Optional[str] = Field(default=None, max_length=6)


class LookupRequest(BaseModel):
    phone: str = Field(max_length=20)


NOT_FOUND_MESSAGE = "Bu numarayla kayıt bulunamadı. Kayıt olurken yazdığın cep telefonunu gir."
INVALID_PHONE_MESSAGE = "Geçerli bir cep telefonu numarası gir (05XX XXX XX XX)."


async def _participant_by_phone(session: AsyncSession, phone10: str) -> Optional[FestParticipant]:
    return (await session.execute(
        select(FestParticipant).where(
            FestParticipant.phone_hash == hash_phone(phone10),
            FestParticipant.is_active == True,  # noqa: E712
        ).limit(1)
    )).scalar_one_or_none()


@router.post("/lookup")
@limiter.limit("600/minute")
async def lookup_participant(
        request: Request,
        data: LookupRequest,
        session: AsyncSession = Depends(get_session)
):
    """Yoklama formu: numara yazılınca ad soyadı gösterir (kişi doğru kaydı seçtiğini görsün)."""
    phone10 = normalize_phone(data.phone)
    if not phone10:
        raise HTTPException(status_code=400, detail=INVALID_PHONE_MESSAGE)
    participant = await _participant_by_phone(session, phone10)
    if not participant:
        raise HTTPException(status_code=404, detail=NOT_FOUND_MESSAGE)
    return {"full_name": participant.full_name}


@router.post("/checkin")
# Kampüs Wi-Fi'ında salondaki herkes aynı IP'den çıkabildiği için cömert bir sınır.
@limiter.limit("600/minute")
async def check_in(
        request: Request,
        data: CheckInRequest,
        session: AsyncSession = Depends(get_session)
):
    phone10 = normalize_phone(data.phone)
    if not phone10:
        raise HTTPException(status_code=400, detail=INVALID_PHONE_MESSAGE)
    require_code = await _get_flag(session, REQUIRE_CODE_KEY, default=REQUIRE_CODE_DEFAULT)
    code = digits(data.code)
    if require_code and not code:
        raise HTTPException(status_code=400, detail="Salondaki ekranda yazan oturum kodunu gir.")

    await ensure_sessions(session)
    fest_session = await session.get(FestSession, data.session_id)
    if not fest_session:
        raise HTTPException(status_code=404, detail="Oturum bulunamadı.")

    closed_reason = session_is_open(fest_session, now_local())
    if closed_reason:
        raise HTTPException(status_code=403, detail=closed_reason)

    participant = await _participant_by_phone(session, phone10)
    if not participant:
        raise HTTPException(status_code=404, detail=NOT_FOUND_MESSAGE)

    if ALLOWED_STATUSES and tr_lower(participant.status or "") not in ALLOWED_STATUSES:
        raise HTTPException(status_code=403, detail="Kaydın bu etkinlik için onaylı görünmüyor. Lütfen görevlilere başvur.")

    if require_code:
        failures = _recent_failures(participant.id)
        if len(failures) >= MAX_CODE_FAILURES:
            raise HTTPException(status_code=429, detail="Çok fazla hatalı kod denemesi. Biraz sonra tekrar dene.")
        if not hmac.compare_digest(fest_session.code, code):
            failures.append(time.monotonic())
            raise HTTPException(status_code=400, detail="Oturum kodu hatalı. Salondaki ekranı kontrol et.")

    already = await session.scalar(
        select(FestCheckIn.id).where(
            FestCheckIn.session_id == fest_session.id,
            FestCheckIn.participant_id == participant.id,
        )
    )
    if not already:
        session.add(FestCheckIn(session_id=fest_session.id, participant_id=participant.id))
        try:
            await session.commit()
        except IntegrityError:
            # Aynı anda iki kez gönderildi; ilk kayıt yeterli.
            await session.rollback()
            already = True

    return {
        "full_name": participant.full_name,
        "first_name": first_name(participant.full_name),
        "already_checked_in": bool(already),
    }


# ---------------------------------------------------------------------------
#  Çekiliş (admin)
# ---------------------------------------------------------------------------
class WinnerCreate(BaseModel):
    participant_id: int


async def _active_winners(session: AsyncSession) -> List[dict]:
    rows = (await session.execute(
        select(FestRaffleWinner, FestParticipant)
        .join(FestParticipant, FestParticipant.id == FestRaffleWinner.participant_id)
        .where(FestRaffleWinner.is_void == False)  # noqa: E712
        .order_by(FestRaffleWinner.created_at)
    )).all()
    return [
        {
            "id": winner.id,
            "session_id": winner.session_id,
            "participant_id": participant.id,
            "full_name": participant.full_name,
            "id_tail": participant.id_tail,
            "created_at": winner.created_at,
        }
        for winner, participant in rows
    ]


@router.get("/raffle/{session_id}")
async def raffle_pool(
        session_id: str,
        session: AsyncSession = Depends(get_session),
        current_user: str = Depends(get_current_user)
):
    """Oturuma yoklama verenler + tüm etkinlikteki geçerli kazananlar."""
    await ensure_sessions(session)
    if not await session.get(FestSession, session_id):
        raise HTTPException(status_code=404, detail="Oturum bulunamadı.")

    rows = (await session.execute(
        select(FestParticipant, FestCheckIn.created_at)
        .join(FestCheckIn, FestCheckIn.participant_id == FestParticipant.id)
        .where(FestCheckIn.session_id == session_id)
        .order_by(FestCheckIn.created_at)
    )).all()

    return {
        "attendees": [
            {"participant_id": p.id, "full_name": p.full_name, "id_tail": p.id_tail,
             "participant_type": p.participant_type, "checked_in_at": checked_in_at}
            for p, checked_in_at in rows
        ],
        "winners": await _active_winners(session),
    }


@router.post("/raffle/{session_id}/winners")
async def record_winner(
        session_id: str,
        data: WinnerCreate,
        session: AsyncSession = Depends(get_session),
        current_user: str = Depends(get_current_user)
):
    checked_in = await session.scalar(
        select(FestCheckIn.id).where(
            FestCheckIn.session_id == session_id,
            FestCheckIn.participant_id == data.participant_id,
        )
    )
    if not checked_in:
        raise HTTPException(status_code=400, detail="Bu kişi bu oturumun yoklama listesinde yok.")

    winner = FestRaffleWinner(session_id=session_id, participant_id=data.participant_id)
    session.add(winner)
    await session.commit()
    await session.refresh(winner)
    return {"id": winner.id, "message": "Kazanan kaydedildi."}


@router.get("/raffle-winners")
async def list_winners(
        session: AsyncSession = Depends(get_session),
        current_user: str = Depends(get_current_user)
):
    return await _active_winners(session)


@router.post("/raffle-winners/{winner_id}/void")
async def void_winner(
        winner_id: int,
        session: AsyncSession = Depends(get_session),
        current_user: str = Depends(get_current_user)
):
    """Kazananı iptal eder (kişi tekrar çekilişe girebilir). Kayıt silinmez."""
    winner = await session.get(FestRaffleWinner, winner_id)
    if not winner:
        raise HTTPException(status_code=404, detail="Kazanan kaydı bulunamadı.")
    winner.is_void = True
    session.add(winner)
    await session.commit()
    return {"message": "Kazanan iptal edildi."}


# ---------------------------------------------------------------------------
#  Excel dışa aktarma (admin)
# ---------------------------------------------------------------------------
@router.get("/export")
async def export_attendance(
        session: AsyncSession = Depends(get_session),
        current_user: str = Depends(get_current_user)
):
    """Yoklama + çekiliş sonuçları (.xlsx). Sayfalar: Özet, Yoklama, Çekiliş."""
    import openpyxl
    from openpyxl.styles import Font

    await ensure_sessions(session)
    sessions = (await session.execute(select(FestSession).order_by(FestSession.order_index))).scalars().all()
    titles = {s.id: s.title for s in sessions}

    checkins = (await session.execute(
        select(FestCheckIn, FestParticipant)
        .join(FestParticipant, FestParticipant.id == FestCheckIn.participant_id)
        .order_by(FestCheckIn.created_at)
    )).all()
    winners = (await session.execute(
        select(FestRaffleWinner, FestParticipant)
        .join(FestParticipant, FestParticipant.id == FestRaffleWinner.participant_id)
        .order_by(FestRaffleWinner.created_at)
    )).all()

    workbook = openpyxl.Workbook()

    summary = workbook.active
    summary.title = "Özet"
    summary.append(["Oturum ID", "Oturum", "Başlangıç", "Yoklama Sayısı"])
    per_session: Dict[str, int] = {}
    for checkin, _ in checkins:
        per_session[checkin.session_id] = per_session.get(checkin.session_id, 0) + 1
    for s in sessions:
        summary.append([s.id, s.title, s.starts_at.strftime("%d.%m.%Y %H:%M"), per_session.get(s.id, 0)])
    summary.append([])
    summary.append(["", "Farklı katılımcı sayısı", "", len({p.id for _, p in checkins})])

    attendance = workbook.create_sheet("Yoklama")
    attendance.append(["Zaman", "Oturum ID", "Oturum", "Ad Soyad", "Email", "Tip", "Durum", "No (son 3)"])
    for checkin, p in checkins:
        attendance.append([checkin.created_at.strftime("%d.%m.%Y %H:%M:%S"), checkin.session_id,
                           titles.get(checkin.session_id, ""), p.full_name, p.email, p.participant_type,
                           p.status, p.id_tail])

    raffle = workbook.create_sheet("Çekiliş")
    raffle.append(["Zaman", "Oturum ID", "Oturum", "Ad Soyad", "Email", "No (son 3)", "Durum"])
    for winner, p in winners:
        raffle.append([winner.created_at.strftime("%d.%m.%Y %H:%M:%S"), winner.session_id,
                       titles.get(winner.session_id, ""), p.full_name, p.email, p.id_tail,
                       "İptal" if winner.is_void else "Geçerli"])

    for sheet in workbook.worksheets:
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        sheet.freeze_panes = "A2"
        for column in sheet.columns:
            width = max((len(str(c.value)) for c in column if c.value is not None), default=8)
            sheet.column_dimensions[column[0].column_letter].width = min(width + 2, 60)

    buffer = io.BytesIO()
    workbook.save(buffer)
    buffer.seek(0)

    filename = f"aifest26_yoklama_{now_local():%Y%m%d_%H%M}.xlsx"
    return StreamingResponse(
        buffer,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------------------------------------------------------------------------
#  Site ayarları (AI Fest sitesi)
# ---------------------------------------------------------------------------
#: Ana sayfada (mobil) "Yoklamaya Gir" butonu ve yoklamada oturum kodu istenip
#: istenmeyeceği. Değerler SiteSetting tablosunda tutulur (göç gerektirmez);
#: /yonetim/ panelindeki anahtarlarla değişir.
CHECKIN_BUTTON_KEY = "aifest_checkin_button"
REQUIRE_CODE_KEY = "aifest_require_code"
#: Ayar hiç kaydedilmemişse: kod istenmez (yalnızca telefon numarası yeter).
REQUIRE_CODE_DEFAULT = False

_FLAG_DESCRIPTIONS = {
    CHECKIN_BUTTON_KEY: "AI Fest ana sayfası: mobilde 'Yoklamaya Gir' butonu (1 = açık)",
    REQUIRE_CODE_KEY: "AI Fest yoklaması: salondaki oturum kodu istensin mi (1 = evet)",
}


class FestConfig(BaseModel):
    checkin_button: bool
    require_code: bool


class FestConfigUpdate(BaseModel):
    checkin_button: Optional[bool] = None
    require_code: Optional[bool] = None


async def _get_flag(session: AsyncSession, key: str, default: bool = False) -> bool:
    setting = (await session.execute(select(SiteSetting).where(SiteSetting.key == key))).scalar_one_or_none()
    return default if setting is None else setting.value == "1"


async def _set_flag(session: AsyncSession, key: str, enabled: bool) -> None:
    value = "1" if enabled else "0"
    setting = (await session.execute(select(SiteSetting).where(SiteSetting.key == key))).scalar_one_or_none()
    if setting is None:
        setting = SiteSetting(key=key, value=value, description=_FLAG_DESCRIPTIONS.get(key))
    setting.value = value
    session.add(setting)
    try:
        await session.commit()
    except IntegrityError:
        # Aynı anda iki kez oluşturulmaya çalışıldı; mevcut kaydı güncelle.
        await session.rollback()
        setting = (await session.execute(select(SiteSetting).where(SiteSetting.key == key))).scalar_one()
        setting.value = value
        session.add(setting)
        await session.commit()


async def _read_config(session: AsyncSession) -> FestConfig:
    return FestConfig(
        checkin_button=await _get_flag(session, CHECKIN_BUTTON_KEY),
        require_code=await _get_flag(session, REQUIRE_CODE_KEY, default=REQUIRE_CODE_DEFAULT),
    )


@router.get("/config", response_model=FestConfig)
async def get_config(session: AsyncSession = Depends(get_session)):
    """Herkese açık: AI Fest sitesinin anlık ayarları."""
    return await _read_config(session)


@router.put("/config", response_model=FestConfig)
async def update_config(
        data: FestConfigUpdate,
        session: AsyncSession = Depends(get_session),
        current_user: str = Depends(get_current_user)
):
    """Yalnızca gönderilen alanları değiştirir."""
    if data.checkin_button is not None:
        await _set_flag(session, CHECKIN_BUTTON_KEY, data.checkin_button)
    if data.require_code is not None:
        await _set_flag(session, REQUIRE_CODE_KEY, data.require_code)
    return await _read_config(session)
