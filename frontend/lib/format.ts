// Formato de nombres para UI. Los nombres del censo vienen en
// mayúsculas y con el artículo en paréntesis al final:
// "PLAYA GAVIOTAS (LAS)"          -> "Playa de las Gaviotas"
// "PLAYA BOBO (EL)"               -> "Playa del Bobo"
// "PLAYA MEDANO (EL)-CHICA"       -> "Playa del Médano-Chica"
// "PLAYA ABADES (LOS ABRIGUITOS)" -> "Playa Abades (Los Abriguitos)"
//   (el paréntesis solo se mueve si es un artículo suelto; un alias
//   como "Los Abriguitos" se queda donde está)

import { PM_SUFFIX, pmTagOf } from './pm';
import { arenalAlias, zoneName } from './zones';

const CONNECTORS = new Set(['de', 'del', 'y', 'e', 'en', 'a', 'o', 'u']);
const ARTICLES = new Set(['el', 'la', 'los', 'las']);
// Números romanos de nombres compuestos ("Troya II", "Américas I"):
// siempre en mayúsculas, no "Ii".
const ROMANS = new Set(['i', 'ii', 'iii', 'iv', 'v', 'vi']);

// La fuente omite acentos en mayúsculas; los restauramos en los
// topónimos conocidos al capitalizar.
const ACCENTS: Record<string, string> = {
  medano: 'médano',
  jardin: 'jardín',
  guios: 'guíos',
  guimar: 'güímar',
  americas: 'américas',
  camison: 'camisón',
  jaquita: 'jaquita',
  almaciga: 'almáciga',
  mendez: 'méndez',
  hernandez: 'hernández',
  caleton: 'caletón',
  poris: 'porís',
  romantico: 'romántico',
  // variantes con el carácter corrupto de la fuente ya eliminado
  amricas: 'américas',
  camisn: 'camisón',
  gimar: 'güímar',
};

// Capitaliza estilo español: "Playa de las Gaviotas", "Paseo de las
// Palmeras". Los conectores van en minúscula y los artículos solo en
// minúscula tras "de" ("de la Arena" sí, "El Cabezo" no).
export const capName = (name: string) => {
  let prev = '';
  return name
    .toLowerCase()
    .replace(/�/g, '')
    .split(/([a-záéíóúñü]+)/i)
    .map((p) => {
      if (!/^[a-záéíóúñü]+$/i.test(p)) return p;
      const w = ACCENTS[p] ?? p;
      if (ROMANS.has(w)) {
        prev = w;
        return w.toUpperCase();
      }
      const lower =
        prev !== '' &&
        (CONNECTORS.has(w) || (ARTICLES.has(w) && prev === 'de'));
      const out = lower ? w : w[0].toUpperCase() + w.slice(1);
      prev = w;
      return out;
    })
    .join('');
};

// "2026-09-14" -> "14/09/2026"
export const fmtDate = (iso: string) => {
  const [y, m, d] = iso.split('-');
  return `${d}/${m}/${y}`;
};

// "2026-09-14" -> "14/09/26" — filas densas donde el año se repite
// (hemeroteca del emisario); el formato largo queda para banners
export const fmtDateShort = (iso: string) => {
  const [y, m, d] = iso.split('-');
  return `${d}/${m}/${y.slice(2)}`;
};

// Nombre editorial del medio: la ingesta a veces guarda el dominio
// ("eldia.es") o variantes de la cabecera — la ficha siempre muestra
// el nombre del periódico. Sin entrada en el mapa se devuelve tal
// cual: mejor un dominio honesto que un nombre inventado
const NEWS_SOURCE_NAMES: Record<string, string> = {
  'eldia.es': 'El Día',
  'www.eldia.es': 'El Día',
  eldía: 'El Día',
  'el día': 'El Día',
  'diario de avisos': 'Diario de Avisos',
  'diariodeavisos.es': 'Diario de Avisos',
  'diariodeavisos.elespanol.com': 'Diario de Avisos',
  'canarias7.es': 'Canarias7',
  canarias7: 'Canarias7',
  'europapress.es': 'Europa Press',
  'europa press': 'Europa Press',
  'laopinion.es': 'La Opinión de Tenerife',
  'laopiniondetenerife.es': 'La Opinión de Tenerife',
  'la opinión': 'La Opinión de Tenerife',
  'atlanticohoy.com': 'Atlántico Hoy',
  'atlántico hoy': 'Atlántico Hoy',
  'canariasenpleno.es': 'Canarias en Pleno',
  'canarias en pleno': 'Canarias en Pleno',
  'tenerifeahora.com': 'Tenerife Ahora',
  'tenerife ahora': 'Tenerife Ahora',
};
export const newsSourceLabel = (s: string | null | undefined): string =>
  s ? (NEWS_SOURCE_NAMES[s.trim().toLowerCase()] ?? s) : '';

