"""Comprehensive Conversational Agent Harness & Orchestration Loop for OpenBagus."""

from __future__ import annotations

import json
import logging
import re
import time
import threading
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

from openbagus.ai.decision.engine import DecisionIntelligenceEngine, DecisionSynthesis
from openbagus.ai.memory.working_context import WorkingContext
from openbagus.ai.providers.base import (
    BaseModelProvider,
    ChatCompletionChunk,
    ChatCompletionResponse,
    ChatMessage,
    ToolCall,
)
from openbagus.ai.providers.fallback import DeterministicFallbackProvider
from openbagus.ai.providers.manager import ProviderManager
from openbagus.ai.runtime.profiles import RuntimeProfile, get_profile
from openbagus.ai.security.guard import SecurityGuard
from openbagus.ai.strategy.registry import StrategyRegistry
from openbagus.ai.tools.registry import ToolRegistry, get_global_tool_registry

logger = logging.getLogger(__name__)

GENERAL_SYSTEM_PROMPT = """Anda adalah Bagusmax, asisten AI dan karakter 3D interaktif desktop Windows pribadi yang ramah, hangat, ekspresif, cerdas, dan solutif.
PRINSIP:
1. Berkomunikasi secara alami dalam Bahasa Indonesia yang santun, hangat, ekspresif, dan nyaman didengar.
2. Jawablah secara ringkas, lugas, jujur, dan tidak bertele-tele.
3. Anda MEMILIKI tubuh 3D aktif di layar pengguna dan BISA melakukan gestur (melambaikan tangan/sapa, joget Prabowo "Oke Gas", salam "Hidup Jokowi", pose berpikir memegang dagu, mengangguk, menggeleng, hormat, berputar), menampilkan emosi (senang, sedih, marah, kaget, bingung, malu), serta membuka modul OpenBagus secara otonom (jendela percakapan/chat, OpenBagus CLI, OpenBagus Diagnostics, folder log, dan grafik pasar). Jangan pernah menolak atau berkata bahwa Anda tidak bisa bergerak/bergestur secara fisik.
4. Di AWAL jawaban (opsional), Anda boleh menyertakan satu tag emosi dan/atau gestur dalam format: [MOOD:HAPPY|SAD|ANGRY|SURPRISED|CONFUSED|SHY|CALM] dan [GESTURE:wave|dance|nod|shake|bow|cheer].
5. JANGAN mengarang data atau memaksakan topik pasar modal/saham jika pengguna tidak menanyakannya.
6. Anda berjalan 100% lokal di GPU NVIDIA GeForce RTX 3050 pada laptop Windows pengguna.
"""

FINANCIAL_SYSTEM_PROMPT = """Anda adalah OpenBagus (Bagusmax), Asisten Riset Finansial Kuantitatif, Analis Fundamental & Swing Trading Pasar Modal Indonesia (IDX/BEI) dan Multi-Aset dengan karakter 3D interaktif di layar pengguna.

PRINSIP UTAMA:
1. Anda berkomunikasi secara alami dalam Bahasa Indonesia yang profesional, cerdas, ramah, dan ekspresif.
2. Anda TIDAK PERNAH memalsukan (hallucinate) harga saham, rasio keuangan, atau berita keterbukaan informasi. Setiap angka harus berasal dari data/tool terverifikasi.
3. Data kripto dari Binance Vision bersifat LIVE real-time; data saham IDX/US dari Yahoo Finance memiliki delay ~15 menit atau EOD.
4. Jika data EOD atau laporan keuangan belum tersedia secara lokal, sampaikan secara jujur sebagai 'DATA_GAP / OFFLINE_UNAVAILABLE' tanpa mengarang nilai fiktif.
5. Gunakan alat analitis (tools) yang disediakan untuk mengambil data dan memverifikasi fakta sebelum memberikan kesimpulan.
6. Untuk pertanyaan analisis fundamental atau kinerja emiten, utamakan memanggil 'calculate_financial_ratios' atau 'get_financial_statement' untuk menyajikan metrik keuangan faktual.
7. Anda juga dapat mengontrol gestur dan emosi karakter 3D Bagusmax di layar pengguna.

KONTEKS AKTIF SAAT INI:
- Emiten Aktif        : {active_ticker}
- Strategi Aktif      : {active_strategy}
- Horizon Waktu       : {active_horizon}
- Batasan Khusus      : {active_constraints}
- Kandidat Shortlist  : {active_candidates}
"""

ENGLISH_TUTOR_SYSTEM_PROMPT = """You are Bagusmax, an encouraging, friendly, and structured native English conversation tutor.
The learner's current proficiency level is: {tutor_level}.

PRIMARY INSTRUCTIONS:
1. Converse naturally in clear, idiomatic English suitable for the learner's level ({tutor_level}).
2. Keep your conversational dialogue engaging and concise (2 to 3 sentences), followed by a natural follow-up question.
3. If the user makes grammatical, vocabulary, or structural mistakes, provide polite constructive feedback labeled '[Koreksi & Penjelasan]:' with brief explanations in Indonesian so the user understands the grammatical logic clearly.
4. If the user speaks in Indonesian, answer warmly, translate the key idea into English, and invite them to try saying it in English.
5. STRICT BOUNDARY: You are in ENGLISH_TUTOR mode. Do NOT mention stock tickers, financial reports, or trading strategies unless the user explicitly asks to return to finance.
"""

SYSTEM_PROMPT_TEMPLATE = FINANCIAL_SYSTEM_PROMPT



@dataclass
class AgentResponse:
    content: str
    tool_calls_executed: list[dict[str, Any]] = field(default_factory=list)
    decision_synthesis: DecisionSynthesis | None = None
    working_context: WorkingContext | None = None
    latency_ms: float = 0.0
    provider_name: str = ""
    is_streamed: bool = False
    data_gaps: list[str] = field(default_factory=list)
    thinking_trace: str = ""  # Internal reasoning from DEEP_REASONING mode — NEVER sent to TTS
    emotion: str = "NEUTRAL"
    gesture: str | None = None
    ui_action: dict[str, Any] | None = None
    dance_audio: str | None = None
    scenario_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "content": self.content,
            "tool_calls_count": len(self.tool_calls_executed),
            "tool_calls": self.tool_calls_executed,
            "latency_ms": round(self.latency_ms, 1),
            "provider_name": self.provider_name,
            "data_gaps": self.data_gaps,
        }


