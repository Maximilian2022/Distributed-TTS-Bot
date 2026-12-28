import os
import time
import aiohttp
import asyncio
import logging
import urllib.parse
from typing import Optional, Dict, Any, List, Set
from src.tts.base import BaseTTSClient, TTSError, TTSConnectionError, UnsupportedStyleError
from src.tts.node_pool import TTSNodePool, fetch_unsupported_style_ids, retry_on_unsupported_style

logger = logging.getLogger(__name__)

class VoicevoxTTSClient(BaseTTSClient):
    """
    VOICEVOX Engine (Docker REST API) を用いたローカル/分散音声合成クライアント
    - 単一ノード (base_url) およびマルチノードプール (node_pool) に対応
    - 出力形式: 24kHz, 16bit, Mono PCM WAV (Cloud TTSと完全互換)
    - /speakers から全キャラクター・全スタイル情報を動的取得
    """

    def __init__(
        self,
        base_url: str = "http://voicevox:50021",
        timeout_seconds: float = 10.0,
        node_pool: Optional[TTSNodePool] = None
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.node_pool = node_pool
        self._session: Optional[aiohttp.ClientSession] = None

    @property
    def name(self) -> str:
        return "voicevox"

    def is_available(self) -> bool:
        if self.node_pool:
            return len(self.node_pool.get_nodes()) > 0
        return bool(self.base_url)

    async def _get_session(self) -> aiohttp.ClientSession:
        try:
            curr_loop = asyncio.get_running_loop()
        except RuntimeError:
            curr_loop = None

        if (
            self._session is None
            or self._session.closed
            or (curr_loop is not None and getattr(self._session, "_loop", None) is not curr_loop)
        ):
            if self._session and not self._session.closed:
                try:
                    await self._session.close()
                except Exception:
                    pass
            timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    @staticmethod
    def _convert_pitch_to_scale(pitch_str: str) -> float:
        """Azure等のパーセント表記 (+10%, -5%) を VOICEVOX の pitchScale (-0.15 〜 0.15) に変換"""
        try:
            cleaned = pitch_str.replace("%", "").replace("+", "").strip()
            val = float(cleaned)
            # 10% -> 0.10, -5% -> -0.05 (上限下限 ±0.15)
            return max(-0.15, min(0.15, val / 100.0))
        except (ValueError, TypeError):
            return 0.0

    @staticmethod
    def _extract_style_id(voice_name: str) -> int:
        """voice_name (例: '3', 'vv_3') から style_id (int) を抽出"""
        try:
            if str(voice_name).startswith("vv_"):
                return int(str(voice_name).replace("vv_", ""))
            return int(voice_name)
        except (ValueError, TypeError):
            return 3  # デフォルト: ずんだもん (ノーマル)

    async def get_speakers(self) -> List[Dict[str, Any]]:
        """
        VOICEVOX Engine から全キャラクター・全スタイル情報を取得
        """
        base_url = self.node_pool.get_primary_url() if self.node_pool else self.base_url
        if not base_url:
            return []
        session = await self._get_session()
        url = f"{base_url}/speakers"
        try:
            async with session.get(url) as resp:
                if resp.status == 200:
                    return await resp.json()
                else:
                    err = await resp.text()
                    logger.error(f"VOICEVOX /speakers failed ({resp.status}): {err}")
                    return []
        except Exception as e:
            logger.warning(f"Failed to fetch VOICEVOX speakers from {url}: {e}")
            return []

    @staticmethod
    def calculate_synthesis_timeout(
        text_len: int,
        has_gpu: bool = True,
        base_timeout: float = 10.0
    ) -> float:
        """
        文字数とGPU/CPU構成に応じた動的な波形合成タイムアウト秒数を算出。
        """
        safe_len = max(1, int(text_len))
        dyn = 5.0 + safe_len * 0.18
        if not has_gpu:
            dyn *= 1.5
        return round(min(25.0, max(6.0, dyn, float(base_timeout or 6.0) * 0.6)), 2)

    def _resolve_query_target_url(self, guild_id: Optional[Any] = None, style_id: Optional[int] = None) -> Optional[str]:
        """全体プロソディ解析用の HTTP ノード URL (ギルド専用 -> GPU -> priority 順) を解決する。"""
        if self.node_pool:
            gid_str = str(guild_id) if guild_id is not None else None
            candidates = [
                n for n in getattr(self.node_pool, "nodes", [])
                if getattr(n, "is_available", False)
                and not getattr(n, "is_ws", False)
                and not getattr(n, "is_modal", False)
                and getattr(n, "url", "")
                and (style_id is None or not hasattr(n, "supports_style") or n.supports_style(style_id))
                and (
                    not getattr(n, "exclusive_guild_id", None)
                    or (gid_str is not None and str(getattr(n, "exclusive_guild_id")) == gid_str)
                )
            ]
            if not candidates:
                return None
            candidates.sort(
                key=lambda n: (
                    0 if (gid_str and str(getattr(n, "exclusive_guild_id", "") or "") == gid_str) else 1,
                    0 if getattr(n, "has_gpu", False) else 1,
                    getattr(n, "priority", 50),
                )
            )
            return candidates[0].url
        if self.is_available() and self.base_url:
            return self.base_url
        return None

    async def fetch_audio_query(
        self,
        text: str,
        voice_name: str,
        guild_id: Optional[Any] = None,
        timeout_seconds: float = 1.5,
    ) -> Optional[Dict[str, Any]]:
        """
        全文一括の /audio_query を HTTP ノードへ 1 回だけ発行して事前計算クエリ JSON を取得する。
        対応ノード不在時・失敗時は None を返し、呼び出し元の通常チャンク合成へ安全フォールバックする。
        """
        if not text:
            return None
        target_url = self._resolve_query_target_url(guild_id=guild_id, style_id=self._extract_style_id(voice_name))
        if not target_url:
            return None

        session = await self._get_session()
        style_id = self._extract_style_id(voice_name)
        encoded_text = urllib.parse.quote(text)
        query_url = f"{target_url}/audio_query?text={encoded_text}&speaker={style_id}"
        try:
            async with session.post(query_url, timeout=aiohttp.ClientTimeout(total=timeout_seconds)) as q_resp:
                if q_resp.status != 200:
                    return None
                return await q_resp.json()
        except Exception:
            return None

    async def fetch_audio_query_from_kana(
        self,
        kana: str,
        voice_name: str,
        guild_id: Optional[Any] = None,
        timeout_seconds: float = 1.5,
    ) -> Optional[Dict[str, Any]]:
        """
        AquesTalk 風カナ文字列から /accent_phrases?is_kana=true を 1 回だけ呼び出し、
        標準 AudioQuery 互換辞書を組み立てて返す。
        """
        if not kana:
            return None
        target_url = self._resolve_query_target_url(guild_id=guild_id, style_id=self._extract_style_id(voice_name))
        if not target_url:
            return None

        session = await self._get_session()
        style_id = self._extract_style_id(voice_name)
        encoded_kana = urllib.parse.quote(kana)
        ap_url = f"{target_url}/accent_phrases?text={encoded_kana}&speaker={style_id}&is_kana=true"
        try:
            async with session.post(ap_url, timeout=aiohttp.ClientTimeout(total=timeout_seconds)) as resp:
                if resp.status != 200:
                    return None
                aps = await resp.json()
                if not isinstance(aps, list) or not aps:
                    return None
                return {
                    "accent_phrases": aps,
                    "speedScale": 1.0,
                    "pitchScale": 0.0,
                    "intonationScale": 1.0,
                    "volumeScale": 1.0,
                    "prePhonemeLength": 0.1,
                    "postPhonemeLength": 0.1,
                    "pauseLength": None,
                    "pauseLengthScale": 1.0,
                    "outputSamplingRate": 24000,
                    "outputStereo": False,
                    "kana": kana,
                }
        except Exception:
            return None

    @retry_on_unsupported_style
    async def synthesize(
        self,
        text: str,
        voice_name: str,
        pitch: str = "0%",
        speed: float = 1.0,
        is_longest_chunk: bool = False,
        prefer_earliest_finish: bool = False,
        avoid_nodes: Optional[Set[str]] = None,
        guild_id: Optional[Any] = None,
        precomputed_query: Optional[Dict[str, Any]] = None,
        pre_phoneme_length: Optional[float] = None,
        post_phoneme_length: Optional[float] = None,
    ) -> bytes:
        """
        指定されたテキストとスタイルIDでVOICEVOX音声合成を実行
        ノードプールが設定されている場合は利用可能なノードを自動選択して分散実行
        """
        t0 = time.time()
        preview_text = text[:30] + ("..." if len(text) > 30 else "")
        if self.node_pool:
            lease = await self.node_pool.acquire_node(
                timeout=self.timeout_seconds,
                text_len=len(text),
                is_longest_chunk=is_longest_chunk,
                guild_id=guild_id,
                prefer_earliest_finish=prefer_earliest_finish,
                avoid_nodes=avoid_nodes,
                style_id=self._extract_style_id(voice_name)
            )
            if not lease:
                raise TTSConnectionError("No available VOICEVOX node in pool (all busy or offline)")
            async with lease as node:
                node_has_gpu = bool(getattr(node, "has_gpu", False))
                dyn_timeout = self.calculate_synthesis_timeout(len(text), has_gpu=node_has_gpu, base_timeout=self.timeout_seconds)
                env_ext = os.getenv("EXTERNAL_WORKER_TIMEOUT_SECONDS")
                worker_timeout = float(env_ext) if (node.is_external and env_ext) else dyn_timeout
                if getattr(node, "is_ws", False) or getattr(node, "is_modal", False):
                    res = await node.synthesize(
                        engine="voicevox",
                        text=text,
                        voice_name=voice_name,
                        pitch=pitch,
                        speed=speed,
                        timeout_seconds=worker_timeout,
                        query_data=precomputed_query,
                        pre_phoneme_length=pre_phoneme_length,
                        post_phoneme_length=post_phoneme_length,
                    )
                else:
                    res = await self._synthesize_on_node(
                        node.url,
                        text,
                        voice_name,
                        pitch,
                        speed,
                        timeout_seconds=worker_timeout,
                        has_gpu=node_has_gpu,
                        precomputed_query=precomputed_query,
                        pre_phoneme_length=pre_phoneme_length,
                        post_phoneme_length=post_phoneme_length,
                    )
                latency_ms = (time.time() - t0) * 1000.0
                self.last_worker_label = node.summary_label
                logger.info(
                    f"🎙️ [VOICEVOX] 音声合成完了 ({latency_ms:.0f}ms): worker={node.summary_label} | text='{preview_text}'"
                )
                return res
        else:
            dyn_timeout = self.calculate_synthesis_timeout(len(text), has_gpu=False, base_timeout=self.timeout_seconds)
            res = await self._synthesize_on_node(
                self.base_url,
                text,
                voice_name,
                pitch,
                speed,
                timeout_seconds=dyn_timeout,
                has_gpu=False,
                precomputed_query=precomputed_query,
                pre_phoneme_length=pre_phoneme_length,
                post_phoneme_length=post_phoneme_length,
            )
            latency_ms = (time.time() - t0) * 1000.0
            self.last_worker_label = "local_master (CPU)"
            logger.info(
                f"🎙️ [VOICEVOX] 音声合成完了 ({latency_ms:.0f}ms): worker='local_master' (Masterローカル) | text='{preview_text}'"
            )
            return res

    @staticmethod
    async def _raise_if_unsupported_style(session: aiohttp.ClientSession, target_url: str, style_id: int) -> None:
        """合成失敗の原因が「このエンジンに無いスタイル」なら、故障と区別して通知する"""
        style_ids = await fetch_unsupported_style_ids(session, target_url, style_id)
        if style_ids is not None:
            raise UnsupportedStyleError(f"VOICEVOX ({target_url}) はスタイル {style_id} を持っていません。", style_ids)

    async def _synthesize_on_node(
        self,
        target_url: str,
        text: str,
        voice_name: str,
        pitch: str = "0%",
        speed: float = 1.0,
        timeout_seconds: Optional[float] = None,
        has_gpu: bool = True,
        precomputed_query: Optional[Dict[str, Any]] = None,
        pre_phoneme_length: Optional[float] = None,
        post_phoneme_length: Optional[float] = None,
    ) -> bytes:
        session = await self._get_session()
        style_id = self._extract_style_id(voice_name)
        encoded_text = urllib.parse.quote(text)
        eff_timeout = timeout_seconds if timeout_seconds is not None else self.calculate_synthesis_timeout(
            len(text), has_gpu=has_gpu, base_timeout=self.timeout_seconds
        )
        # audio_query は軽量なため 3.0s で迅速にハング検知、synthesis は文字数・GPU有無に応じた動的タイムアウト
        query_timeout_sec = min(3.0, eff_timeout) if eff_timeout > 0 else 3.0
        query_timeout = aiohttp.ClientTimeout(total=query_timeout_sec)
        synth_timeout = aiohttp.ClientTimeout(total=eff_timeout)

        # 1. 音声合成用クエリの作成 (事前計算済みクエリがあれば /audio_query をスキップ)
        if isinstance(precomputed_query, dict) and precomputed_query.get("accent_phrases"):
            query_data = dict(precomputed_query)
        else:
            query_url = f"{target_url}/audio_query?text={encoded_text}&speaker={style_id}"
            try:
                async with session.post(query_url, timeout=query_timeout) as q_resp:
                    if q_resp.status != 200:
                        err_msg = await q_resp.text()
                        await self._raise_if_unsupported_style(session, target_url, style_id)
                        logger.error(f"VOICEVOX audio_query failed on {target_url} ({q_resp.status}): {err_msg}")
                        raise TTSError(f"VOICEVOX audio_query HTTP {q_resp.status}: {err_msg}")
                    query_data = await q_resp.json()
            except asyncio.TimeoutError:
                raise TTSConnectionError(f"VOICEVOX audio_query timed out on {target_url} after {query_timeout_sec}s")
            except aiohttp.ClientError as e:
                raise TTSConnectionError(f"VOICEVOX network error during audio_query on {target_url}: {e}")

        # 2. パラメータ調整
        pitch_scale = self._convert_pitch_to_scale(pitch)
        speaking_rate = max(0.5, min(2.0, float(speed)))
        query_data["speedScale"] = speaking_rate
        query_data["pitchScale"] = pitch_scale
        # 出力サンプリングレートを24000Hzに明示
        query_data["outputSamplingRate"] = 24000
        if pre_phoneme_length is not None:
            query_data["prePhonemeLength"] = float(pre_phoneme_length)
        if post_phoneme_length is not None:
            query_data["postPhonemeLength"] = float(post_phoneme_length)

        # 3. 音声波形合成
        synthesis_url = f"{target_url}/synthesis?speaker={style_id}"
        headers = {"Content-Type": "application/json"}
        try:
            async with session.post(synthesis_url, json=query_data, headers=headers, timeout=synth_timeout) as s_resp:
                if s_resp.status == 200:
                    return await s_resp.read()
                else:
                    err_msg = await s_resp.text()
                    await self._raise_if_unsupported_style(session, target_url, style_id)
                    logger.error(f"VOICEVOX synthesis failed on {target_url} ({s_resp.status}): {err_msg}")
                    raise TTSError(f"VOICEVOX synthesis HTTP {s_resp.status}: {err_msg}")
        except asyncio.TimeoutError:
            raise TTSConnectionError(f"VOICEVOX synthesis timed out on {target_url} after {eff_timeout}s")
        except aiohttp.ClientError as e:
            raise TTSConnectionError(f"VOICEVOX network error during synthesis on {target_url}: {e}")

