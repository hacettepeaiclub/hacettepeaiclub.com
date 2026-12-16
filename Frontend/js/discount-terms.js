/**
 * Hacettepe AI Club — Kafe anlaşması (indirim) metni ayrıştırıcı.
 *
 * Hem ana sayfa (admin.js → sponsor kartı rozeti) hem indirim sayfası
 * (indirimler.js → tablo) bu dosyayı kullanır; biçim tek yerde tanımlıdır.
 *
 * `sponsor.discount` alanının biçimi — her satır bir tarife:
 *
 *     Hafta içi 12.00 - 19.00 | %25
 *     Hafta içi 19.00 - 23.00 | %40 | %50
 *     Hafta sonu              | %40 | %50
 *
 *   1. sütun: gün / saat
 *   2. sütun: üye indirimi
 *   3. sütun (isteğe bağlı): yönetim kurulu üyelerine özel indirim
 *
 * Tek bir oran da yazılabilir: "%10 indirim", "%10" ya da yalnızca "10".
 * "|" içermeyen ve oran da olmayan satırlar not olarak, tablonun tam
 * genişliğinde gösterilir; yani eski serbest metinler bozulmaz.
 */

'use strict';

/** "25" → "%25"; "%25", "%12,5" olduğu gibi; boşsa boş. */
function normalizeDiscountRate(value) {
    const text = (value || '').trim();
    if (/^\d+([.,]\d+)?$/.test(text)) return `%${text}`;
    return text;
}

/** "%10", "10", "%10 indirim", "%10 indirim." → "%10"; değilse null. */
function simpleDiscountRate(line) {
    const match = line.match(/^%?\s*(\d+(?:[.,]\d+)?)\s*%?(?:\s+indirim)?\.?$/i);
    return match ? `%${match[1]}` : null;
}

/**
 * Bir kaydın indirim metni. Asıl alan `discount`; sütun henüz yoksa (göç
 * çalıştırılmamışsa) oran gibi görünen `tier` değeri yedek olarak kullanılır.
 * "Altın", "Platin" gibi seviye adları indirim sanılmaz.
 */
function sponsorDiscountValue(item) {
    const explicit = (item.discount || '').trim();
    if (explicit) return explicit;

    const tier = (item.tier || '').trim();
    return /[\d%]/.test(tier) ? tier : '';
}

/**
 * @return {{
 *   rows: Array<{label: string, member: string, board: string} | {note: string}>,
 *   hasSchedule: boolean,   // en az bir "gün/saat | oran" satırı var mı
 *   hasBoardRates: boolean, // en az bir satırda yönetim kurulu oranı var mı
 * }}
 */
function parseDiscountTerms(raw) {
    const lines = (raw || '')
        .split(/\r?\n/)
        .map(line => line.trim())
        .filter(Boolean);

    let hasSchedule = false;
    let hasBoardRates = false;

    const rows = lines.map(line => {
        if (line.includes('|')) {
            const [label = '', member = '', board = ''] = line.split('|').map(part => part.trim());
            hasSchedule = true;
            if (board) hasBoardRates = true;
            return {
                label,
                member: normalizeDiscountRate(member),
                board: normalizeDiscountRate(board),
            };
        }

        const rate = simpleDiscountRate(line);
        if (rate) return { label: 'Üye indirimi', member: rate, board: '' };

        return { note: line };
    });

    return { rows, hasSchedule, hasBoardRates };
}

/**
 * Tarife satırlarının etiketleri gün/saat mi ("Hafta içi 12.00 - 19.00",
 * "Hafta sonu")? Öyleyse tablo başlığında "Gün / Saat" yazar; "Yemeklerde"
 * gibi bir kapsam etiketinde başlık boş kalır, yoksa yanlış okunur.
 */
function discountLabelsAreSchedule(rows) {
    const labels = rows.filter(row => row.label).map(row => row.label);
    const dayOrTime = /\d|hafta|gün|pazartesi|salı|çarşamba|perşembe|cuma|cumartesi|pazar|sabah|öğle|akşam|gece/i;
    return labels.length > 0 && labels.every(label => dayOrTime.test(label));
}

/**
 * Ana sayfadaki küçük rozet için tek satırlık özet:
 * "%10 indirim", saat dilimli tarifede "%25 - %40 indirim".
 * Oran bulunamazsa ilk satır olduğu gibi döner.
 */
function summarizeDiscountTerms(raw) {
    const { rows } = parseDiscountTerms(raw);
    const rates = [...new Set(rows.filter(row => row.member).map(row => row.member))];

    if (rates.length === 0) {
        const first = rows.find(row => row.note);
        return first ? first.note : '';
    }

    const numeric = rate => parseFloat(rate.replace('%', '').replace(',', '.'));
    if (rates.every(rate => !Number.isNaN(numeric(rate)))) {
        rates.sort((a, b) => numeric(a) - numeric(b));
    }

    const span = rates.length === 1 ? rates[0] : `${rates[0]} - ${rates[rates.length - 1]}`;

    // Tek satırlık tarifede etiket bilgi taşır: "Yemeklerde %10 indirim".
    // (Varsayılan "Üye indirimi" etiketi eklenmez; birden çok satırda da özet kısa kalır.)
    const priced = rows.filter(row => row.member);
    if (priced.length === 1 && priced[0].label && priced[0].label !== 'Üye indirimi') {
        return `${priced[0].label} ${span} indirim`;
    }
    return `${span} indirim`;
}
