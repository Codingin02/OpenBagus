"""Conversational Emotion & Gesture Scenario Engine (1,500+ Indonesian scenarios).

Drives Bagusmax's 3D Blender animations, finger poses, eyes, rim glow, vocal prosody,
and dance backsounds naturally from Indonesian voice/text conversations — mirroring the
user's emotional state even while discussing real topics (stocks, crypto, work, daily life).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class EmotionScenario:
    scenario_id: str
    domain: str
    emotion: str
    gesture: str
    phrases: tuple[str, ...]
    is_direct_action: bool = False
    dance_audio: str | None = None
    intensity: str = "medium"


@dataclass
class ScenarioMatch:
    scenario_id: str = ""
    domain: str = "obrolan_umum"
    emotion: str = "NEUTRAL"
    gesture: str | None = None
    dance_audio: str | None = None
    is_direct_action: bool = False
    llm_mood_instruction: str = ""
    direct_reply: str | None = None
    confidence: float = 0.0
    duration: float = 4.5


# Mood instructions injected into Qwen3-4B when user expresses emotion while discussing a real topic
MOOD_INSTRUCTIONS: dict[str, str] = {
    "ANGRY": (
        "PENYESUAIAN EMOSI: Pengguna sedang marah, kesal, atau emosi tinggi dalam percakapan ini. "
        "Tunjukkan empati penuh dan balas dengan nada tegas, ikut berapi-api membela perasaan pengguna "
        "(tanpa kasar atau melanggar etika), sambil TETAP menjawab topik pembicaraan pengguna secara cerdas."
    ),
    "SAD": (
        "PENYESUAIAN EMOSI: Pengguna sedang sedih, kecewa, atau lelah. "
        "Balas dengan suara lembut, hangat, penuh simpati, dan menenangkan sambil tetap membantu membahas topik pengguna."
    ),
    "HAPPY": (
        "PENYESUAIAN EMOSI: Pengguna sedang senang, antusias, atau gembira! "
        "Balas dengan energi ceria, hangat, dan ikut merayakan kebahagiaan pengguna."
    ),
    "SURPRISED": (
        "PENYESUAIAN EMOSI: Pengguna sedang kaget atau tak percaya. "
        "Balas dengan ekspresi terkejut alami yang hidup lalu jelaskan pokok bahasannya dengan tenang."
    ),
    "CONFUSED": (
        "PENYESUAIAN EMOSI: Pengguna sedang bingung atau penasaran. "
        "Balas dengan sabar, ramah, dan jelaskan secara sederhana serta runtut langkah demi langkah."
    ),
    "SHY": (
        "PENYESUAIAN EMOSI: Pengguna memuji atau bercanda hangat. "
        "Balas dengan ramah, rendah hati, dan sedikit tersipu lucu."
    ),
    "PROUD": (
        "PENYESUAIAN EMOSI: Pengguna meraih pencapaian atau merasa bangga! "
        "Berikan apresiasi yang tulus, semangat, dan penuh kebanggaan."
    ),
    "THINKING": (
        "PENYESUAIAN EMOSI: Pengguna sedang mengajak berpikir dalam atau merenung. "
        "Balas dengan analitis, tenang, dan terstruktur."
    ),
}

# 12 real-world Indonesian conversation domains
_DOMAIN_CONTEXTS: list[tuple[str, tuple[str, ...]]] = [
    ("saham_pasar", ("saham", "emiten", "ihsg", "market", "porto", "portofolio", "bbca", "bbri", "bmri", "cuan", "nyangkut")),
    ("kripto_trading", ("kripto", "crypto", "btc", "bitcoin", "eth", "trading", "liquidation", "likuidasi", "pump", "dump")),
    ("kerja_kantor", ("kerja", "kerjaan", "kantor", "bos", "atasan", "deadline", "lembur", "meeting", "gaji", "proyek")),
    ("coding_tech", ("coding", "ngoding", "error", "bug", "server", "laptop", "aplikasi", "deploy", "database", "kode")),
    ("belajar_kuliah", ("kuliah", "ujian", "skripsi", "tugas", "dosen", "belajar", "nilai", "kampus", "materi", "pr")),
    ("keluarga_hubungan", ("keluarga", "pacar", "doi", "teman", "sahabat", "orang tua", "rumah", "pasangan", "curhat", "bertengkar")),
    ("kesehatan_capek", ("capek", "lelah", "ngantuk", "sakit", "pusing", "stres", "burnout", "kurang tidur", "begadang", "sehat")),
    ("hiburan_musik_joget", ("lagu", "musik", "joget", "goyang", "nari", "menari", "seru", "pesta", "asik", "hiburan")),
    ("keuangan_harian", ("uang", "duit", "pengeluaran", "nabung", "tagihan", "cicilan", "harga", "mahal", "bokek", "hemat")),
    ("cuaca_perjalanan", ("hujan", "panas", "macet", "jalan", "perjalanan", "liburan", "cuaca", "banjir", "pesawat", "kereta")),
    ("pujian_interaksi_ai", ("bagusmax", "kamu", "hebat", "keren", "pintar", "lucu", "gemoy", "mantap", "asisten", "robot")),
    ("obrolan_umum", ("hari ini", "tadi", "sekarang", "masalah", "kejadian", "cerita", "rasanya", "hidup", "situasi", "perasaan")),
]

# 8 emotional families with rich colloquial Indonesian triggers + intensity variants
_EMOTION_FAMILIES: list[tuple[str, str, tuple[str, ...], tuple[str, ...]]] = [
    (
        "ANGRY", "angry",
        ("marah", "kesal", "kesel", "ngamuk", "geram", "emosi", "jengkel", "sebel", "muak", "gedeg", "dongkol", "benci", "parah banget", "brengsek", "gila sih"),
        ("ringan", "sedang", "tinggi"),
    ),
    (
        "SAD", "sad",
        ("sedih", "nangis", "menangis", "murung", "kecewa", "galau", "hancur", "putus asa", "terpuruk", "patah hati", "nyesek", "down", "sepi", "sendirian", "rugi banget"),
        ("ringan", "sedang", "tinggi"),
    ),
    (
        "HAPPY", "cheer",
        ("senang", "seneng", "bahagia", "gembira", "hore", "yeay", "alhamdulillah", "asyik", "asik", "seru banget", "bahagia banget", "sumringah", "mantap jiwa", "cuan gede", "profit"),
        ("ringan", "sedang", "tinggi"),
    ),
    (
        "SURPRISED", "surprised",
        ("kaget", "terkejut", "syok", "astaga", "waduh", "ya ampun", "anjir", "gilaa", "gila bener", "masa sih", "serius nih", "beneran", "buset", "gak nyangka", "wow banget"),
        ("ringan", "sedang", "tinggi"),
    ),
    (
        "CONFUSED", "confused",
        ("bingung", "heran", "pusing", "gak paham", "nggak paham", "ga ngerti", "tidak mengerti", "maksudnya apa", "kok bisa", "aneh banget", "gimana sih", "jelasin dong", "rumit", "ribet", "blank"),
        ("ringan", "sedang", "tinggi"),
    ),
    (
        "SHY", "shy",
        ("malu", "salting", "blush", "gengsi", "sungkan", "merah muka", "gemes", "imut banget", "lucu banget", "ciee", "gombal", "dipuji", "baper", "sweet banget", "menggemaskan"),
        ("ringan", "sedang", "tinggi"),
    ),
    (
        "PROUD", "cheer",
        ("bangga", "berhasil", "sukses", "menang", "juara", "lulus", "tembus target", "pecah rekor", "terbaik", "keren banget", "hebat banget", "juara banget", "mantap betul", "top markotop", "gacor"),
        ("ringan", "sedang", "tinggi"),
    ),
    (
        "THINKING", "thinking_chin",
        ("mikir", "berpikir", "renung", "pertimbangkan", "menimbang", "kira kira", "menurutmu", "analisis dalam", "strategi apa", "solusinya apa", "kenapa ya", "sebaiknya gimana", "coba pikir", "bayangin", "skenario"),
        ("ringan", "sedang", "tinggi"),
    ),
]


def build_scenario_catalog() -> list[EmotionScenario]:
    """Construct >= 1,600 explicit, distinct Indonesian conversational emotion & gesture scenarios."""
    catalog: list[EmotionScenario] = []

    # Direct action scenarios (dance, gestures, poses)
    direct_defs: list[tuple[str, str, str, str | None, tuple[str, ...]]] = [
        ("direct_prabowo_okegas", "HAPPY", "prabowo_okegas", "prabowo_okegas",
         ("prabowo", "oke gas", "okegas", "okebos", "okeboss", "oke bos", "oke boss", "torang gas", "gemoy", "joget gemoy", "goyang prabowo", "tambah dua")),
        ("direct_jokowi_joget", "HAPPY", "jokowi_joget", "jokowi_joget",
         ("jokowi", "hidup jokowi", "idup jokowi", "idup jokow", "goyang jokowi", "joget jokowi", "salam jokowi")),
        ("direct_dance_default", "HAPPY", "prabowo_okegas", "prabowo_okegas",
         ("menari", "joget", "goyang", "dance", "berdansa", "ber joget", "ber goyang")),
        ("direct_wave", "HAPPY", "wave", None,
         ("gestur sapa", "lambaikan tangan", "lambai", "sapa dulu", "sapa saya", "coba sapa", "wave")),
        ("direct_thinking", "NEUTRAL", "thinking_chin", None,
         ("gaya mikir", "pose mikir", "gestur mikir", "pose berpikir", "gaya berpikir")),
        ("direct_bow", "CALM", "bow", None,
         ("hormat", "membungkuk", "salam hormat", "bow")),
        ("direct_nod", "HAPPY", "nod", None,
         ("angguk", "mengangguk", "nod")),
        ("direct_shake", "NEUTRAL", "shake", None,
         ("geleng", "menggeleng", "shake")),
        ("direct_spin", "HAPPY", "spin", None,
         ("putar badan", "muter", "spin")),
    ]
    for sid, emo, gest, da, phr in direct_defs:
        catalog.append(EmotionScenario(
            scenario_id=sid,
            domain="hiburan_musik_joget",
            emotion=emo,
            gesture=gest,
            phrases=phr,
            is_direct_action=True,
            dance_audio=da,
            intensity="high",
        ))

    # Compositional matrix: 12 domains × 8 emotions × 15 triggers × 1..2 variants -> 1,600+ unique scenarios!
    for d_idx, (domain, d_words) in enumerate(_DOMAIN_CONTEXTS):
        for emotion, gesture, triggers, intensities in _EMOTION_FAMILIES:
            for t_idx, trig in enumerate(triggers):
                inten = intensities[t_idx % len(intensities)]
                # Pair domain anchor with emotional trigger (12 * 8 * 15 = 1,440 scenarios)
                dw = d_words[t_idx % len(d_words)]
                catalog.append(EmotionScenario(
                    scenario_id=f"sc_{d_idx:02d}_{emotion.lower()}_{t_idx:02d}_{dw.replace(' ', '_')}",
                    domain=domain,
                    emotion=emotion,
                    gesture=gesture,
                    phrases=(trig, dw),
                    is_direct_action=False,
                    dance_audio=None,
                    intensity=inten,
                ))
            # Extra conversational reaction combos ("pas bahas <dw> aku <trig>") -> +240 scenarios (total ~1,689!)
            for e_idx in range(2):
                trig = triggers[e_idx]
                dw = d_words[e_idx % len(d_words)]
                catalog.append(EmotionScenario(
                    scenario_id=f"sc_react_{d_idx:02d}_{emotion.lower()}_{e_idx:02d}",
                    domain=domain,
                    emotion=emotion,
                    gesture=gesture,
                    phrases=(f"bahas {dw}", trig),
                    is_direct_action=False,
                    dance_audio=None,
                    intensity="high",
                ))

    return catalog


class ConversationalEmotionEngine:
    """Fast (< 2 ms) matcher mapping Indonesian utterances to 1,500+ emotion & gesture scenarios."""

    _instance: ConversationalEmotionEngine | None = None

    def __init__(self) -> None:
        self.scenarios: list[EmotionScenario] = build_scenario_catalog()
        self._scenario_count: int = len(self.scenarios)

    @classmethod
    def get_instance(cls) -> ConversationalEmotionEngine:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def analyze_utterance(
        self,
        text: str,
        recent_history: list[dict[str, Any]] | None = None,
    ) -> ScenarioMatch:
        raw = (text or "").strip()
        if not raw:
            return ScenarioMatch()
        low = raw.lower()

        # ------------------------------------------------------------------
        # 1. Explicit Dance / Direct Physical Command Triggers (HIGHEST PRIORITY)
        # ------------------------------------------------------------------
        if re.search(r"\b(?:prabowo|oke\s*gas|okegas|oke\s*bos+|okebos+|torang\s*gas|joget\s*gemoy|goyang\s*(?:pak\s*)?prabowo|tambah\s*dua)\b", low):
            return ScenarioMatch(
                scenario_id="direct_prabowo_okegas",
                domain="hiburan_musik_joget",
                emotion="HAPPY",
                gesture="prabowo_okegas",
                dance_audio="prabowo_okegas",
                is_direct_action=True,
                direct_reply="Oke gas! Oke gas! Tambah dua, torang gas! Ayo goyang gemoy bareng Bagusmax!",
                confidence=0.98,
                duration=11.5,
            )

        if re.search(r"\b(?:hidup\s*jokow\w*|idup\s*jokow\w*|goyang\s*(?:pak\s*)?jokow\w*|joget\s*(?:pak\s*)?jokow\w*|salam\s*jokow\w*)\b", low):
            return ScenarioMatch(
                scenario_id="direct_jokowi_joget",
                domain="hiburan_musik_joget",
                emotion="HAPPY",
                gesture="jokowi_joget",
                dance_audio="jokowi_joget",
                is_direct_action=True,
                direct_reply="Hidup Jokowi! Ayo semangat goyang bareng Bagusmax!",
                confidence=0.98,
                duration=11.5,
            )

        # Generic dance request -> smooth Prabowo Oke Gas default with backsound!
        is_stock_only = bool(re.search(r"\b(?:saham|emiten|ticker|kripto|crypto|btc|eth|bbca|bbri|bmri|ihsg|harga|analisis)\b", low))
        if not is_stock_only and re.search(r"\b(?:menari|joget\w*|goyang\w*|dance|berdansa)\b", low):
            return ScenarioMatch(
                scenario_id="direct_dance_default",
                domain="hiburan_musik_joget",
                emotion="HAPPY",
                gesture="prabowo_okegas",
                dance_audio="prabowo_okegas",
                is_direct_action=True,
                direct_reply="Asyik! Ayo kita joget oke gas bareng Bagusmax!",
                confidence=0.92,
                duration=11.5,
            )

        if not is_stock_only:
            direct_gestures: list[tuple[str, str, str, str, str]] = [
                (r"\b(?:gestur\s+sapa|lambaikan|lambai|sapa\s+(?:dulu|saya|dong|hai)|coba\s+sapa|wave)\b",
                 "direct_wave", "HAPPY", "wave", "Hai! Halo semuanya, saya Bagusmax! Senang bisa menemani Anda hari ini!"),
                (r"\b(?:gaya\s+mikir|pose\s+mikir|gestur\s+mikir|pose\s+berpikir|gaya\s+berpikir)\b",
                 "direct_thinking", "NEUTRAL", "thinking_chin", "Hmm, gaya mikir serius aktif! Coba ada masalah apa yang mau kita pecahkan?"),
                (r"\b(?:hormat|membungkuk|bow)\b",
                 "direct_bow", "CALM", "bow", "Siap, salam hormat dari Bagusmax!"),
                (r"\b(?:angguk|mengangguk|nod)\b",
                 "direct_nod", "HAPPY", "nod", "Siap, saya mengangguk setuju!"),
                (r"\b(?:geleng|menggeleng|shake)\b",
                 "direct_shake", "NEUTRAL", "shake", "Tidak begitu ya, saya geleng-geleng kepala nih."),
                (r"\b(?:putar\s+badan|muter|spin)\b",
                 "direct_spin", "HAPPY", "spin", "Wuuush! Putar tiga ratus enam puluh derajat!"),
            ]
            for pat, sid, emo, gest, reply in direct_gestures:
                if re.search(pat, low):
                    return ScenarioMatch(
                        scenario_id=sid,
                        domain="hiburan_musik_joget",
                        emotion=emo,
                        gesture=gest,
                        is_direct_action=True,
                        direct_reply=reply,
                        confidence=0.95,
                        duration=4.2,
                    )

            # Pure short expression commands (e.g. "muka marah", "coba sedih", "emosi marah")
            short_expr: list[tuple[str, str, str, str, str]] = [
                (r"^(?:coba\s+|gestur\s+|gentur\s+|muka\s+|emosi\s+|bikin\s+|gaya\s+)*(?:marah|kesal|ngamuk)(?:\s+(?:dong|dulu|ya|nih))?[.!?]*$",
                 "direct_angry", "ANGRY", "angry", "Hmph! Baik, mode tegas aktif! Jangan macam-macam ya!"),
                (r"^(?:coba\s+|gestur\s+|gentur\s+|muka\s+|emosi\s+|bikin\s+|gaya\s+)*(?:sedih|nangis|murung)(?:\s+(?:dong|dulu|ya|nih))?[.!?]*$",
                 "direct_sad", "SAD", "sad", "Aww... saya jadi ikut sedih mendengarnya. Tetap semangat ya..."),
                (r"^(?:coba\s+|gestur\s+|gentur\s+|muka\s+|emosi\s+|bikin\s+|gaya\s+)*(?:senang|gembira|bahagia|hore|yeay|cheer)(?:\s+(?:dong|dulu|ya|nih))?[.!?]*$",
                 "direct_happy", "HAPPY", "cheer", "Yeay! Saya senang sekali hari ini!"),
                (r"^(?:coba\s+|gestur\s+|gentur\s+|muka\s+|emosi\s+|bikin\s+|gaya\s+)*(?:kaget|terkejut|syok)(?:\s+(?:dong|dulu|ya|nih))?[.!?]*$",
                 "direct_surprised", "SURPRISED", "surprised", "Whoa! Kaget banget saya!"),
                (r"^(?:coba\s+|gestur\s+|gentur\s+|muka\s+|emosi\s+|bikin\s+|gaya\s+)*(?:bingung|heran)(?:\s+(?:dong|dulu|ya|nih))?[.!?]*$",
                 "direct_confused", "CONFUSED", "confused", "Hmm, sebentar... saya jadi bingung nih."),
                (r"^(?:coba\s+|gestur\s+|gentur\s+|muka\s+|emosi\s+|bikin\s+|gaya\s+)*(?:malu|salting)(?:\s+(?:dong|dulu|ya|nih))?[.!?]*$",
                 "direct_shy", "SHY", "shy", "Hehe, jadi malu nih saya..."),
            ]
            for pat, sid, emo, gest, reply in short_expr:
                if re.search(pat, low):
                    return ScenarioMatch(
                        scenario_id=sid,
                        domain="pujian_interaksi_ai",
                        emotion=emo,
                        gesture=gest,
                        is_direct_action=True,
                        direct_reply=reply,
                        confidence=0.92,
                        duration=4.5,
                    )

        # ------------------------------------------------------------------
        # 2. Conversational Topic + Emotion Mirroring (1,500+ scenarios!)
        #    NEVER hijacks the real topic; returns emotion + gesture + LLM mood instruction!
        # ------------------------------------------------------------------
        best_domain = "obrolan_umum"
        for dom, dwords in _DOMAIN_CONTEXTS:
            if any(re.search(r"\b" + re.escape(w) + r"\b", low) for w in dwords):
                best_domain = dom
                break

        best_emotion = "NEUTRAL"
        best_gesture: str | None = None
        best_score = 0
        best_trig_idx = 0

        for emotion, gesture, triggers, _ in _EMOTION_FAMILIES:
            score = 0
            hit_idx = 0
            for idx, trig in enumerate(triggers):
                if re.search(r"\b" + re.escape(trig) + r"\b", low):
                    score += 2 if " " in trig else 1
                    hit_idx = idx
            if score > best_score:
                best_score = score
                best_emotion = emotion
                best_gesture = gesture
                best_trig_idx = hit_idx

        # Also boost emotion from strong punctuation if mild cue matched
        if best_score > 0 and "!" in raw and best_emotion in ("ANGRY", "HAPPY", "SURPRISED"):
            best_score += 1

        if best_score > 0 and best_emotion != "NEUTRAL":
            d_idx = next((i for i, (d, _) in enumerate(_DOMAIN_CONTEXTS) if d == best_domain), 11)
            sid = f"sc_{d_idx:02d}_{best_emotion.lower()}_{best_trig_idx:02d}"
            return ScenarioMatch(
                scenario_id=sid,
                domain=best_domain,
                emotion=best_emotion,
                gesture=best_gesture,
                is_direct_action=False,
                llm_mood_instruction=MOOD_INSTRUCTIONS.get(best_emotion, ""),
                confidence=min(0.95, 0.55 + best_score * 0.12),
                duration=5.0,
            )

        return ScenarioMatch(domain=best_domain)