export const fmtDistance = (m: number) =>
  m < 1000 ? `${Math.round(m)} m` : `${(m / 1000).toFixed(1)} km`;

// Duración legible: bajo el año, días a secas ("45 días"); a partir
// de 365 días (Benijo, Los Patos — miles) se desglosa en años y
// meses: "2 años", "1 año y 3 meses". A esa escala la precisión de
// días es ruido
export const formatDays = (days: number): string => {
  if (days < 365) return `${days} ${days === 1 ? 'día' : 'días'}`;
  const months = Math.round(days / 30.4375);
  const y = Math.floor(months / 12);
  const m = months % 12;
  const yrs = `${y} ${y === 1 ? 'año' : 'años'}`;
  return m ? `${yrs} y ${m} ${m === 1 ? 'mes' : 'meses'}` : yrs;
};

// Desfase entre el papel y la valla, comparando fechas de INICIO
// (el fin no cuenta: la reapertura siempre espera muestra limpia).
// El acta de Sanidad se fecha desde la muestra y el cierre físico
// llega con el bando — el papel corre ~1-2 días por delante en toda
// la isla, aunque a veces al revés (acta tardía: la playa ya estaba
// vallada sin que el mapa lo supiera). <1 día → nada que contar
export const actaOffsetNote = (
  officialOpenedAt: string,
  openedAt: string,
): string | null => {
  const acta = Date.parse(`${officialOpenedAt}T00:00:00Z`);
  const phys = Date.parse(`${openedAt}T00:00:00Z`);
  if (isNaN(acta) || isNaN(phys)) return null;
  const diff = Math.round((phys - acta) / 86400000);
  if (!diff) return null;
  return diff > 0
    ? `cerró ${formatDays(diff)} después`
    : `la playa ya llevaba ${formatDays(-diff)} cerrada`;
};

// ISO parcial (closed_since): "2024" -> "2024", "2024-07" ->
// "jul-2024", "2024-07-15" -> "15/07/2024". La fuente solo afirma la
// precisión que dice; no inventamos día ni mes
const MONTHS_SHORT = [
  'ene',
  'feb',
  'mar',
  'abr',
  'may',
  'jun',
  'jul',
  'ago',
  'sep',
  'oct',
  'nov',
  'dic',
];
// Meses en nombre completo ("entre noviembre y enero")
export const MONTHS_FULL = [
  'enero',
  'febrero',
  'marzo',
  'abril',
  'mayo',
  'junio',
  'julio',
  'agosto',
  'septiembre',
  'octubre',
  'noviembre',
  'diciembre',
];
export const fmtPartialDate = (iso: string) => {
  const parts = iso.split('-');
  if (parts.length === 1) return parts[0];
  if (parts.length === 2) {
    const m = Number(parts[1]);
    return `${MONTHS_SHORT[m - 1] ?? parts[1]}-${parts[0]}`;
  }
  return fmtDate(iso);
};

// "2026-09-03" → "3 sep" (sin año) / "3 sep 2026"
const fmtDayMonth = (iso: string, withYear: boolean) => {
  const [y, m, d] = iso.slice(0, 10).split('-');
  return `${Number(d)} ${MONTHS_SHORT[Number(m) - 1] ?? m}${withYear ? ` ${y}` : ''}`;
};