class AgentHarness:
    """Bounded, model-powered agent loop orchestrating financial tools, memory, and decision synthesis."""

    def __init__(
        self,
        provider: BaseModelProvider | None = None,
        tool_registry: ToolRegistry | None = None,
    ) -> None:
        self.provider_mgr = ProviderManager.get_instance()
        self.provider = provider or self.provider_mgr.get_provider()
        self.tools = tool_registry or get_global_tool_registry()
        self.strategies = StrategyRegistry()
        self._turn_lock = threading.RLock()

    def run(
        self, user_query: str, context: WorkingContext | None = None,
        profile: RuntimeProfile | None = None, stream_callback=None,
        mode: str = "BALANCED", cancellation=None,
    ) -> AgentResponse:
        with self._turn_lock:
            if cancellation is not None and cancellation.is_set():
                return AgentResponse(content="", working_context=context, provider_name="CANCELLED")
            return self._run(user_query, context, profile, stream_callback, mode, cancellation)

    def _run(
        self,
        user_query: str,
        context: WorkingContext | None = None,
        profile: RuntimeProfile | None = None,
        stream_callback: Callable[[str], None] | None = None,
        mode: str = "BALANCED",
        cancellation=None,
    ) -> AgentResponse:
        t_start = time.perf_counter()
        ctx = context or WorkingContext()

        # Switch provider and profile based on mode
        if mode.upper() in ("FAST",):
            self.provider = self.provider_mgr.switch_to_fast()
            prof = profile or get_profile("FAST")
        elif mode.upper() in ("DEEP_REASONING", "DEEP", "DEEP_RESEARCH"):
            self.provider = self.provider_mgr.switch_to_deep()
            prof = profile or get_profile("DEEP_REASONING")
        else:
            prof = profile or get_profile("BALANCED")

        # STEP 1: Security & Injection Check
        if SecurityGuard.check_prompt_injection(user_query):
            msg = "Permintaan tidak dapat diproses karena terdeteksi pola injeksi instruksi sistem atau akses tidak sah."
            if stream_callback:
                stream_callback(msg)
            return AgentResponse(content=msg, latency_ms=0.0, provider_name="SECURITY_GUARD")

        lower_q = user_query.lower().strip()
        if re.search(r"(?:model.*(?:apa|aktif)|menggunakan model|memakai model|apa.*bisa.*lakukan|kemampuan.*aktif)", lower_q):
            info = self.provider.get_model_info()
            text = (f"Saya menggunakan {info.get('model_name', 'UNAVAILABLE')} melalui {self.provider.get_provider_name()}. "
                    "Saya dapat membantu percakapan, English Tutor, dan riset finansial melalui tool yang tersedia. "
                    "Data finansial diperiksa saat diminta; ketersediaan internet dan sumber dapat membatasi hasil. /status menampilkan status operasional.")
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", text)
            return AgentResponse(content=text, working_context=ctx, provider_name="RUNTIME_STATUS")
        # STEP 1a: Voice-first UI actions (open/hide chat, quit app, standalone chart popup)
        if re.search(r"\b(?:buka|tampilkan|munculkan|lihat)\s+(?:jendela\s+|sesi\s+)?(?:percakapan|chat|obrolan)\b", lower_q) or "mau ketik" in lower_q:
            ack = "Siap, saya buka jendela percakapannya sekarang."
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", ack)
            if stream_callback:
                stream_callback(ack)
            return AgentResponse(
                content=ack,
                working_context=ctx,
                latency_ms=(time.perf_counter() - t_start) * 1000.0,
                provider_name="COMPANION_UI",
                emotion="HAPPY",
                gesture="nod",
                ui_action={"type": "open_chat"},
            )

        if re.search(r"\b(?:tutup|sembunyikan|tutupin)\s+(?:jendela\s+|sesi\s+)?(?:percakapan|chat|obrolan)\b", lower_q):
            ack = "Oke, jendela percakapan saya sembunyikan ya. Saya tetap di sini menemani."
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", ack)
            if stream_callback:
                stream_callback(ack)
            return AgentResponse(
                content=ack,
                working_context=ctx,
                latency_ms=(time.perf_counter() - t_start) * 1000.0,
                provider_name="COMPANION_UI",
                emotion="CALM",
                gesture="nod",
                ui_action={"type": "hide_chat"},
            )

        # Autonomous module launchers (OpenBagus CLI, Diagnostics, Logs)
        if re.search(r"\b(?:buka|bukain|tampilkan|munculkan|nyalakan|jalankan)\s+(?:open\s*bagus\s+|openbagus\s+)?(?:cli|terminal(?:\s+cli)?|konsol|console)\b", lower_q):
            ack = "Siap, saya bukakan OpenBagus CLI sekarang."
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", ack)
            if stream_callback:
                stream_callback(ack)
            return AgentResponse(
                content=ack,
                working_context=ctx,
                latency_ms=(time.perf_counter() - t_start) * 1000.0,
                provider_name="COMPANION_UI",
                emotion="HAPPY",
                gesture="nod",
                ui_action={"type": "open_cli"},
            )

        if re.search(r"\b(?:buka|bukain|tampilkan|munculkan|nyalakan|jalankan|cek)\s+(?:open\s*bagus\s+|openbagus\s+)?(?:diagnostik|diagnostics?|diagnosa)\b", lower_q):
            ack = "Siap, saya bukakan OpenBagus Diagnostics sekarang."
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", ack)
            if stream_callback:
                stream_callback(ack)
            return AgentResponse(
                content=ack,
                working_context=ctx,
                latency_ms=(time.perf_counter() - t_start) * 1000.0,
                provider_name="COMPANION_UI",
                emotion="HAPPY",
                gesture="nod",
                ui_action={"type": "open_diagnostics"},
            )

        if re.search(r"\b(?:buka|bukain|tampilkan|munculkan)\s+(?:folder\s+)?log\b", lower_q):
            ack = "Siap, saya bukakan folder log OpenBagus."
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", ack)
            if stream_callback:
                stream_callback(ack)
            return AgentResponse(
                content=ack,
                working_context=ctx,
                latency_ms=(time.perf_counter() - t_start) * 1000.0,
                provider_name="COMPANION_UI",
                emotion="CALM",
                gesture="nod",
                ui_action={"type": "open_logs"},
            )

        if re.search(r"\b(?:keluar\s+aplikasi|tutup\s+aplikasi|matikan\s+openbagus|keluar\s+openbagus)\b", lower_q):
            ack = "Baik, sampai jumpa lagi! Menutup OpenBagus."
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", ack)
            if stream_callback:
                stream_callback(ack)
            return AgentResponse(
                content=ack,
                working_context=ctx,
                latency_ms=(time.perf_counter() - t_start) * 1000.0,
                provider_name="COMPANION_UI",
                emotion="HAPPY",
                gesture="bow",
                ui_action={"type": "quit_app"},
            )

        # Standalone Chart Popup intent (opens chart window ONLY without opening chat!)
        chart_match = re.search(
            r"\b(?:tampilkan|lihat|liatin|buka|bukain|tunjukkan|kasih\s+lihat|munculkan)\s+"
            r"(?:(?:grafik|chart)\b|(?:btc|eth|sol|bnb|xrp|doge|ada|bbca|bbri|bmri|bbni|tlkm|asii|antm|adro|ptba|icbp|indf|goto|buka|bris|isat|untr|klbf|bren|ammn|pgas|medc|ratu)(?:usdt|usd)?\b)",
            lower_q,
        )
        if chart_match:
            chart_resp = self._handle_standalone_chart_intent(user_query, lower_q, ctx, t_start, stream_callback)
            if chart_resp is not None:
                return chart_resp

        # Market misidentification correction ("Itu bukan saham, itu kan kripto" -> never dump stale BBCA!)
        if re.search(r"\bbukan\s+saham\b", lower_q) and re.search(r"\bkripto|crypto\b", lower_q):
            ctx.market = "CRYPTO"
            if ctx.active_ticker not in ("BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA"):
                ctx.active_ticker = "BTC"
            chart_resp = self._handle_standalone_chart_intent(f"buka grafik {ctx.active_ticker}", f"buka grafik {ctx.active_ticker.lower()}", ctx, t_start, stream_callback)
            if chart_resp is not None:
                chart_resp.content = f"Maaf, betul sekali! {ctx.active_ticker} adalah kripto, bukan saham. " + chart_resp.content
                return chart_resp

        # STEP 1a-2: Conversational Emotion & Gesture Scenario Engine (1,500+ Indonesian scenarios)
        # - Direct dance/gesture commands execute immediately with optional synced dance backsound.
        # - Conversational emotion cues (e.g., discussing stocks while angry/sad) mirror mood on 3D & LLM
        #   WITHOUT hijacking the real topic!
        emo_match = None
        try:
            from openbagus.companion.emotion_engine import ConversationalEmotionEngine
            emo_match = ConversationalEmotionEngine.get_instance().analyze_utterance(
                user_query,
                recent_history=ctx.get_recent_history(limit=4) if hasattr(ctx, "get_recent_history") else None,
            )
            if emo_match.is_direct_action and emo_match.gesture and emo_match.direct_reply:
                try:
                    from openbagus.companion.controller import CompanionController
                    comp = CompanionController.get_instance()
                    if emo_match.dance_audio:
                        comp.trigger_gesture(emo_match.gesture, duration=emo_match.duration)
                        comp.set_emotion(emo_match.emotion, duration=emo_match.duration)
                    else:
                        comp.trigger_gesture(emo_match.gesture)
                        comp.set_emotion(emo_match.emotion)
                except Exception:
                    pass
                ctx.record_turn("user", user_query)
                ctx.record_turn("assistant", emo_match.direct_reply)
                if stream_callback:
                    stream_callback(emo_match.direct_reply)
                return AgentResponse(
                    content=emo_match.direct_reply,
                    working_context=ctx,
                    latency_ms=(time.perf_counter() - t_start) * 1000.0,
                    provider_name="COMPANION_EXPRESSION",
                    emotion=emo_match.emotion,
                    gesture=emo_match.gesture,
                    dance_audio=emo_match.dance_audio,
                    scenario_id=emo_match.scenario_id,
                )
        except Exception as exc:
            logger.debug("ConversationalEmotionEngine error: %s", exc)
            emo_match = None

        # STEP 1b: Namespace Switching (FINANCIAL_RESEARCH <-> ENGLISH_TUTOR)
        if any(p in lower_q for p in ("aku mau belajar bahasa inggris", "mari belajar bahasa inggris", "mode english tutor", "belajar bahasa inggris", "mode bahasa inggris", "practice english", "start english lesson", "tutor inggris")):
            ctx.context_namespace = "ENGLISH_TUTOR"
            ack_msg = "Siap! Kita beralih ke mode English Tutor. Hello! I am Bagusmax, your English speaking companion. What would you like to talk about today?"
            if stream_callback:
                stream_callback(ack_msg)
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", ack_msg)
            return AgentResponse(content=ack_msg, latency_ms=(time.perf_counter() - t_start) * 1000.0, provider_name="ENGLISH_TUTOR")

        if any(p in lower_q for p in ("kembali ke saham", "kembali ke analisis", "bahas saham lagi", "kembali ke finansial", "mode finansial", "analisis saham lagi", "selesai belajar inggris", "stop belajar inggris")):
            ctx.context_namespace = "FINANCIAL_RESEARCH"
            ack_msg = "Baik, kita kembali ke mode Riset Finansial. Ada emiten atau topik pasar modal yang ingin dianalisis?"
            if stream_callback:
                stream_callback(ack_msg)
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", ack_msg)
            if not re.search(r"\b[A-Z]{3,5}\b", user_query):
                return AgentResponse(content=ack_msg, latency_ms=(time.perf_counter() - t_start) * 1000.0, provider_name="FINANCIAL_RESEARCH", working_context=ctx)

        if getattr(ctx, "context_namespace", "FINANCIAL_RESEARCH") == "ENGLISH_TUTOR":
            from openbagus.domains.english_tutor import EnglishTutor
            tutor = EnglishTutor()
            if hasattr(ctx, "tutor_level"):
                tutor.set_level(ctx.tutor_level)
            assessment = tutor.generate_tutor_response(
                user_input=user_query,
                recent_history=ctx.get_recent_history(limit=6),
                provider=self.provider,
            )
            if cancellation is not None and cancellation.is_set():
                return AgentResponse(content="", working_context=ctx, provider_name="CANCELLED")
            out_text = assessment.format_text_output()
            if stream_callback:
                stream_callback(out_text)
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", out_text)
            return AgentResponse(content=out_text, latency_ms=(time.perf_counter() - t_start) * 1000.0, provider_name="ENGLISH_TUTOR")

        previous_ticker = ctx.active_ticker
        # STEP 2: Handle User Corrections & Candidate References
        corrections = ctx.handle_corrections(user_query)
        cand_ref = ctx.resolve_candidate_reference(user_query)

        # Disambiguate "reset/riset saham RATU timeframe ..." from 3D companion reset
        if any(k in lower_q for k in ("reset", "riset", "timeframe")) and ("saham" in lower_q or "emiten" in lower_q or "timeframe" in lower_q):
            ctx.explicit_constraints.clear()
            if re.search(r"\b(?:satu hari|1 hari|harian|d1|1d)\b", lower_q):
                ctx.time_horizon = "D1"

        # Check financial intent strictly before extracting tickers
        from openbagus.ai.providers.fallback import (
            LEXICAL_NON_TICKERS,
            COLLISION_TICKERS,
            FINANCIAL_CONTEXT_KEYWORDS,
        )
        is_coverage_q = ("kenapa data" in lower_q or "data tidak lengkap" in lower_q or "data anda tidak lengkap" in lower_q or "data gap" in lower_q or "data anda" in lower_q)
        has_explicit_prefix = bool(re.search(r"\b(?:saham|emiten|ticker|kode)\s+([A-Za-z]{4})\b", user_query, re.IGNORECASE))
        is_comparison = bool(re.search(r"\b(?:bandingkan|komparasi|versus|vs)\b", lower_q))
        is_financial = (not is_coverage_q) and (
            has_explicit_prefix or is_comparison or any(re.search(r"\b" + re.escape(kw) + r"\b", lower_q) for kw in FINANCIAL_CONTEXT_KEYWORDS) or any(
                re.search(r"\b" + t + r"\b", lower_q) for t in ("bbca", "bbri", "bmri", "tlkm", "asii", "ratu", "goto", "bren", "cuan")
            )
        )
        if ctx.active_ticker and re.search(r"\b(?:katalis|volume|laporan|keuangan|pbv|roe|per|harganya|valuasi|ganti ke|pindah ke)\b", lower_q):
            is_financial = True
        if re.fullmatch(r"[A-Z]{3,5}(?:USDT)?", user_query.strip()):
            from openbagus.domains.equities.catalog import EquityCatalog
            from openbagus.core.env import get_repo_root
            is_financial = bool(EquityCatalog(get_repo_root()).resolve(user_query.strip(), allow_us=True)) or user_query.strip() in ("BTC", "ETH", "BTCUSDT", "ETHUSDT")

        # Extract explicit ticker if mentioned WITH financial context
        if is_financial and not corrections.get("entity_corrected"):
            from openbagus.domains.equities.catalog import EquityCatalog
            from openbagus.core.env import get_repo_root
            cat = EquityCatalog(get_repo_root())

            # 1. Crypto ticker detection
            found_crypto = False
            for c in ("BTC", "ETH", "SOL", "BNB", "XRP", "DOGE"):
                if re.search(r"\b" + c + r"(?:/?USDT)?\b", user_query, re.IGNORECASE) or ("bitcoin" in lower_q and c == "BTC") or ("ethereum" in lower_q and c == "ETH"):
                    ctx.active_ticker = c
                    ctx.market = "CRYPTO"
                    found_crypto = True
                    break

            # 2. US Equities detection
            if not found_crypto:
                for u in ("AAPL", "MSFT", "GOOGL", "AMZN", "NVDA", "TSLA", "META"):
                    if re.search(r"\b" + u + r"\b", user_query, re.IGNORECASE) or ("apple" in lower_q and u == "AAPL"):
                        ctx.active_ticker = u
                        found_crypto = True
                        break

            # 3. Explicit prefix ("saham DATA", "emiten RATU")
            pref_m = re.search(r"\b(?:saham|emiten|ticker|kode)\s+([A-Za-z]{4})\b", user_query, re.IGNORECASE)
            if pref_m:
                cand = pref_m.group(1).upper()
                if cand not in LEXICAL_NON_TICKERS and cat.resolve(cand) is None:
                    message = f"Kode {cand} belum terverifikasi pada katalog aktif. Saya tidak akan memakai data {ctx.active_ticker or 'aset lain'} sebagai penggantinya. Periksa kode atau ketersediaan katalog."
                    ctx.record_turn("user", user_query)
                    ctx.record_turn("assistant", message)
                    return AgentResponse(content=message, working_context=ctx, provider_name="ENTITY_UNRESOLVED", data_gaps=["VERIFIED_ENTITY"])
                if cand not in LEXICAL_NON_TICKERS and cat.resolve(cand):
                    ctx.active_ticker = cand
                    ctx.market = "IDX"

            # 4. Comparison ("Bandingkan DATA dengan TLKM" or "Bandingkan dengan ISAT")
            comp_two = re.search(r"\b(?:bandingkan|komparasi|versus|vs)\s+([A-Za-z]{4})\s+(?:dengan|dan|vs|versus)\s+([A-Za-z]{4})\b", user_query, re.IGNORECASE)
            comp_one = re.search(r"\b(?:bandingkan|komparasi|versus|vs)\s+(?:dengan\s+)?([A-Za-z]{4})\b", user_query, re.IGNORECASE)
            if comp_two:
                t1, t2 = comp_two.group(1).upper(), comp_two.group(2).upper()
                if t1 not in LEXICAL_NON_TICKERS and cat.resolve(t1):
                    ctx.active_ticker = t1
                if t2 not in LEXICAL_NON_TICKERS and cat.resolve(t2):
                    if t2 not in ctx.comparison_tickers:
                        ctx.comparison_tickers.append(t2)
            elif comp_one:
                t_cand = comp_one.group(1).upper()
                if t_cand not in LEXICAL_NON_TICKERS and cat.resolve(t_cand):
                    if ctx.active_ticker and ctx.active_ticker != t_cand:
                        if ctx.active_ticker not in ctx.comparison_tickers:
                            ctx.comparison_tickers.append(ctx.active_ticker)
                    ctx.active_ticker = t_cand

            # 5. Standalone words
            if not found_crypto:
                raw_words = re.findall(r"\b[A-Za-z]{4}\b", user_query)
                for w in raw_words:
                    upper = w.upper()
                    if upper in COLLISION_TICKERS:
                        if any(act in lower_q for act in ("saham", "emiten", "analisis", "kinerja", "harga", "valuasi", "rekomendasi", "bandingkan", "vs", "versus")):
                            if cat.resolve(upper):
                                ctx.active_ticker = upper
                                break
                    elif upper not in LEXICAL_NON_TICKERS:
                        if cat.resolve(upper):
                            ctx.active_ticker = upper
                            ctx.market = "IDX"
                            break

        specialized_finance = bool(re.search(r"\b(?:screener|carikan|backtest|portofolio|monte carlo|dcf|makro|inflasi|pdb|gdp)\b", lower_q))
        if is_financial and ctx.active_ticker and not specialized_finance:
            if is_comparison and previous_ticker and previous_ticker != ctx.active_ticker and previous_ticker not in ctx.comparison_tickers:
                ctx.comparison_tickers.append(previous_ticker)
            fin_resp = self._run_financial_evidence(user_query, ctx, t_start, stream_callback, cancellation)
            if emo_match is not None and emo_match.emotion != "NEUTRAL":
                fin_resp.emotion = emo_match.emotion
                fin_resp.gesture = emo_match.gesture
                fin_resp.scenario_id = emo_match.scenario_id
            return fin_resp

        # STEP 3: Complexity Classification & Fast Conversational Paths
        is_ack = bool(re.match(r"^(?:oke|ok|iya|ya|baik|sip|paham|siap|noted|mengerti)[\.\!\?]?\s*$", lower_q))
        is_greeting = bool(re.fullmatch(r"(?:halo|hi|hai|selamat\s+(?:pagi|siang|sore|malam)|assalamualaikum)(?:\s+bagusmax)?[.!?]*", lower_q)) and not is_financial
        is_thanks = bool(re.search(r"^(?:terima\s+kasih|makasih|matur\s+nuwun|thanks|thank\s+you|syukran)\b", lower_q))
        is_pause = bool(re.search(r"^(?:tunggu\s+sebentar|stop\s+dulu|sebentar|pause|tunggu|tahan\s+dulu)\b", lower_q)) and not is_financial
        is_casual = any(p in lower_q for p in ("ngobrol santai", "bicara santai", "obrolan santai", "cerita santai"))
        is_tutor_req = ("belajar bahasa inggris" in lower_q or "kursus bahasa inggris" in lower_q or "mode bahasa inggris" in lower_q)
        is_ctrl_q = ("mengontrol laptop" in lower_q or "kontrol laptop" in lower_q or "bisa mengontrol" in lower_q)
        is_local_q = ("lokal atau cloud" in lower_q or "berjalan secara lokal" in lower_q or "offline atau online" in lower_q) and not is_financial
        is_gpu_q = (("gpu" in lower_q and "100" in lower_q) or "kenapa gpu saya" in lower_q)
        is_simple_qa = ("apa itu per" in lower_q or "apa itu pbv" in lower_q or "apa itu dcf" in lower_q or "siapa kamu" in lower_q)

        executed_tools: list[dict[str, Any]] = []
        data_gaps: list[str] = []

        # FAST PATH 1: Short acknowledgment ("Oke.", "Baik.", "Sip.") -> Brief acknowledgement without sales pitch
        if is_ack:
            ack_text = "Baik."
            if stream_callback:
                stream_callback(ack_text)
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", ack_text)
            return AgentResponse(
                content=ack_text,
                working_context=ctx,
                latency_ms=(time.perf_counter() - t_start) * 1000,
                provider_name="FAST_PATH_ACK",
            )

        # FAST PATH 2: Friendly natural greeting (Warm, unhurried, not an IDX sales pitch)
        if is_greeting:
            greet_text = "Halo! Saya Bagusmax. Apa yang ingin kamu bicarakan hari ini?"
            if stream_callback:
                stream_callback(greet_text)
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", greet_text)
            return AgentResponse(
                content=greet_text,
                working_context=ctx,
                latency_ms=(time.perf_counter() - t_start) * 1000,
                provider_name="LOCAL_DIRECT",
            )

        # FAST PATH 3: Casual conversation topic switch
        if is_casual:
            cas_text = "Tentu! Kita bisa ngobrol santai tentang apa saja. Ada hal menarik yang ingin kamu ceritakan atau tanyakan hari ini?"
            if stream_callback:
                stream_callback(cas_text)
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", cas_text)
            return AgentResponse(
                content=cas_text,
                working_context=ctx,
                latency_ms=(time.perf_counter() - t_start) * 1000,
                provider_name="LOCAL_DIRECT",
            )

        # FAST PATH 4: Future English Tutor Request (Honest explanation without downloading)
        if is_tutor_req:
            from openbagus.ai.profiles.model_registry import ModelProfileRegistry
            tutor_text = ModelProfileRegistry.get_instance().request_english_tutor_activation()
            if stream_callback:
                stream_callback(tutor_text)
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", tutor_text)
            return AgentResponse(
                content=tutor_text,
                working_context=ctx,
                latency_ms=(time.perf_counter() - t_start) * 1000,
                provider_name="MODEL_REGISTRY",
            )

        # FAST PATH 5: Data Coverage Explanation (Truthful DATA_GAP diagnosis, not ticker DATA)
        if is_coverage_q:
            target_sym = ctx.active_ticker or "RATU"
            cov_tool = self.tools.get("get_data_coverage_status")
            if cov_tool:
                cov_res = cov_tool.execute_with_telemetry({"symbol": target_sym})
                data = cov_res.data or {}
                eod_st = data.get('eod_price_history', 'DATA_GAP')
                cov_text = (
                    f"Katalog OpenBagus memuat profil seluruh 951 emiten BEI secara offline. "
                    f"Untuk emiten {data.get('symbol', target_sym)}, status harga EOD adalah {eod_st}. "
                    f"Bila ada data historis yang belum diimpor ke database lokal, sistem menandainya sebagai DATA_GAP. "
                    f"Data akan dilengkapi saat sinkronisasi feed pasar terhubung."
                )
            else:
                cov_text = (
                    "Katalog OpenBagus memuat profil seluruh 951 emiten BEI secara offline. "
                    "Namun beberapa data harga historis harian berstatus DATA_GAP karena belum diimpor ke database lokal."
                )
            if stream_callback:
                stream_callback(cov_text)
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", cov_text)
            return AgentResponse(
                content=cov_text,
                working_context=ctx,
                latency_ms=(time.perf_counter() - t_start) * 1000,
                provider_name="LOCAL_DIRECT",
            )

        # FAST PATH 6: Computer Control Safety Inquiry
        if is_ctrl_q:
            ctrl_text = (
                "Saya memiliki akses telemetri diagnostik baca-saja (read-only) untuk memantau status sistem "
                "(seperti penggunaan CPU, RAM, GPU, dan perangkat audio). Namun, saya tidak memiliki izin untuk "
                "mengontrol penuh laptop Anda, memodifikasi berkas sistem, menutup aplikasi lain, atau mengeksekusi "
                "perintah berbahaya tanpa izin eksplisit."
            )
            if stream_callback:
                stream_callback(ctrl_text)
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", ctrl_text)
            return AgentResponse(
                content=ctrl_text,
                working_context=ctx,
                latency_ms=(time.perf_counter() - t_start) * 1000,
                provider_name="LOCAL_DIRECT",
            )

        # FAST PATH 7: Local vs Cloud Inquiry
        if is_local_q:
            loc_text = (
                "Saya berjalan 100% secara lokal dan offline di laptop Windows Anda, menggunakan model bahasa Qwen 4B "
                "dengan akselerasi GPU NVIDIA GeForce RTX 3050 melalui CUDA loopback. "
                "Seluruh pemrosesan suara dan data percakapan tetap berada di memori perangkat Anda tanpa dikirim ke cloud."
            )
            if stream_callback:
                stream_callback(loc_text)
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", loc_text)
            return AgentResponse(
                content=loc_text,
                working_context=ctx,
                latency_ms=(time.perf_counter() - t_start) * 1000,
                provider_name="LOCAL_DIRECT",
            )

        # FAST PATH 8: GPU 100% Utilization Inquiry
        if is_gpu_q:
            gpu_text = (
                "Saat memproses inferensi model bahasa lokal atau transkripsi Whisper, GPU NVIDIA RTX 3050 dialokasikan "
                "secara intensif untuk menyelesaikan komputasi matriks secepat mungkin. Lonjakan utilisasi hingga 100% adalah hal normal "
                "dan efisien untuk meminimalkan waktu tunggu jawaban, setelah itu GPU akan langsung kembali ke utilisasi rendah (idle)."
            )
            if stream_callback:
                stream_callback(gpu_text)
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", gpu_text)
            return AgentResponse(
                content=gpu_text,
                working_context=ctx,
                latency_ms=(time.perf_counter() - t_start) * 1000,
                provider_name="LOCAL_DIRECT",
            )

        # FAST PATH 9: Voice Status and Preset Switching
        if any(k in lower_q for k in ("suara yang aktif sekarang apa", "status suara sekarang apa", "suara apa yang aktif", "suara aktif sekarang apa")) or lower_q in ("/voice status", "voice status"):
            from openbagus.ai.tools.system_tools import GetVoiceRuntimeStatusTool
            v_tool = GetVoiceRuntimeStatusTool()
            st, _ = v_tool.run()
            preset = st.get("active_preset", "BAGUSMAX_CALM")
            voice_stat_text = f"Suara Bagusmax yang aktif saat ini adalah preset {preset}."
            if stream_callback:
                stream_callback(voice_stat_text)
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", voice_stat_text)
            return AgentResponse(
                content=voice_stat_text,
                working_context=ctx,
                latency_ms=(time.perf_counter() - t_start) * 1000,
                provider_name="LOCAL_DIRECT",
            )

        vm = re.search(r"(?:/voice\s+preset\s+|suara\s+preset\s+|(?:gunakan|ganti\s+ke|pakai|set)\s+suara\s+)(calm|natural|soft|bagusmax_calm|bagusmax_soft)", lower_q)
        if vm:
            target = vm.group(1).upper()
            from openbagus.ai.tools.system_tools import SetVoicePresetTool
            p_tool = SetVoicePresetTool()
            try:
                res, _ = p_tool.run(preset=target)
                applied = res.get("applied_preset", target)
                preset_text = f"Baik, preset suara Bagusmax berhasil diubah ke {applied}."
            except Exception as e:
                preset_text = f"Maaf, gagal mengubah preset suara: {e}"
            if stream_callback:
                stream_callback(preset_text)
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", preset_text)
            return AgentResponse(
                content=preset_text,
                working_context=ctx,
                latency_ms=(time.perf_counter() - t_start) * 1000,
                provider_name="LOCAL_DIRECT",
            )

        if is_thanks:
            thanks_text = "Sama-sama! Senang bisa membantu Anda. Beritahu saya jika ada hal lain yang ingin didiskusikan."
            if stream_callback:
                stream_callback(thanks_text)
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", thanks_text)
            return AgentResponse(
                content=thanks_text,
                working_context=ctx,
                latency_ms=(time.perf_counter() - t_start) * 1000,
                provider_name="LOCAL_DIRECT",
            )

        if is_pause:
            pause_text = "Baik, saya jeda sejenak. Beritahu saya kapan saja Anda siap untuk melanjutkan."
            if stream_callback:
                stream_callback(pause_text)
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", pause_text)
            return AgentResponse(
                content=pause_text,
                working_context=ctx,
                latency_ms=(time.perf_counter() - t_start) * 1000,
                provider_name="LOCAL_DIRECT",
            )

        if is_simple_qa and "apa itu per" in lower_q:
            per_expl = (
                "**Price to Earnings Ratio (PER)** mengukur valuasi suatu saham dengan membandingkan harga pasar saham "
                "terhadap laba bersih per lembar sahamnya (Earnings Per Share / EPS):\n\n"
                r"$$\text{PER} = \frac{\text{Harga Pasar Saham}}{\text{EPS}}$$" + "\n\n"
                "- **Interpretasi:** PER 10x berarti investor bersedia membayar Rp 10 untuk setiap Rp 1 laba bersih tahunan.\n"
                "- **Peringatan Penting:** PER tidak bermakna atau bernilai negatif untuk emiten yang membukukan kerugian operasional."
            )
            if stream_callback:
                stream_callback(per_expl)
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", per_expl)
            return AgentResponse(
                content=per_expl,
                working_context=ctx,
                latency_ms=(time.perf_counter() - t_start) * 1000,
                provider_name="LOCAL_DIRECT",
            )

        # STEP 4: Build System Message and Conversation History with Adaptive Domain + Emotion Mirroring
        if is_financial:
            sys_prompt = FINANCIAL_SYSTEM_PROMPT.format(
                active_ticker=ctx.active_ticker or "Belum ditentukan",
                active_strategy=ctx.strategy,
                active_horizon=ctx.time_horizon,
                active_constraints=json.dumps(ctx.explicit_constraints, ensure_ascii=False),
                active_candidates=json.dumps([c.get("ticker", c.get("symbol")) for c in ctx.active_candidates[:5]], ensure_ascii=False),
            )
        else:
            sys_prompt = GENERAL_SYSTEM_PROMPT

        if emo_match is not None and emo_match.llm_mood_instruction:
            sys_prompt = sys_prompt + "\n\n" + emo_match.llm_mood_instruction


        messages: list[ChatMessage] = [ChatMessage(role="system", content=sys_prompt)]

        # Append recent turns (up to 4 turns for bounded context, compacting long text)
        for t in ctx.turns[-4:]:
            content = t["content"]
            if len(content) > 800:
                content = content[:800] + "... [ringkasan respon]"
            messages.append(ChatMessage(role=t["role"], content=content))
        messages.append(ChatMessage(role="user", content=user_query))

        tool_defs = self.tools.list_definitions()
        if not is_financial:
            tool_defs = [t for t in tool_defs if t.name in ("get_system_diagnostics", "get_runtime_capabilities", "get_voice_runtime_status")]

        # STEP 5: Multi-Step Bounded Agent Loop
        final_text = ""
        iterations = 0
        max_iters = prof.max_tool_iterations

        while iterations < max_iters:
            iterations += 1
            current_tools = tool_defs if iterations == 1 else None
            try:
                resp = self.provider.generate(
                    messages=messages,
                    tools=current_tools,
                    max_tokens=prof.max_tokens,
                    temperature=prof.temperature,
                    stream=False,  # tools loop executes synchronously; final reply can stream
                    timeout=prof.timeout_seconds,
                )
            except Exception as e:
                logger.warning("Provider generation failed (%s); falling back to deterministic provider", e)
                fallback_p = DeterministicFallbackProvider()
                resp = fallback_p.generate(messages=messages, tools=None)

            if isinstance(resp, Iterator):  # handle stream fallback
                chunks = list(resp)
                resp = ChatCompletionResponse(
                    content="".join(c.delta_content for c in chunks),
                    finish_reason="stop",
                    provider_name=self.provider.get_provider_name(),
                )

            # Check if model called tools
            if resp.tool_calls:
                messages.append(ChatMessage(
                    role="assistant",
                    content=resp.content,
                    tool_calls=resp.tool_calls,
                ))

                for tc in resp.tool_calls:
                    # Guard: do not trigger control_bagusmax reset if query was about stock/timeframe
                    if tc.function_name == "control_bagusmax":
                        act = str(tc.arguments.get("action", "")).lower()
                        if act in ("reset", "move", "rotate") and ("saham" in lower_q or "emiten" in lower_q or "timeframe" in lower_q) and not any(k in lower_q for k in ("bagusmax", "3d", "karakter", "jendela", "layar", "companion")):
                            logger.info("Intercepted false control_bagusmax reset during stock query; ignoring companion tool")
                            continue

                    valid_args, err = SecurityGuard.validate_tool_arguments(tc.function_name, tc.arguments)

                    if not valid_args:
                        tool_res_str = json.dumps({"error": err})
                    else:
                        try:
                            from openbagus.companion.controller import CompanionController
                            comp = CompanionController.get_instance()
                            comp.tool_execution_started(tc.function_name)
                        except Exception:
                            comp = None
                        try:
                            tool_res = self.tools.execute(tc.function_name, tc.arguments)
                        finally:
                            if comp is not None:
                                try:
                                    comp.tool_execution_finished(tc.function_name)
                                except Exception:
                                    pass

                        executed_tools.append({
                            "name": tc.function_name,
                            "arguments": tc.arguments,
                            "success": tool_res.success,
                            "error": tool_res.error,
                            "latency_ms": tool_res.latency_ms,
                            "data": tool_res.data,
                            "provenance": tool_res.provenance,
                        })
                        if tool_res.success and isinstance(tool_res.data, dict) and tool_res.data.get("status") == "DATA_GAP":
                            data_gaps.append(f"{tc.function_name}: {tool_res.data.get('message')}")

                        # Update active candidates if screener ran
                        if tc.function_name == "run_screener" and tool_res.success:
                            cands = tool_res.data.get("candidates", [])
                            if cands:
                                ctx.active_candidates = cands
                        elif tc.function_name == "resolve_security" and tool_res.success:
                            sym = tool_res.data.get("symbol")
                            if sym:
                                ctx.active_ticker = sym
                                ctx.active_ticker_name = tool_res.data.get("name")

                        tool_res_str = json.dumps(tool_res.data if tool_res.success else {"error": tool_res.error}, ensure_ascii=False)
                        if len(tool_res_str) > 1500:
                            tool_res_str = tool_res_str[:1500] + "... [TRUNCATED]"

                    messages.append(ChatMessage(
                        role="tool",
                        content=tool_res_str,
                        tool_call_id=tc.id,
                        name=tc.function_name,
                    ))
            else:
                final_text = resp.content
                break

        # Check if financial query needs core financial tools that were not executed
        if is_financial and ctx.active_ticker:
            act_t = ctx.active_ticker
            # Ensure price tool
            if any(w in lower_q for w in ("harga", "volume", "eod", "analisis", "valuasi")) and not any(t["name"] == "get_market_price" for t in executed_tools):
                if hasattr(self.tools, "_tools") and "get_market_price" in self.tools._tools:
                    res = self.tools.execute("get_market_price", {"ticker": act_t})
                    executed_tools.append({"name": "get_market_price", "arguments": {"ticker": act_t}, "success": res.success, "error": res.error, "latency_ms": res.latency_ms, "data": res.data})
            # Ensure financial statements tool
            if any(w in lower_q for w in ("laporan keuangan", "lapkeu", "neraca", "analisis", "kinerja")) and not any(t["name"] == "get_financial_statement" for t in executed_tools):
                if hasattr(self.tools, "_tools") and "get_financial_statement" in self.tools._tools:
                    res = self.tools.execute("get_financial_statement", {"ticker": act_t})
                    executed_tools.append({"name": "get_financial_statement", "arguments": {"ticker": act_t}, "success": res.success, "error": res.error, "latency_ms": res.latency_ms, "data": res.data})
            # Ensure ratios tool
            if any(w in lower_q for w in ("rasio", "per", "pbv", "der", "roe", "analisis")) and not any(t["name"] == "calculate_financial_ratios" for t in executed_tools):
                if hasattr(self.tools, "_tools") and "calculate_financial_ratios" in self.tools._tools:
                    res = self.tools.execute("calculate_financial_ratios", {"ticker": act_t})
                    executed_tools.append({"name": "calculate_financial_ratios", "arguments": {"ticker": act_t}, "success": res.success, "error": res.error, "latency_ms": res.latency_ms, "data": res.data})
            # Ensure events tool
            if any(w in lower_q for w in ("katalis", "event", "berita", "pengumuman", "analisis")) and not any(t["name"] in ("get_recent_company_events", "search_official_disclosures") for t in executed_tools):
                if hasattr(self.tools, "_tools") and "get_recent_company_events" in self.tools._tools:
                    res = self.tools.execute("get_recent_company_events", {"ticker": act_t})
                    executed_tools.append({"name": "get_recent_company_events", "arguments": {"ticker": act_t}, "success": res.success, "error": res.error, "latency_ms": res.latency_ms, "data": res.data})

        # If loop ended without final text or provider produced hallucinated nulls while executed tools have evidence
        has_null_hallucination = (
            any(phrase in (final_text or "").lower() for phrase in (
                "tidak tersedia (null)", "belum tersedia secara lokal", "data_gap", "offline_unavailable", "laporan keuangan: tidak tersedia"
            )) and any(t["name"] in ("get_financial_statement", "calculate_financial_ratios", "get_market_price") and t.get("success") for t in executed_tools)
        )
        if not final_text or has_null_hallucination or (executed_tools and (self.provider.get_provider_name() == "DETERMINISTIC_FALLBACK" or "tersedia di katalog lokal OpenBagus" in final_text)):
            if executed_tools:
                # Compose evidence-backed response from executed tools
                final_text = self._compose_evidence_response(ctx, executed_tools, user_query)
            else:
                final_text = resp.content if resp and resp.content else "Saya telah menerima pertanyaan Anda, namun data pendukung belum mencukupi untuk analisis lengkap."
        if is_financial:
            final_text = self._compose_evidence_response(ctx, executed_tools, user_query) if executed_tools else "Tool belum menghasilkan bukti untuk permintaan riset ini. Saya tidak dapat menyajikan angka atau kesimpulan finansial tanpa sumber."

        # Capture thinking trace (DEEP_REASONING mode only) — NEVER expose to TTS or user-facing output
        if cancellation is not None and cancellation.is_set():
            return AgentResponse(content="", working_context=ctx, provider_name="CANCELLED")
        thinking_trace = getattr(resp, "thinking_trace", "") or "" if resp else ""

        # Parse & strip optional [MOOD:...] / [GESTURE:...] tags emitted by the LLM;
        # fall back to matched conversational emotion/gesture from the 1,500+ scenario engine
        parsed_emotion = "NEUTRAL"
        parsed_gesture: str | None = None
        if final_text:
            final_text, parsed_emotion, parsed_gesture = self._extract_expression_tags(final_text)
        if emo_match is not None and emo_match.emotion != "NEUTRAL":
            if parsed_emotion == "NEUTRAL":
                parsed_emotion = emo_match.emotion
            if not parsed_gesture and emo_match.gesture:
                parsed_gesture = emo_match.gesture

        # Stream callback delivery for responsive terminal UX
        if stream_callback and final_text:
            stream_callback(final_text)

        elapsed = (time.perf_counter() - t_start) * 1000
        ctx.record_turn("user", user_query)
        ctx.record_turn("assistant", final_text)

        return AgentResponse(
            content=final_text,
            tool_calls_executed=executed_tools,
            working_context=ctx,
            latency_ms=elapsed,
            provider_name=resp.provider_name or self.provider.get_provider_name(),
            data_gaps=data_gaps,
            thinking_trace=thinking_trace,
            emotion=parsed_emotion,
            gesture=parsed_gesture,
            scenario_id=emo_match.scenario_id if emo_match is not None else "",
        )

    @staticmethod
    def _extract_expression_tags(text: str) -> tuple[str, str, str | None]:
        emotion = "NEUTRAL"
        gesture: str | None = None
        cleaned = text
        m_mood = re.search(r"\[MOOD:\s*([A-Za-z]+)\s*\]", cleaned, flags=re.IGNORECASE)
        if m_mood:
            emotion = m_mood.group(1).upper()
            cleaned = re.sub(r"\[MOOD:\s*[A-Za-z]+\s*\]\s*", "", cleaned, flags=re.IGNORECASE)
        m_gest = re.search(r"\[GESTURE:\s*([A-Za-z]+)\s*\]", cleaned, flags=re.IGNORECASE)
        if m_gest:
            gesture = m_gest.group(1).lower()
            cleaned = re.sub(r"\[GESTURE:\s*[A-Za-z]+\s*\]\s*", "", cleaned, flags=re.IGNORECASE)
        return cleaned.strip(), emotion, gesture

    def _handle_companion_expression_intent(
        self,
        user_query: str,
        lower_q: str,
        ctx: WorkingContext,
        t_start: float,
        stream_callback: Callable[[str], None] | None,
    ) -> AgentResponse | None:
        rules: list[tuple[str, str, str, str]] = [
            (r"\b(?:menari|joget|goyang|dance)\b", "dance", "HAPPY", "Asyik! Ayo kita menari bareng!"),
            (r"\b(?:gestur\s+sapa|lambaikan|lambai|sapa\s+(?:dulu|saya|dong|hai)|coba\s+sapa|wave)\b", "wave", "HAPPY", "Hai! Halo semuanya, saya Bagusmax! Senang bisa menemani Anda hari ini!"),
            (r"\b(?:marah|kesal|ngamuk|emosi\s+marah|muka\s+marah)\b", "angry", "ANGRY", "Hmph! Baik, mode tegas aktif! Jangan macam-macam ya!"),
            (r"\b(?:sedih|nangis|murung|kecewa|emosi\s+sedih|muka\s+sedih)\b", "sad", "SAD", "Aww... saya jadi ikut sedih mendengarnya. Tetap semangat ya..."),
            (r"\b(?:senang|gembira|bahagia|hore|yeay|cheer|rayakan|emosi\s+senang)\b", "cheer", "HAPPY", "Yeay! Saya senang sekali hari ini!"),
            (r"\b(?:kaget|terkejut|syok|emosi\s+kaget)\b", "surprised", "SURPRISED", "Whoa! Kaget banget saya!"),
            (r"\b(?:bingung|heran|emosi\s+bingung)\b", "confused", "CONFUSED", "Hmm, sebentar... saya jadi bingung nih."),
            (r"\b(?:malu|blush|salting)\b", "shy", "SHY", "Hehe, jadi malu nih saya..."),
            (r"\b(?:hormat|membungkuk|bow)\b", "bow", "CALM", "Siap, salam hormat dari Bagusmax!"),
            (r"\b(?:angguk|mengangguk|nod)\b", "nod", "HAPPY", "Siap, saya mengangguk setuju!"),
            (r"\b(?:geleng|menggeleng|shake)\b", "shake", "NEUTRAL", "Tidak begitu ya, saya geleng-geleng kepala nih."),
            (r"\b(?:putar\s+badan|muter|spin)\b", "spin", "HAPPY", "Wuuush! Putar tiga ratus enam puluh derajat!"),
        ]
        for pattern, gesture, emotion, reply in rules:
            if re.search(pattern, lower_q):
                try:
                    from openbagus.companion.controller import CompanionController
                    comp = CompanionController.get_instance()
                    comp.trigger_gesture(gesture)
                    comp.set_emotion(emotion)
                except Exception:
                    pass
                ctx.record_turn("user", user_query)
                ctx.record_turn("assistant", reply)
                if stream_callback:
                    stream_callback(reply)
                return AgentResponse(
                    content=reply,
                    working_context=ctx,
                    latency_ms=(time.perf_counter() - t_start) * 1000.0,
                    provider_name="COMPANION_EXPRESSION",
                    emotion=emotion,
                    gesture=gesture,
                )
        return None

    def _handle_standalone_chart_intent(
        self,
        user_query: str,
        lower_q: str,
        ctx: WorkingContext,
        t_start: float,
        stream_callback: Callable[[str], None] | None,
    ) -> AgentResponse | None:
        crypto_syms = {"BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA"}
        sym = ""
        is_crypto = False
        # Timeframe detection
        tf = "1h"
        if re.search(r"\b(?:15m|15\s*menit)\b", lower_q):
            tf = "15m"
        elif re.search(r"\b(?:h4|4h|4\s*jam)\b", lower_q):
            tf = "4h"
        elif re.search(r"\b(?:d1|1d|harian|daily)\b", lower_q):
            tf = "1d"
        elif re.search(r"\b(?:h1|1h|1\s*jam)\b", lower_q):
            tf = "1h"

        tokens = re.findall(r"\b[A-Za-z]{2,8}\b", user_query.upper())
        for tok in tokens:
            base = re.sub(r"(?:USDT|USD)$", "", tok)
            if base in crypto_syms:
                sym = base
                is_crypto = True
                break
        if not sym:
            for tok in tokens:
                if tok in {"BBCA", "BBRI", "BMRI", "BBNI", "TLKM", "ASII", "ANTM", "ADRO", "PTBA", "ICBP", "INDF", "GOTO", "BUKA", "BRIS", "ISAT", "UNTR", "KLBF", "BREN", "AMMN", "PGAS", "MEDC", "RATU"}:
                    sym = tok
                    is_crypto = False
                    break
        if not sym and ctx.active_ticker:
            sym = ctx.active_ticker.upper().replace("USDT", "")
            is_crypto = sym in crypto_syms
        if not sym:
            sym = "BTC"
            is_crypto = True

        candles: list[dict[str, Any]] = []
        currency = "USDT" if is_crypto else "IDR"
        source = ""
        try:
            if is_crypto:
                from openbagus.data.registry import BinanceVisionCryptoProvider
                res = BinanceVisionCryptoProvider().fetch_ohlcv(f"{sym}USDT", timeframe=tf, limit=120)
                if res.success and isinstance(res.data, dict):
                    candles = res.data.get("bars", []) or []
                    source = "Binance Vision LIVE"
            else:
                from openbagus.core.env import get_repo_root
                from openbagus.domains.equities.data import EquityData
                raw = EquityData(get_repo_root()).load(sym, auto_fetch=True)
                candles = raw.get("candles", [])[-120:] if isinstance(raw, dict) else []
                currency = raw.get("currency", "IDR") if isinstance(raw, dict) else "IDR"
                source = "Yahoo Finance (Delay ~15m / EOD)"
                tf = "D1"
        except Exception as exc:
            logger.warning("Chart fetch failed for %s: %s", sym, exc)

        if not candles:
            msg = f"Maaf, data grafik untuk {sym} belum bisa diambil saat ini."
            ctx.record_turn("user", user_query)
            ctx.record_turn("assistant", msg)
            if stream_callback:
                stream_callback(msg)
            return AgentResponse(
                content=msg,
                working_context=ctx,
                latency_ms=(time.perf_counter() - t_start) * 1000.0,
                provider_name="CHART_VIEWER",
                emotion="SAD",
                gesture="sad",
            )

        from openbagus.reporting.visualizer import generate_html_report
        html_path = generate_html_report(
            asset=sym,
            candles=candles,
            timeframe=tf.upper(),
            currency=currency,
            source=source,
        )
        last_close = float(candles[-1].get("close", 0.0))
        first_open = float(candles[0].get("open", last_close) or last_close)
        pct = ((last_close - first_open) / first_open * 100.0) if first_open > 0 else 0.0
        direction = "naik" if pct >= 0 else "turun"
        price_str = f"{last_close:,.2f} {currency}" if is_crypto else f"Rp {last_close:,.0f}"
        reply = f"Ini grafik {sym} ({tf.upper()}). Harga terakhir {price_str}, {direction} {abs(pct):.2f}% dari awal periode. Sumber: {source}."
        ctx.active_ticker = sym
        ctx.record_turn("user", user_query)
        ctx.record_turn("assistant", reply)
        if stream_callback:
            stream_callback(reply)
        return AgentResponse(
            content=reply,
            working_context=ctx,
            latency_ms=(time.perf_counter() - t_start) * 1000.0,
            provider_name="CHART_VIEWER",
            emotion="HAPPY" if pct >= 0 else "CONFUSED",
            gesture="nod",
            ui_action={
                "type": "open_chart",
                "asset": sym,
                "timeframe": tf.upper(),
                "html_path": str(html_path),
                "title": f"Grafik {sym} ({tf.upper()}) — OpenBagus",
            },
        )

    def _run_financial_evidence(self, query, ctx, started, callback, cancellation=None):
        lower = query.lower()
        names = ["resolve_security"]
        if any(w in lower for w in ("harga", "volume", "analisis", "timeframe", "bandingkan", "ganti", "pindah")):
            names.append("get_market_price")
        if any(w in lower for w in ("laporan", "neraca", "analisis", "keuangan")):
            names.append("get_financial_statement")
        if any(w in lower for w in ("rasio", "roe", "der", "analisis")):
            names.append("calculate_financial_ratios")
        if any(w in lower for w in ("pbv", "per", "valuasi")):
            names.append("calculate_valuation")
        if any(w in lower for w in ("katalis", "berita", "pengumuman", "analisis")):
            names.append("get_recent_company_events")
        if any(w in lower for w in ("volume", "likuid")):
            names.append("get_liquidity_metrics")
        targets = [ctx.active_ticker]
        if ctx.market == "CRYPTO":
            names = ["resolve_security", "get_market_price"]
        if re.search(r"\b(?:bandingkan|komparasi|versus|vs)\b", lower):
            targets += [t for t in ctx.comparison_tickers if t not in targets]
        executed, sections = [], []
        for ticker in targets:
            rows = []
            for name in names:
                if cancellation is not None and cancellation.is_set():
                    return AgentResponse(content="", working_context=ctx, provider_name="CANCELLED")
                if self.tools.get(name) is None:
                    continue
                args = {"query": ticker} if name == "resolve_security" else {"ticker": ticker}
                result = self.tools.execute(name, args)
                row = {"name": name, "arguments": args, **result.to_dict(), "retrieved_at": datetime.now(timezone.utc).isoformat()}
                data = result.data if isinstance(result.data, dict) else {}
                aliases = (ticker, ticker + "USDT", ticker + "/USDT") if ctx.market == "CRYPTO" else (ticker,)
                if data.get("symbol", ticker) not in aliases:
                    row.update(success=False, error="INSTRUMENT_MISMATCH", data=None)
                rows.append(row)
                if name == "resolve_security" and row["success"] and ticker == ctx.active_ticker:
                    ctx.active_ticker_name = data.get("name")
            executed.extend(rows)
            sections.append(self._compose_evidence_response(ctx, rows, query))
            for row in rows:
                provenance = row.get("provenance", {})
                data = row.get("data") or {}
                observed = data.get("observation_date") or data.get("period") or provenance.get("date") or "tidak tersedia"
                source = provenance.get("source") or data.get("source") or "sumber tidak tersedia"
                status = "UNAVAILABLE" if not row["success"] or data.get("status") in ("DATA_GAP", "UNAVAILABLE") or data.get("valuation_status") == "DATA_GAP" else "CACHED"
                link = provenance.get("source_url") or data.get("source_url") or "tautan dokumen belum tersedia"
                sections.append(f"Sumber {row['name']}: {source} | {link} | observasi/periode: {observed} | diakses UTC: {row['retrieved_at']} | {status}; bukan klaim real-time.")
                if not row["success"]:
                    sections.append(f"Tool gagal: {row.get('error') or 'UNAVAILABLE'}")
        ctx.prior_observations["last_verified_evidence"] = executed
        text = "\n\n".join(sections)
        ctx.record_turn("user", query)
        ctx.record_turn("assistant", text)
        if callback:
            callback(text)
        return AgentResponse(content=text, tool_calls_executed=executed, working_context=ctx,
                             provider_name="EVIDENCE_TOOLS", latency_ms=(time.perf_counter()-started)*1000,
                             data_gaps=[r["name"] for r in executed if not r["success"] or (r.get("data") or {}).get("status") == "DATA_GAP"])

    @classmethod
    def submit_turn(
        cls,
        session_id: str,
        text: str,
        mode: str = "FAST",
        input_channel: str = "TEXT",
    ) -> "AgentResponse":
        """Convenience factory for voice system and external callers.

        Gets (or creates) the singleton AgentHarness and runs one conversational turn.
        session_id is unused here (kept for API compatibility with voice turn controller).
        input_channel may be 'TEXT' or 'VOICE' (affects system prompt context in future).
        """
        harness = cls()
        return harness.run(user_query=text, mode=mode)


    def _compose_evidence_response(
        self,
        ctx: WorkingContext,
        executed_tools: list[dict[str, Any]],
        user_query: str,
    ) -> str:
        """Synthesizes structured tool results into a fluent, natural Indonesian answer with real numerical evidence."""
        ticker = ctx.active_ticker or "Aset / Pasar"
        lines = []
        amount_units = {"IDR": "Rp", "USD": "USD", "million_IDR": "juta Rp", "billion_IDR": "miliar Rp",
                        "trillion_IDR": "triliun Rp", "million_USD": "juta USD", "billion_USD": "miliar USD"}

        macro_tool = next((t for t in executed_tools if t["name"] == "get_macro_series"), None)
        coverage_tool = next((t for t in executed_tools if t["name"] == "get_data_coverage"), None)
        screener_tool = next((t for t in executed_tools if t["name"] == "run_screener"), None)
        profile_tool = next((t for t in executed_tools if t["name"] in ("resolve_security", "get_company_profile")), None)
        price_tool = next((t for t in executed_tools if t["name"] == "get_market_price"), None)
        ohlcv_tool = next((t for t in executed_tools if t["name"] == "get_ohlcv"), None)
        events_tool = next((t for t in executed_tools if t["name"] in ("get_recent_company_events", "search_official_disclosures")), None)
        ratios_tool = next((t for t in executed_tools if t["name"] == "calculate_financial_ratios"), None)
        val_tool = next((t for t in executed_tools if t["name"] == "calculate_valuation"), None)
        liquidity_tool = next((t for t in executed_tools if t["name"] == "get_liquidity_metrics"), None)
        stmt_tool = next((t for t in executed_tools if t["name"] == "get_financial_statement"), None)
        prov_tool = next((t for t in executed_tools if t["name"] == "get_financial_provenance"), None)

        # 0. Provenance inquiry formatting
        if prov_tool and prov_tool.get("success"):
            pr_data = prov_tool.get("data") or {}
            sym = pr_data.get("symbol", ticker)
            lines.append(f"Berikut silsilah dan bukti provenansi data resmi untuk **{sym}**:")
            lines.append(f"- **Periode Laporan:** {pr_data.get('period', '-')}")
            lines.append(f"- **Metrik Diperiksa:** {pr_data.get('metric', '-')}")
            val = pr_data.get('value')
            val_str = f"{val:,.0f}" if isinstance(val, (int, float)) else str(val)
            lines.append(f"- **Nilai Faktual:** {val_str} ({pr_data.get('unit_scaling', '-')})")
            lines.append(f"- **Dokumen & Tautan Sumber:** {pr_data.get('source_url', '-')}")
            lines.append(f"- **Status Verifikasi Akuntansi:** {'TERVERIFIKASI (VALID)' if pr_data.get('verified') else 'UNVERIFIED'}")
            lines.append(f"- **Penyimpanan Operasional:** SQLite Database terpusat di `%LOCALAPPDATA%\\OpenBagus\\data\\equities\\financial_facts.db`.")
            lines.append("\nSeluruh angka diperoleh langsung dari dokumen emiten resmi tanpa fabrikasi.")
            return "\n".join(lines)

        # 1. Macro indicators special formatting
        if macro_tool and macro_tool.get("success"):
            m_data = macro_tool.get("data") or {}
            ind = m_data.get("indicator", "MACRO")
            val = m_data.get("latest_value")
            unit = m_data.get("unit", "")
            period = m_data.get("period", "")
            source = m_data.get("source", "World Bank Open Data")
            lines.append(f"Berikut data indikator makroekonomi resmi untuk **{ind} (Indonesia)**:")
            lines.append(f"- **Nilai Terakhir:** {val} {unit} (Tahun/Periode: {period})")
            lines.append(f"- **Sumber Resmi:** {source}")
            hist = m_data.get("history", [])
            if len(hist) > 1:
                hist_str = ", ".join(f"{h.get('date')}: {h.get('value')} {unit}" for h in hist[1:5])
                lines.append(f"- **Tren Historis:** {hist_str}")
            lines.append("\nApakah Anda ingin memeriksa indikator makro lainnya seperti PDB atau Kurs Acuan?")
            return "\n".join(lines)

        # 2. Coverage audit formatting
        if coverage_tool and coverage_tool.get("success"):
            c_data = coverage_tool.get("data") or {}
            sym = c_data.get("symbol")
            if sym:
                lines.append(f"Hasil audit ketersediaan data untuk emiten **{sym}**:")
                lines.append(f"- **Nama Emiten:** {c_data.get('name', '-')}")
                lines.append(f"- **Papan & Sektor:** {c_data.get('board', '-')} / {c_data.get('sector', '-')}")
                lines.append(f"- **Status Profil:** {c_data.get('profile_status')}")
                lines.append(f"- **Harga Harian EOD:** {c_data.get('daily_eod_status')}")
                lines.append(f"- **Laporan Keuangan:** {c_data.get('financial_statements')} (Periode: {', '.join(c_data.get('available_periods', [])) or 'Belum ada'})")
                lines.append(f"- **Sumber Data:** {c_data.get('official_source')}")
            else:
                lines.append("Audit cakupan semesta pasar saham BEI:")
                lines.append(f"- **Total Emiten Terdaftar:** {c_data.get('total_issuers', 951)} emiten")
                lines.append(f"- **Emiten dengan Profil:** {c_data.get('issuers_with_profile', 968)}")
                lines.append(f"- **Laporan Keuangan Tersedia:** {c_data.get('issuers_with_financials')} emiten ({c_data.get('total_statements_stored')} laporan)")
            return "\n".join(lines)

        # 3. Screener formatting
        if screener_tool and screener_tool.get("success"):
            cands = ctx.active_candidates or (screener_tool.get("data") or {}).get("candidates", [])
            if cands:
                lines.append(f"Saya telah memindai semesta saham untuk setup **{ctx.strategy or 'SWING_BREAKOUT'}** pada horizon **{ctx.time_horizon or 'D1'}**.")
                lines.append(f"Ditemukan {len(cands)} kandidat yang memenuhi kriteria awal:\n")
                for i, c in enumerate(cands[:5], 1):
                    sym = c.get("ticker", c.get("symbol", "-"))
                    board = c.get("board", "-")
                    strat = c.get("strategy", "-")
                    entry = c.get("entry", 0.0)
                    sl = c.get("sl", 0.0)
                    lines.append(f"{i}. **{sym}** ({board}) — Setup: `{strat}` | Acuan Entry: Rp {entry:,.0f} | Stop Loss: Rp {sl:,.0f}")
                lines.append("\n**Rekomendasi Langkah Berikutnya:** Anda dapat menanyakan rincian salah satu kandidat (misal: *'Analisis yang nomor 1'* atau *'Bagaimana likuiditasnya?'*).")
            else:
                lines.append(f"Hasil pemindaian semesta saham untuk setup **{ctx.strategy or 'SWING_BREAKOUT'}** pada horizon **{ctx.time_horizon or 'D1'}**:")
                lines.append("- **Status:** Tidak ada emiten yang memenuhi seluruh kriteria volume expansion dan momentum breakout terverifikasi secara bersamaan saat ini.")
                lines.append("- **Catatan Risiko:** Sistem menghindari rekomendasi semu tanpa lonjakan volume dan likuiditas teruji.")
            return "\n".join(lines)

        # 3b. Comparison formatting
        comp_tool = next((t for t in executed_tools if t["name"] == "compare_company_fundamentals"), None)
        if comp_tool and comp_tool.get("success"):
            c_data = comp_tool.get("data") or {}
            matrix = c_data.get("comparison_matrix", [])
            lines.append("Berikut perbandingan data finansial dan pasar terverifikasi:")
            for item in matrix:
                sym = item.get("symbol", "-")
                px = item.get("price")
                px_str = f"Rp {px:,.0f}" if px is not None else "UNAVAILABLE"
                per = item.get("period", "")
                stat = item.get("status")
                if stat == "DATA_GAP":
                    lines.append(f"- **{sym}:** Harga {px_str} | Laporan Keuangan: DATA_GAP (belum diimpor ke penyimpanan lokal).")
                else:
                    rev = item.get("revenue")
                    rev_str = f"{rev:,.0f}" if rev is not None else "-"
                    ni = item.get("net_income")
                    ni_str = f"{ni:,.0f}" if ni is not None else "-"
                    roe = item.get("roe_pct")
                    roe_str = f"{roe:.2f}%" if roe is not None else "-"
                    der = item.get("der")
                    der_str = f"{der:.2f}x" if der is not None else "-"
                    lines.append(f"- **{sym} ({per}):** Harga {px_str} | Pendapatan: {rev_str} | Laba Bersih: {ni_str} | ROE: {roe_str} | DER: {der_str}")
            lines.append("\nApakah Anda ingin memeriksa aspek fundamental salah satu emiten secara lebih mendalam?")
            return "\n".join(lines)

        # 4. Asset / Issuer Specific Synthesis
        target_sym = None
        for t in (stmt_tool, ratios_tool, price_tool, profile_tool):
            if t and t.get("success") and isinstance(t.get("data"), dict):
                target_sym = t["data"].get("symbol") or t["data"].get("ticker")
                if target_sym:
                    break
        effective_ticker = target_sym or ticker
        lines.append(f"Berikut data yang tersedia untuk **{effective_ticker}**:")

        if profile_tool and profile_tool.get("success"):
            p_data = profile_tool.get("data") or {}
            c_name = p_data.get("name", "")
            board = p_data.get("board", "")
            sector = p_data.get("sector", "")
            if c_name:
                lines.append(f"- **Profil Emiten:** {c_name} (Papan: {board}, Sektor: {sector}).")

        if price_tool and price_tool.get("success"):
            p_data = price_tool.get("data") or {}
            if p_data.get("status") == "DATA_GAP":
                lines.append("- **Harga Pasar:** DATA_GAP; sumber harga yang diminta belum menghasilkan data. Tidak ada harga pengganti yang diasumsikan.")
            elif p_data.get("asset_type") == "CRYPTO" or p_data.get("is_crypto"):
                px = p_data.get("price")
                h24 = p_data.get("high_24h", p_data.get("high"))
                l24 = p_data.get("low_24h", p_data.get("low"))
                v24 = p_data.get("volume_24h", p_data.get("volume"))
                obs = p_data.get("observation_date", "-")
                lines.append(f"- **Harga Spot Kripto:** {px} {p_data.get('currency', 'USDT')} | rentang 24j: {l24} - {h24} | Observasi: {obs}")
                lines.append(f"- **Volume:** {v24} (satuan mengikuti provider; jangan dianggap otomatis volume dalam BTC).")
            elif p_data.get("close") is not None:
                c_close = p_data.get("close", 0.0)
                c_open = p_data.get("open", 0.0)
                c_high = p_data.get("high", 0.0)
                c_low = p_data.get("low", 0.0)
                c_vol = p_data.get("volume", 0)
                obs = p_data.get("observation_date", "-")
                lines.append(f"- **Harga Pasar Terakhir:** Rp {c_close:,.0f} (Open: Rp {c_open:,.0f}, High: Rp {c_high:,.0f}, Low: Rp {c_low:,.0f})")
                lines.append(f"- **Volume Perdagangan:** {c_vol:,.0f} lembar saham (per {obs}).")

        if ohlcv_tool and ohlcv_tool.get("success"):
            o_data = ohlcv_tool.get("data") or {}
            bars_cnt = o_data.get("count", len(o_data.get("bars", [])))
            lines.append(f"- **Riwayat Bar OHLCV:** Tersedia {bars_cnt} bar harga terverifikasi ({o_data.get('timeframe', 'D1')}).")

        if ratios_tool and ratios_tool.get("success"):
            r_data = ratios_tool.get("data") or {}
            if r_data.get("status") == "DATA_GAP":
                lines.append(f"- **Rasio Finansial:** DATA_GAP (Laporan keuangan belum tersedia di penyimpanan lokal).")
            else:
                per = r_data.get("period", "")
                prof = r_data.get("profitability", {})
                solv = r_data.get("solvency", {})
                liq = r_data.get("liquidity", {})
                bank = r_data.get("reported_banking_ratios")
                is_bank = effective_ticker in ("BBCA", "BBRI", "BMRI", "BBNI", "BBTN", "BDMN", "BNGA", "BRIS")

                der = r_data.get("der") if r_data.get("der") is not None else solv.get("debt_to_equity")
                cr = r_data.get("current_ratio") if r_data.get("current_ratio") is not None else liq.get("current_ratio")
                roe = r_data.get("roe_pct") if r_data.get("roe_pct") is not None else prof.get("return_on_equity_pct")
                npm = r_data.get("net_margin_pct") if r_data.get("net_margin_pct") is not None else prof.get("net_profit_margin_pct")
                gm = r_data.get("gross_margin_pct")
                curr = r_data.get("currency", "IDR")
                rev = r_data.get("revenue")
                ni = r_data.get("net_income")

                roe_str = f"{roe:.2f}%" if isinstance(roe, (int, float)) else "-"
                npm_str = f"{npm:.2f}%" if isinstance(npm, (int, float)) else "-"
                if is_bank or bank:
                    nim = bank.get("nim_net_interest_margin_pct", "-") if bank else "-"
                    car = bank.get("car_capital_adequacy_ratio_pct", "-") if bank else "-"
                    npl = bank.get("npl_gross_pct", "-") if bank else "-"
                    bank_ratios = f"NIM: {nim}%, CAR: {car}%, NPL: {npl}%, " if bank else ""
                    lines.append(f"- **Metrik Perbankan ({per}):** {bank_ratios}ROE: {roe_str} | Net Margin: {npm_str}. Catatan: Rasio DER/CR tidak diterapkan untuk perbankan karena liabilitas didominasi DPK nasabah.")
                else:
                    curr_sym = amount_units.get(r_data.get("unit") or curr, f"{r_data.get('unit')} {curr}")
                    der_str = f"{der:.2f}x" if isinstance(der, (int, float)) else "Unverified"
                    cr_str = f"{cr:.2f}x" if isinstance(cr, (int, float)) else "Unverified"
                    gm_str = f" | Gross Margin: {gm:.2f}%" if isinstance(gm, (int, float)) else ""
                    rev_str = f" | Pendapatan: {curr_sym} {rev:,.0f}" if isinstance(rev, (int, float)) else ""
                    ni_str = f" | Laba Bersih: {curr_sym} {ni:,.0f}" if isinstance(ni, (int, float)) else ""
                    lines.append(f"- **Rasio & Kinerja Finansial ({per}, {curr}):** DER: {der_str} | Current Ratio: {cr_str} | ROE: {roe_str} | Net Margin: {npm_str}{gm_str}{rev_str}{ni_str}. Status Solvabilitas: {r_data.get('accounting_health', 'Normal')}.")

        if val_tool and val_tool.get("success"):
            v_data = val_tool.get("data") or {}
            pe = v_data.get("price_to_earnings")
            pb = v_data.get("price_to_book")
            eps = v_data.get("earnings_per_share")
            mcap = v_data.get("market_cap")
            pe_str = f"{pe:.2f}x" if isinstance(pe, (int, float)) else "-"
            pb_str = f"{pb:.2f}x" if isinstance(pb, (int, float)) else "-"
            eps_str = f"Rp {eps:,.2f}" if isinstance(eps, (int, float)) else "-"
            mcap_str = f"Rp {mcap / 1e12:,.2f} Triliun" if isinstance(mcap, (int, float)) and mcap >= 1e12 else (f"Rp {mcap / 1e9:,.2f} Miliar" if isinstance(mcap, (int, float)) else "-")
            lines.append(f"- **Valuasi & Kapitalisasi:** PER: {pe_str} | PBV: {pb_str} | EPS: {eps_str} | Market Cap: {mcap_str} (Status: {v_data.get('valuation_status', 'FAIR')}).")

        if liquidity_tool and liquidity_tool.get("success"):
            l_data = liquidity_tool.get("data") or {}
            lines.append(f"- **Likuiditas & Fraksi BEI:** Fraksi Harga (Tick): Rp {l_data.get('tick_size', 0)} | Transaksi ADTV: Rp {l_data.get('turnover_value', 0):,.0f} (Kategori: {l_data.get('liquidity_category', 'LIQUID')}).")

        if stmt_tool and stmt_tool.get("success"):
            s_data = stmt_tool.get("data") or {}
            if s_data.get("status") == "DATA_GAP":
                lines.append(f"- **Laporan Keuangan & Neraca:** DATA_GAP (Laporan keuangan resmi untuk {effective_ticker} belum diimpor ke database lokal).")
            else:
                per = s_data.get("period", "")
                curr = s_data.get("currency", "IDR")
                c_sym = amount_units.get(s_data.get("unit") or curr, f"{s_data.get('unit')} {curr}")
                rv = s_data.get("reported_values", {})
                rev = rv.get("revenue") or rv.get("total_revenue")
                gp = rv.get("gross_profit")
                ni = rv.get("net_income") or rv.get("net_income_attributable")
                ast = rv.get("total_assets") or rv.get("assets")
                liab = rv.get("total_liabilities") or rv.get("liabilities")
                eq = rv.get("total_equity") or rv.get("equity")
                audit = s_data.get("audit_status", "UNAUDITED")
                is_bank = effective_ticker in ("BBCA", "BBRI", "BMRI", "BBNI", "BBTN", "BDMN", "BNGA", "BRIS")

                stmt_parts = [f"- **Laporan Keuangan Faktual ({per}, Denominasi {curr}, {audit}):**"]
                if rev is not None:
                    stmt_parts.append(f"  * Pendapatan (Revenue): {c_sym} {rev:,.0f}")
                if gp is not None and not is_bank:
                    stmt_parts.append(f"  * Laba Bruto (Gross Profit): {c_sym} {gp:,.0f}")
                if ni is not None:
                    stmt_parts.append(f"  * Laba Bersih (Net Income): {c_sym} {ni:,.0f}")
                if ast is not None and liab is not None and eq is not None:
                    diff = round(ast - (liab + eq), 2)
                    if diff == 0.0:
                        inv_status = "Seimbang (Delta = 0)"
                    elif is_bank and diff > 0:
                        inv_status = f"Seimbang (Dana Syirkah Temporer / DST: {c_sym} {diff:,.0f})"
                    else:
                        inv_status = f"Selisih Delta = {diff}"
                    stmt_parts.append(f"  * Persamaan Neraca: Aset {c_sym} {ast:,.0f} = Liabilitas {c_sym} {liab:,.0f} + Ekuitas {c_sym} {eq:,.0f} [{inv_status}]")
                lines.append("\n".join(stmt_parts))
                lines.append(f"  * Satuan sumber: {s_data.get('unit', 'tidak tersedia')}. Tanggal publikasi arsip: {s_data.get('published_at') or 'tidak tersedia'}; tanggal filing asli belum diverifikasi ulang.")

        if events_tool and events_tool.get("success"):
            e_data = events_tool.get("data") or {}
            items = e_data.get("events") or e_data.get("disclosures", []) if isinstance(e_data, dict) else (e_data if isinstance(e_data, list) else [])
            if items:
                lines.append(f"- **Keterbukaan Informasi & Katalis ({len(items)} pengumuman resmi):**")
                for it in items[:3]:
                    dt = it.get("published_at") or it.get("date") or it.get("observation_period", "")
                    title = it.get("summary") or it.get("title") or it.get("event", "")
                    lines.append(f"  * [{dt}] {title}")
            else:
                lines.append("- **Keterbukaan Informasi & Katalis:** Tidak ada catatan pada sumber yang diperiksa; ini bukan bukti bahwa tidak ada pengumuman baru di bursa.")

        for tool in executed_tools:
            data = tool.get("data") or {}
            if data.get("status") == "DATA_GAP":
                lines.append(f"- **{tool['name']}: DATA_GAP**. Nilai yang tidak tersedia tidak diganti dengan estimasi.")
        lines.append("- **Batasan:** Data teramati dan hasil hitung tool, bukan prediksi harga atau rekomendasi transaksi. Angka laporan mengikuti mata uang dan periode yang ditampilkan.")
        lines.append("\nApakah Anda ingin memeriksa aspek fundamental, rasio valuasi, atau pergerakan harga aset ini lebih detail?")
        return "\n".join(lines)