// Rango corto de un episodio: "3 sep → 9 oct". `refYear` es el año
// que el contexto ya dice (cabecera de mes, año seleccionado): si el
// episodio es de ese año no se repite; si no, el año va una vez al
// final ("3 sep → 9 oct 2025") o en ambos extremos si cruza de año.
// Abierto → "desde el 8 jul 2024". null = el contexto no da año
export const fmtSpan = (
  start: string,
  end: string | null,
  refYear: number | null,
) => {
  const sy = Number(start.slice(0, 4));
  const showYear = sy !== refYear;
  if (end === null) return `desde el ${fmtDayMonth(start, showYear)}`;
  const crosses = Number(end.slice(0, 4)) !== sy;
  return `${fmtDayMonth(start, crosses)} → ${fmtDayMonth(end, crosses || showYear)}`;
};

// Cierre vigente cuya última noticia tiene >6 meses: no caduca (un
// acantilado no se arregla solo) pero el lector debe saber desde
// cuándo nadie lo cuenta — "sin noticias desde ene 2014"
const STALE_NEWS_DAYS = 180;
export const staleNewsNote = (
  closedAt: string | null,
  lastNewsAt: string | null | undefined,
  now: Date = new Date(),
) => {
  if (closedAt !== null || !lastNewsAt) return null;
  const age =
    (now.getTime() - Date.parse(lastNewsAt.slice(0, 10))) / 86_400_000;
  if (age <= STALE_NEWS_DAYS) return null;
  const m = Number(lastNewsAt.slice(5, 7));
  return `sin noticias desde ${MONTHS_SHORT[m - 1]} ${lastNewsAt.slice(0, 4)}`;
};

const ARTICLE_PAREN = /\s*\((EL|LA|LOS|LAS)\)/i;
const DE_FORMS: Record<string, string> = {
  el: 'del',
  la: 'de la',
  los: 'de los',
  las: 'de las',
};

// Nombres de display curados: denominaciones del censo que nadie
// usa en la calle. Clave = nombre base del censo en mayúsculas.
// "PLAYA GUIOS-LOS GIGANTES (ARGEL)" es la playa de los Guíos
const DISPLAY_NAMES: Record<string, string> = {
  'PLAYA GUIOS-LOS GIGANTES (ARGEL)': 'Playa de los Guíos',
};

export const displayBeachName = (raw: string) => {
  const override = DISPLAY_NAMES[beachBaseName(raw).toUpperCase()];
  if (override) return override;
  // El censo escribe el guion compuesto con espacios sueltos
  // ("VALLESECO- EL BLOQUE", "X -Y"): siempre pegado, como el resto
  const name = raw.replace(/(\S)\s*-\s*(?=\S)/g, '$1-');
  const m = name.match(ARTICLE_PAREN);
  if (!m) return capName(name);
  const base = name.replace(ARTICLE_PAREN, '');
  if (/^PLAYA\s/i.test(base)) {
    return capName(
      base.replace(/^PLAYA\s+/i, `PLAYA ${DE_FORMS[m[1].toLowerCase()]} `),
    );
  }
  return capName(`${m[1]} ${base}`);
};

// Nombre base de agrupación: una playa extensa tiene varios puntos de
// muestreo oficiales (PM1, PM2...), variantes con romano (Troya I/II
// son un único arenal) y calas del mismo arenal con nombre propio
// (las tres del Médano — alias curado en `zones.ts`). Lista y mapa
// agrupan por esta clave.
// "PLAYA TROYA I (AMÉRICAS I) PM3" -> "PLAYA TROYA (AMÉRICAS)"
export const beachBaseName = (name: string) => {
  const core = name
    .replace(PM_SUFFIX, '')
    .replace(/\s+(I|II|III|IV)\s*(?=\))/, '')
    .replace(/\s+(I|II|III|IV)(?=\s*\(|\s*$)/, '');
  // El alias solo sustituye las calas curadas — sin alias se
  // conserva el nombre original (acentos, case del censo)
  return arenalAlias(core) ?? core;
};

// Clave de agrupación insensible a artículos/preposiciones y acentos:
// "PLAYA DE LA HORNILLA" ≡ "PLAYA LA HORNILLA" (OSM duplica arenales
// con variantes de nombre). SOLO para la clave de grupo — el nombre
// visible sigue saliendo de beachBaseName/displayBeachName
export const beachGroupKey = (name: string) =>
  beachBaseName(name)
    .normalize('NFD')
    .replace(/[̀-ͯ]/g, '')
    .toUpperCase()
    .replace(/\b(DE LA|DE LOS|DE LAS|DEL|DE|EL|LA|LOS|LAS)\b/g, ' ')
    .replace(/^PLAYA\s+/, '')
    .replace(/\s+/g, ' ')
    .trim();

// Causa en texto corrido ("…· e. coli · según prensa"): minúscula
// inicial salvo nombres propios — "E. coli" es epíteto de especie,
// siempre mayúscula y con espacio
export const displayCause = (cause: string): string =>
  cause
    .replace(/^./, (c) => c.toLowerCase())
    .replace(/\be\.?\s*coli\b/gi, 'E. coli');

// Normalizador de búsqueda: sin acentos y con "del" ≡ "de el" — la
// toponimia oficial mezcla "PLAYA DEL CARMEN" y "PLAYA DE EL MÉDANO",
// así que el usuario no tiene que adivinar la grafía del censo
export const searchNorm = (s: string) =>
  s
    .normalize('NFD')
    .replace(/[̀-ͯ]/g, '')
    .toLowerCase()
    .replace(/\bdel\b/g, 'de el')
    .replace(/\s+/g, ' ')
    .trim();

// Match de búsqueda por token-prefijo: cada palabra de la query
// debe coincidir con el inicio de alguna palabra del nombre. El
// substring simple exigía contigüidad y fallaba en "playa li" →
// "Playa de Lima" (la "de" se interponía); el includes-por-token
// casaba demasiado ("li" → Caletillas). Prefijo es el punto medio
export const matchQuery = (haystack: string, q: string) => {
  const words = searchNorm(haystack).split(' ');
  return searchNorm(q)
    .split(' ')
    .filter(Boolean)
    .every((t) => words.some((w) => w.startsWith(t)));
};

// Etiqueta del punto de muestreo dentro de su playa: "PM3"; si la
// playa se subdivide por romano (Troya I/II) se antepone: "II · PM3"
export const beachPointLabel = (name: string) => {
  const pm = pmTagOf(name);
  const roman = name
    .replace(PM_SUFFIX, '')
    .split('(')[0]
    .trimEnd()
    .match(/\s+(I|II|III|IV)$/)?.[1];
  const label = [roman, pm].filter(Boolean).join(' · ');
  return label || null;
};

// Versión legible para el usuario: "PM3" -> "Zona 3";
// "II · PM3" -> "II · zona 3". "PM" solo lo entiende quien conoce
// el censo de Náyade. Si la cala tiene nombre común (zonas curadas:
// Jardín PM4 = Punta Brava) ese es el rótulo — es como la gente
// nombra la zona
export const pointLongLabel = (name: string) => {
  const z = zoneName(name);
  if (z) return z;
  const l = beachPointLabel(name);
  if (!l) return null;
  const s = l.replace(/PM(\d+)/, 'zona $1');
  return s.charAt(0).toUpperCase() + s.slice(1);
};

// Nombre corto del vertido para etiqueta de pin y título de ficha:
// el censo anida la comarca en el topónimo ("Emisario Submarino del
// Valle de La Orotava") y a 13px la etiqueta salta a 4 líneas —
// "Valle de X" se lee siempre como X ("La Orotava", "Güímar").
// "Palm-Mar" → "El Palmar": el backend ya guarda el topónimo local;
// el alias queda como red por si llega un nombre sin normalizar
export const shortOutfallName = (name: string) =>
  name
    .replace(/\bpalm-?mar\b/i, 'El Palmar')
    .replace(/\bvalle de\s+(la|los|las)\s+/i, '$1 ')
    .replace(/\bvalle de\s+/i, '');

// Líneas estimadas de la etiqueta del pin: MapLibre envuelve a
// text-max-width por defecto = 10em ≈ 130px a 13px bold ≈ 17
// caracteres/línea sobre el nombre corto. La reserva de cámara la
// usa para aparcar el pin sobre la ficha sin que la etiqueta la
// pise — con /15 se sobreestimaban líneas y el pin quedaba alto
export const outfallLabelLines = (name: string) =>
  Math.max(1, Math.ceil(shortOutfallName(name).length / 17));
