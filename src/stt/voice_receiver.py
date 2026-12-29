import array
import asyncio
import logging
import math
import struct
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import discord
from discord.opus import Decoder as OpusDecoder
import nacl.secret

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:
    AESGCM = None

try:
    import davey
except ImportError:
    davey = None

from src.stt.hayamimi_client import HayamimiSession
from src.stt.dispatcher import SpeechDispatcher

logger = logging.getLogger(__name__)


def _calc_pcm_rms_fast(pcm: bytes) -> float:
    """16-bit PCM フレームの概算 RMS 音量を4サンプル間引きで高速算出 (UDPスレッド負荷75%削減)"""
    aligned = len(pcm) & ~1
    if aligned < 2:
        return 0.0
    samples = array.array("h")
    samples.frombytes(memoryview(pcm)[:aligned])
    sub = samples[::4] if len(samples) >= 8 else samples
    if not sub:
        return 0.0
    return math.sqrt(sum(s * s for s in sub) / len(sub))


class VoiceStreamReceiver:
    """
    Discord VC から音声パケットを受信し、SSRCごとに完全独立デコード・独立ストリーミングして
    早耳 Live (Hayamimi) セッションへ送信する統制マネージャー
    """

    def __init__(
        self,
        voice_client: discord.VoiceClient,
        dispatcher: SpeechDispatcher,
        gateway_url: str,
        model: str = "reazon",
        trans_langs: str = "",
        gemini_key: str = "",
        token: str = "",
        target_user_ids: Optional[Set[int]] = None,  # None または空なら All (全員)
        max_speakers: int = 8,
        hayamimi_enabled: bool = True,
        pcm_tap_callback: Optional[Callable[[int, int, bytes, float, int], None]] = None,
    ):
        self.vc = voice_client
        self.dispatcher = dispatcher
        self.gateway_url = gateway_url
        self.model = model
        self.trans_langs = trans_langs
        self.gemini_key = gemini_key
        self.token = token
        self.target_user_ids: Set[int] = target_user_ids if target_user_ids is not None else set()
        self.max_speakers = max(1, min(16, max_speakers))
        self.hayamimi_enabled = bool(hayamimi_enabled)
        self.pcm_tap_callback = pcm_tap_callback

        # SSRC -> user_id, user_name の対応テーブル
        self._ssrc_to_user: Dict[int, int] = {}
        # op=5 または DAVE 復号で話者が真に確定した SSRC -> user_id (ボイスクローン収集用)
        self._verified_ssrc_to_user: Dict[int, int] = {}
        self._user_to_name: Dict[int, str] = {}

        # ssrc -> HayamimiSession (SSRCごとに独立セッションを保持して音声混在・VAD誤爆を100%防止)
        self._sessions: Dict[int, HayamimiSession] = {}
        # ssrc -> OpusDecoder (SSRCごとに独立デコーダーを保持してストリーム破損を防止)
        self._decoders: Dict[int, OpusDecoder] = {}

        # SSRCごとの直近音声受信時刻 & 無音送出管理
        self._last_recv_time: Dict[int, float] = {}
        self._silence_injected: Dict[int, bool] = {}

        # セッション接続中のパケット保留キュー & 接続中ロック
        self._pending_pcm: Dict[int, List[bytes]] = {}
        self._connecting_ssrcs: Set[int] = set()

        # デバッグ・運用ログ用トレーサビリティ統計
        self._rtp_recv_count = 0
        self._ssrc_pkt_counts: Dict[int, int] = {}
        self._last_stat_log_time = 0.0
        self._dave_err_logged: Set[str] = set()
        self._pushed_frame_counts: Dict[int, int] = {}
        self._last_push_log_time: Dict[int, float] = {}
        self._decoded_frame_count = 0
        self._decode_err_count = 0
        self._transport_err_count = 0
        self._dave_err_count = 0

        self._is_running = False
        self._lock = asyncio.Lock()
        self._silence_task: Optional[asyncio.Task] = None
        self._cached_cipher_key: Optional[Tuple[str, bytes]] = None
        self._cached_cipher_obj: Any = None

        # Discord Voice WebSocket フックの保持
        self._orig_hook: Optional[Callable] = None
        self._hooked_ws_obj: Any = None
        self._last_deaf_heal_time: float = 0.0

    async def start(self) -> bool:
        """音声受信および早耳ストリーミングを開始"""
        if self._is_running:
            return True

        if not self.vc or not self.vc.is_connected():
            logger.error("❌ VoiceClient is not connected.")
            return False

        state = getattr(self.vc, "_connection", None)

        # Voice WebSocket フックの登録 (SSRC -> user_id マッピング取得用)
        self._install_ws_hook()

        # VoiceConnectionState の SocketReader にパケットリスナーを登録
        if state and hasattr(state, "add_socket_listener"):
            state.add_socket_listener(self._on_rtp_packet)
        else:
            logger.error("❌ VoiceConnectionState does not support add_socket_listener.")
            return False

        self._is_running = True

        # 発話終了時の無音パディング自動送出ループを起動
        self._silence_task = asyncio.create_task(
            self._silence_watchdog_loop(),
            name=f"stt_silence_watchdog_{self.vc.guild.id}"
        )

        # Discord Voice サーバーへの全二重受信用パイプ開放 (Speaking & 無音パケット送出)
        asyncio.create_task(
            self._prime_audio_pipe(),
            name=f"stt_prime_pipe_{self.vc.guild.id}"
        )

        logger.info(f"🎙️ [VoiceStreamReceiver] Started listening on VC for guild {self.vc.guild.id}")
        return True

    async def _prime_audio_pipe(self) -> None:
        """Discord Voice サーバーへ Speaking と無音パケットを送信して NAT パイプ・受信用ルーティングを開放"""
        try:
            logger.info(f"📡 [VoiceStreamReceiver] Priming full-duplex voice pipe to Discord server for guild {self.vc.guild.id}...")
            ws = getattr(self.vc, "ws", None)
            if ws and hasattr(ws, "speak"):
                import discord
                try:
                    await ws.speak(discord.SpeakingState.voice)
                except Exception as ws_ex:
                    logger.debug(f"ws.speak voice error: {ws_ex}")

            # 無音パケット (Opus silence: 0xf8, 0xff, 0xfe) を 5 フレーム送信
            for _ in range(5):
                if hasattr(self.vc, "send_audio_packet"):
                    try:
                        self.vc.send_audio_packet(b"\xf8\xff\xfe", encode=False)
                    except Exception as pkt_ex:
                        logger.debug(f"send_audio_packet error: {pkt_ex}")
                await asyncio.sleep(0.02)

            if ws and hasattr(ws, "speak"):
                import discord
                try:
                    await ws.speak(discord.SpeakingState.none)
                except Exception as ws_ex:
                    logger.debug(f"ws.speak none error: {ws_ex}")
            logger.info("✅ [VoiceStreamReceiver] Voice pipe primed successfully.")
        except Exception as e:
            logger.warning(f"⚠️ [VoiceStreamReceiver] Failed to prime voice pipe: {e}")

    def set_pcm_tap_callback(self, callback: Optional[Callable[[int, int, bytes, float, int], None]]) -> None:
        """稼働中の STT レシーバーへ確定 SSRC 音声タップを動的に着脱する"""
        self.pcm_tap_callback = callback

    def _evict_ssrc(self, ssrc: int) -> None:
        """指定 SSRC のマッピング・デコーダー・保留バッファ・セッションを即時破棄する"""
        self._ssrc_to_user.pop(ssrc, None)
        self._verified_ssrc_to_user.pop(ssrc, None)
        self._decoders.pop(ssrc, None)
        self._last_recv_time.pop(ssrc, None)
        self._silence_injected.pop(ssrc, None)
        self._pending_pcm.pop(ssrc, None)
        self._connecting_ssrcs.discard(ssrc)
        self._ssrc_pkt_counts.pop(ssrc, None)
        self._pushed_frame_counts.pop(ssrc, None)
        self._last_push_log_time.pop(ssrc, None)
        dead_sess = self._sessions.pop(ssrc, None)
        if dead_sess:
            try:
                asyncio.create_task(dead_sess.close())
            except RuntimeError:
                pass

    def _install_ws_hook(self) -> None:
        """Discord Voice WebSocket から Opcode 5 (SPEAKING) や Opcode 12 (CLIENT_CONNECT) を購読"""
        state = getattr(self.vc, "_connection", None)
        if not state:
            return
        ws = getattr(state, "ws", None)
        if not ws:
            return

        # 既存のフックチェーンの再帰ループを絶対に防止するため、ws自身に元のhookを保持
        orig = getattr(ws, "_orig_ws_hook", None)
        if orig is None:
            orig = getattr(ws, "_hook", None)
            setattr(ws, "_orig_ws_hook", orig)
        self._orig_hook = orig

        async def _hook_wrapper(socket, msg):
            try:
                op = msg.get("op")
                data = msg.get("d", {})
                if op != 6:
                    logger.info(f"📡 [VoiceWS] Opcode {op} received: {data}")

                if isinstance(data, dict):
                    # op=13 (CLIENT_DISCONNECT): 退室ユーザーの SSRC マッピング等を即時完全破棄 (SSRC 再利用混入防止)
                    if op == 13 and data.get("user_id"):
                        disc_uid = int(data["user_id"])
                        stale_ssrcs = [
                            s for s, uid in list(self._ssrc_to_user.items()) if uid == disc_uid
                        ] + [
                            s for s, uid in list(self._verified_ssrc_to_user.items()) if uid == disc_uid
                        ]
                        for stale_s in set(stale_ssrcs):
                            self._evict_ssrc(stale_s)
                        self._user_to_name.pop(disc_uid, None)
                        logger.info(
                            f"🧹 [VoiceReceiver] op=13 cleared {len(set(stale_ssrcs))} SSRC mapping(s) for disconnected user {disc_uid}"
                        )
                    ssrc = data.get("ssrc") or data.get("audio_ssrc")
                    u_id_raw = data.get("user_id")
                    if ssrc and u_id_raw and op != 13:
                        u_id = int(u_id_raw)
                        self._ssrc_to_user[ssrc] = u_id
                        if op == 5:
                            self._verified_ssrc_to_user[ssrc] = u_id
                        member = self.vc.guild.get_member(u_id) if self.vc and self.vc.guild else None
                        display_name = member.display_name if member else f"User_{u_id}"
                        self._user_to_name[u_id] = display_name
                        logger.info(f"🎙️ [VoiceReceiver] SSRC {ssrc} mapped to User {u_id} ({display_name}) via WS op={op}")

                        # ターゲット指定あり＆ターゲット外ユーザーと判明した場合、誤作成セッションを即時停止・破棄
                        if self.target_user_ids and u_id not in self.target_user_ids:
                            self._pending_pcm.pop(ssrc, None)
                            self._connecting_ssrcs.discard(ssrc)
                            self._decoders.pop(ssrc, None)
                            wrong_sess = self._sessions.pop(ssrc, None)
                            if wrong_sess:
                                logger.info(
                                    f"🚫 [VoiceReceiver] Closing non-target session for SSRC {ssrc} ({display_name}, uid={u_id})"
                                )
                                asyncio.create_task(wrong_sess.close())
                        else:
                            # 既存セッションの表示名・IDを即時昇格
                            sess = self._sessions.get(ssrc)
                            if sess:
                                sess.user_id = u_id
                                sess.user_name = display_name
            except Exception as ex:
                logger.warning(f"Error in voice ws hook: {ex}")

            try:
                if self._orig_hook and self._orig_hook != _hook_wrapper:
                    await self._orig_hook(socket, msg)
            except Exception as ex:
                logger.debug(f"Error calling original ws hook: {ex}")

        ws._hook = _hook_wrapper
        self._hooked_ws_obj = ws

    def _decrypt_transport_rtp(self, data: bytes) -> Optional[bytes]:
        """Discord Voice Transport 暗号化 (AEAD XChaCha20 / AES256-GCM / XSalsa20) を復号してペイロードを抽出"""
        b0 = data[0]
        cc = b0 & 0x0F
        has_pad = bool(b0 & 0x20)
        has_ext = bool(b0 & 0x10)
        base_hdr = 12 + 4 * cc

        if len(data) <= base_hdr:
            return None

        # 平文ヘッダ長 (非rtpsize / テストモック用)
        if has_ext:
            if len(data) < base_hdr + 4:
                return None
            ext_len_words = struct.unpack_from(">H", data, base_hdr + 2)[0]
            header_len_plain = base_hdr + 4 + ext_len_words * 4
        else:
            ext_len_words = 0
            header_len_plain = base_hdr

        state = getattr(self.vc, "_connection", None)
        mode = getattr(state, "mode", None) if state else None
        secret_key = getattr(state, "secret_key", None) if state else None

        # テストモックや暗号なし状態の場合は従来の平文オフセットにフォールバック
        if not isinstance(mode, str) or not isinstance(secret_key, (bytes, bytearray, list, tuple)):
            if len(data) <= header_len_plain:
                return None
            return data[header_len_plain:]

        key_bytes = bytes(secret_key)
        if len(key_bytes) != 32:
            return None

        try:
            # 暗号器インスタンスを (mode, key_bytes) でキャッシュして毎秒数百パケットの生成コストを排除
            cipher = self._cached_cipher_obj
            if self._cached_cipher_key != (mode, key_bytes) or cipher is None:
                if mode == "aead_xchacha20_poly1305_rtpsize":
                    cipher = nacl.secret.Aead(key_bytes)
                elif mode == "aead_aes256_gcm_rtpsize":
                    if AESGCM is None:
                        raise RuntimeError("cryptography AESGCM is not installed")
                    cipher = AESGCM(key_bytes)
                elif mode in ("xsalsa20_poly1305_lite", "xsalsa20_poly1305_suffix", "xsalsa20_poly1305"):
                    cipher = nacl.secret.SecretBox(key_bytes)
                else:
                    cipher = None
                self._cached_cipher_key = (mode, key_bytes)
                self._cached_cipher_obj = cipher

            plain: bytes
            if mode in ("aead_xchacha20_poly1305_rtpsize", "aead_aes256_gcm_rtpsize"):
                # rtpsize モード: 拡張ヘッダの先頭4バイトまでが AAD、拡張ボディは暗号化ペイロードに含まれる
                aad_len = base_hdr + (4 if has_ext else 0)
                if len(data) <= aad_len + 4:
                    return None
                aad = data[:aad_len]
                ciphertext = data[aad_len:-4]
                nonce_tail = data[-4:]

                if mode == "aead_xchacha20_poly1305_rtpsize":
                    nonce = nonce_tail + (b"\x00" * 20)
                    plain = cipher.decrypt(ciphertext, aad, nonce)
                else:
                    nonce = nonce_tail + (b"\x00" * 8)
                    plain = cipher.decrypt(nonce, ciphertext, aad)

                if has_ext and ext_len_words > 0:
                    ext_bytes = ext_len_words * 4
                    if len(plain) <= ext_bytes:
                        return None
                    plain = plain[ext_bytes:]
            elif mode == "xsalsa20_poly1305_lite":
                if len(data) <= header_len_plain + 4:
                    return None
                nonce = data[-4:] + (b"\x00" * 20)
                plain = cipher.decrypt(data[header_len_plain:-4], nonce)
            elif mode == "xsalsa20_poly1305_suffix":
                if len(data) <= header_len_plain + 24:
                    return None
                nonce = data[-24:]
                plain = cipher.decrypt(data[header_len_plain:-24], nonce)
            elif mode == "xsalsa20_poly1305":
                if len(data) <= header_len_plain:
                    return None
                nonce = data[:12] + (b"\x00" * 12)
                plain = cipher.decrypt(data[header_len_plain:], nonce)
            else:
                if len(data) <= header_len_plain:
                    return None
                return data[header_len_plain:]

            # RFC 3550 RTP Padding 除去
            if has_pad and plain:
                pad_len = plain[-1]
                if 0 < pad_len <= len(plain):
                    plain = plain[:-pad_len]

            return plain
        except Exception as ex:
            self._transport_err_count += 1
            if self._transport_err_count == 1 or self._transport_err_count % 50 == 0:
                logger.warning(
                    f"⚠️ [Transport] RTP decrypt error (mode={mode}, count={self._transport_err_count}): {ex}"
                )
            return None

    def _on_rtp_packet(self, data: bytes) -> None:
        """UDP SocketReader から届いた RTP パケットを同期処理 (Transport復号 + DAVE復号 + SSRC独立 Opus デコード)"""
        if not self._is_running or len(data) < 16:
            return

        self._rtp_recv_count += 1
        now = time.time()

        # 初回または30秒に1回、届いているパケット総数と復号・デコード成否を集約出力
        if self._last_stat_log_time == 0.0 or (now - self._last_stat_log_time >= 30.0):
            is_first_stat = (self._last_stat_log_time == 0.0)
            self._last_stat_log_time = now
            state = getattr(self.vc, "_connection", None)
            mode = getattr(state, "mode", None) if state else None
            mode_str = mode if isinstance(mode, str) else "unknown"
            log_fn = logger.info if is_first_stat else logger.debug
            log_fn(
                f"📊 [RTP Stats] Recv {self._rtp_recv_count} UDP pkts | "
                f"Decoded={self._decoded_frame_count} DecErr={self._decode_err_count} "
                f"TransErr={self._transport_err_count} DaveErr={self._dave_err_count} | "
                f"Mode={mode_str} | SSRC={dict(self._ssrc_pkt_counts)} | Targets={list(self.target_user_ids)}"
            )

        try:
            # 1. RTP ヘッダー解析 & RTCP/無効パケット除外
            b0 = data[0]
            if (b0 >> 6) != 2:
                return

            pt = data[1] & 0x7F
            if 200 <= (data[1] & 0xFF) <= 204 or pt != 120:
                return

            ssrc = struct.unpack_from(">I", data, 8)[0]
            self._ssrc_pkt_counts[ssrc] = self._ssrc_pkt_counts.get(ssrc, 0) + 1

            if ssrc == getattr(self.vc, "ssrc", None):
                return

            # 2. ターゲット話者フィルタリング (SSRCが特定話者と判明している場合)
            user_id = self._ssrc_to_user.get(ssrc)
            if self.target_user_ids and user_id and user_id not in self.target_user_ids:
                return

            # 3. Discord Voice Transport Layer 復号
            payload = self._decrypt_transport_rtp(data)
            if not payload:
                return

            # 4. DAVE E2EE 復号 (Passthrough または MLS グループ鍵復号)
            state = getattr(self.vc, "_connection", None)
            dave = getattr(state, "dave_session", None) if state else None
            is_dave_active = bool(
                dave and getattr(dave, "ready", False) and getattr(dave, "protocol_version", 0) > 0 and hasattr(dave, "decrypt")
            )
            media_type_audio = getattr(davey, "MediaType", None).audio if (davey and hasattr(davey, "MediaType")) else 0

            opus_data: Optional[bytes] = None
            if is_dave_active:
                if user_id:
                    try:
                        opus_data = dave.decrypt(user_id, media_type_audio, payload)
                    except Exception as ex:
                        self._dave_err_count += 1
                        if self._dave_err_count == 1 or self._dave_err_count % 50 == 0:
                            logger.warning(
                                f"⚠️ [DAVE] Decrypt error on SSRC {ssrc} (uid={user_id}, count={self._dave_err_count}): {ex}"
                            )
                        return
                elif len(self.target_user_ids) == 1:
                    target_id = next(iter(self.target_user_ids))
                    try:
                        decrypted = dave.decrypt(target_id, media_type_audio, payload)
                        opus_data = decrypted
                        # 真に DAVE 暗号化されたパケットが target_id の鍵で復号された場合のみ確定マッピング
                        if decrypted != payload:
                            self._ssrc_to_user[ssrc] = target_id
                            self._verified_ssrc_to_user[ssrc] = target_id
                            user_id = target_id
                            member = self.vc.guild.get_member(target_id) if self.vc and self.vc.guild else None
                            if member:
                                self._user_to_name[target_id] = member.display_name
                    except Exception as ex:
                        self._dave_err_count += 1
                        if self._dave_err_count == 1 or self._dave_err_count % 50 == 0:
                            logger.info(
                                f"⚠️ [DAVE] Decrypt error on SSRC {ssrc} (target={target_id}, count={self._dave_err_count}): {ex}"
                            )
                        return
                else:
                    uids = getattr(dave, "get_user_ids", lambda: [])()
                    me_id = getattr(self.vc.guild.me, "id", None) if self.vc and self.vc.guild else None
                    bot_uid = getattr(self.vc, "user_id", None)
                    cand = [u for u in uids if u != bot_uid and u != me_id]
                    if self.target_user_ids:
                        # ターゲット候補を優先順にして試す
                        cand = sorted(cand, key=lambda u: 0 if u in self.target_user_ids else 1)

                    if cand:
                        last_ex: Optional[Exception] = None
                        for u in cand:
                            try:
                                decrypted = dave.decrypt(u, media_type_audio, payload)
                                opus_data = decrypted
                                if decrypted != payload:
                                    # DAVE 復号に真に成功した話者へ確定マッピング
                                    self._ssrc_to_user[ssrc] = u
                                    self._verified_ssrc_to_user[ssrc] = u
                                    user_id = u
                                    member = self.vc.guild.get_member(u) if self.vc and self.vc.guild else None
                                    if member:
                                        self._user_to_name[u] = member.display_name
                                    if self.target_user_ids and u not in self.target_user_ids:
                                        return
                                break
                            except Exception as ex:
                                last_ex = ex
                        if opus_data is None:
                            self._dave_err_count += 1
                            if self._dave_err_count == 1 or self._dave_err_count % 50 == 0:
                                logger.warning(
                                    f"⚠️ [DAVE] Decrypt failed for all candidates on SSRC {ssrc} (count={self._dave_err_count}): {last_ex}"
                                )
                            return
                    else:
                        opus_data = payload
            else:
                opus_data = payload

            if not opus_data:
                return

            # 5. Opus デコード (SSRC ごとに完全独立したデコーダーを使用 & 破損時自己修復)
            decoder = self._decoders.get(ssrc)
            if not decoder:
                decoder = OpusDecoder()
                self._decoders[ssrc] = decoder

            try:
                pcm = decoder.decode(opus_data)
            except Exception as dec_err:
                # デコーダーの予測状態が壊れた場合は即座に再生成して自己修復
                self._decoders[ssrc] = OpusDecoder()
                self._decode_err_count += 1
                if self._decode_err_count == 1 or self._decode_err_count % 50 == 0:
                    logger.warning(
                        f"❌ [VoiceReceiver] Opus decode error on SSRC {ssrc} (count={self._decode_err_count}): {dec_err} (decoder reset)"
                    )
                return

            if not pcm:
                return

            self._decoded_frame_count += 1
            self._last_recv_time[ssrc] = now

            # 確定 SSRC のみ軽量音声タップへ非ブロッキング送出 (ボイスクローン収集用)
            tap_cb = self.pcm_tap_callback
            if tap_cb is not None:
                verified_uid = self._verified_ssrc_to_user.get(ssrc)
                if verified_uid:
                    other_active = sum(
                        1 for s, t in self._last_recv_time.items()
                        if s != ssrc and (now - t) <= 0.25
                    )
                    try:
                        tap_cb(verified_uid, ssrc, pcm, now, other_active)
                    except Exception as tap_err:
                        logger.debug(f"pcm_tap_callback error: {tap_err}")

            # 軽量収集モード (Hayamimi STT 非稼働) の場合はここで終了
            if not self.hayamimi_enabled:
                return

            # 5. SSRC 専用の早耳 Live セッションへの送信 (音声混在を物理的に遮断)
            session = self._sessions.get(ssrc) or (self._sessions.get(user_id) if user_id else None)
            if session and session.is_connected:
                session.push_audio(pcm)
                self._last_recv_time[ssrc] = now
                self._silence_injected[ssrc] = False

                p_cnt = self._pushed_frame_counts.get(ssrc, 0) + 1
                self._pushed_frame_counts[ssrc] = p_cnt
                last_push_log = self._last_push_log_time.get(ssrc, 0.0)

                # ログ出力候補タイミングのみ RMS を計算 (UDP スレッドでの毎秒数百回の Python ループを排除)
                if now - last_push_log >= 5.0 or p_cnt == 1:
                    rms = _calc_pcm_rms_fast(pcm)
                    is_voice = rms >= 100.0
                    if now - last_push_log >= 15.0 or p_cnt == 1 or is_voice:
                        self._last_push_log_time[ssrc] = now
                        level_tag = "🗣️ Voice" if is_voice else "🔈 Low/Noise"
                        log_fn = logger.info if p_cnt == 1 else logger.debug
                        log_fn(
                            f"🎙️ [VoiceReceiver] Stream -> Hayamimi: {session.user_name} (SSRC: {ssrc}) "
                            f"| {level_tag} RMS={rms:.1f} | Frame #{p_cnt} ({p_cnt*20}ms sent)"
                        )
            else:
                buf = self._pending_pcm.setdefault(ssrc, [])
                if len(buf) < 150:
                    buf.append(pcm)
                if ssrc not in self._connecting_ssrcs:
                    self._connecting_ssrcs.add(ssrc)
                    rms = _calc_pcm_rms_fast(pcm)
                    logger.info(f"⏳ [VoiceReceiver] Connecting session for SSRC {ssrc}, buffering frame #{len(buf)} (RMS={rms:.1f})")
                    asyncio.run_coroutine_threadsafe(
                        self._get_or_create_ssrc_session(ssrc, user_id),
                        self.vc.loop
                    )

        except Exception as e:
            logger.debug(f"Error handling RTP packet: {e}")

    async def _silence_watchdog_loop(self) -> None:
        """
        発話終了検知ウォッチドッグ:
        SSRC ごとにパケットが途切れた際 (最後の音声から 120ms 経過)、
        早耳 Live の Silero VAD (無音 350ms で発話確定) に確実に確定させるため、
        無音フレーム (500ms 分 = 25 フレーム) を自動送出する。
        """
        silence_chunk = b"\x00" * 3840  # 20ms = 3840 bytes (48kHz Stereo 16-bit)
        last_heartbeat_time = 0.0
        last_ws_check_time = 0.0
        try:
            while self._is_running:
                await asyncio.sleep(0.04)
                now = time.time()

                # 2秒に1回、Voice WebSocket 再接続後のフック剥がれおよび self_deaf 戻りを自己修復
                if now - last_ws_check_time >= 2.0:
                    last_ws_check_time = now
                    state = getattr(self.vc, "_connection", None)
                    ws = getattr(state, "ws", None) if state else None
                    if ws is not None and ws is not self._hooked_ws_obj:
                        logger.info(f"🔄 [VoiceReceiver] Detected new Discord Voice WS instance in guild {self.vc.guild.id}; re-installing hook & priming pipe...")
                        self._install_ws_hook()
                        asyncio.create_task(self._prime_audio_pipe(), name=f"stt_reprime_{self.vc.guild.id}")
                    guild = getattr(self.vc, "guild", None)
                    me = getattr(guild, "me", None) if guild else None
                    if (
                        me
                        and getattr(me, "voice", None)
                        and getattr(me.voice, "self_deaf", False)
                        and getattr(self.vc, "channel", None)
                        and (now - self._last_deaf_heal_time) >= 15.0
                    ):
                        self._last_deaf_heal_time = now
                        try:
                            await guild.change_voice_state(channel=self.vc.channel, self_mute=False, self_deaf=False)
                            logger.info(f"🔊 [VoiceReceiver] Auto-cleared self_deaf after reconnect in guild {guild.id}")
                        except Exception as deaf_ex:
                            logger.debug(f"Auto self_deaf heal skipped: {deaf_ex}")

                # 60秒に1回、VC受信状況・VC参加者・セッション状態をデバッグ出力
                if now - last_heartbeat_time >= 60.0:
                    last_heartbeat_time = now
                    ch = self.vc.channel if self.vc else None
                    human_members = [
                        f"{m.display_name}({m.id})"
                        for m in (ch.members if ch else [])
                        if not getattr(m, "bot", False)
                    ]
                    active_sess = [
                        f"{s.user_name}(SSRC:{ssrc})"
                        for ssrc, s in self._sessions.items()
                        if s.is_connected
                    ]
                    targets_str = "All (全員)" if not self.target_user_ids else list(self.target_user_ids)
                    logger.debug(
                        f"💓 [STT Heartbeat] VC: '{getattr(ch, 'name', 'N/A')}' | "
                        f"VC Humans: {human_members} | "
                        f"Target: {targets_str} | "
                        f"RTP Pkts: {self._rtp_recv_count} | "
                        f"Mapped SSRCs: {dict(self._ssrc_to_user)} | "
                        f"Active Hayamimi Streams: {active_sess}"
                    )

                for ssrc, session in list(self._sessions.items()):
                    last_time = self._last_recv_time.get(ssrc, 0.0)
                    # 切断済みまたは15分以上完全無通信の古いSSRCセッションを掃除して枠枯渇・マップ肥大化を防止
                    if not session.is_connected or (last_time > 0 and (now - last_time) > 900.0):
                        dead_sess = self._sessions.pop(ssrc, None)
                        self._decoders.pop(ssrc, None)
                        self._last_recv_time.pop(ssrc, None)
                        self._silence_injected.pop(ssrc, None)
                        self._ssrc_to_user.pop(ssrc, None)
                        self._ssrc_pkt_counts.pop(ssrc, None)
                        self._pushed_frame_counts.pop(ssrc, None)
                        self._last_push_log_time.pop(ssrc, None)
                        self._pending_pcm.pop(ssrc, None)
                        if dead_sess:
                            asyncio.create_task(dead_sess.close())
                        continue

                    injected = self._silence_injected.get(ssrc, True)

                    # 最後の音声から 120ms 経過し、まだ無音を送出していない場合
                    if not injected and (now - last_time) >= 0.12:
                        elapsed_ms = (now - last_time) * 1000
                        logger.info(
                            f"🔇 [SilenceWatchdog] Speech pause detected for {session.user_name} (SSRC {ssrc}) "
                            f"(gap: {elapsed_ms:.0f}ms). Injecting 25 silence frames (500ms) to trigger Silero VAD..."
                        )
                        for _ in range(25):
                            session.push_audio(silence_chunk)
                        self._silence_injected[ssrc] = True
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"Error in silence watchdog: {e}")

    async def _get_or_create_ssrc_session(self, ssrc: int, user_id: Optional[int] = None) -> Optional[HayamimiSession]:
        """SSRC 専用の早耳 Live WebSocket セッションを取得または新規作成 (ロック外接続＆切断セッション自動再接続)"""
        stale_session: Optional[HayamimiSession] = None
        try:
            async with self._lock:
                existing = self._sessions.get(ssrc)
                if existing is not None:
                    if existing.is_connected and not getattr(existing, "_closed", False):
                        if user_id and existing.user_id != user_id:
                            existing.user_id = user_id
                            member = self.vc.guild.get_member(user_id) if self.vc and self.vc.guild else None
                            if member:
                                existing.user_name = member.display_name
                        return existing
                    # 切断済みの古いセッションは除外して再作成へ進む
                    stale_session = self._sessions.pop(ssrc, None)

                active_count = sum(1 for s in self._sessions.values() if s.is_connected)
                if active_count >= self.max_speakers:
                    logger.warning(f"⚠️ [Hayamimi] Reached max simultaneous speaker sessions ({self.max_speakers})")
                    return None

                resolved_uid = user_id or self._ssrc_to_user.get(ssrc)
                resolved_name = None
                if resolved_uid:
                    member = self.vc.guild.get_member(resolved_uid) if self.vc and self.vc.guild else None
                    resolved_name = member.display_name if member else f"User_{resolved_uid}"
                elif len(self.target_user_ids) == 1:
                    resolved_uid = next(iter(self.target_user_ids))
                    member = self.vc.guild.get_member(resolved_uid) if self.vc and self.vc.guild else None
                    resolved_name = member.display_name if member else f"User_{resolved_uid}"
                else:
                    resolved_uid = ssrc
                    resolved_name = f"Speaker_{ssrc}"

            if stale_session is not None:
                try:
                    await stale_session.close()
                except Exception:
                    pass

            if not self._is_running:
                return None

            # WebSocket ハンドシェイクは他話者をブロックしないようロック外で実行
            session = HayamimiSession(
                user_id=resolved_uid,
                user_name=resolved_name,
                gateway_url=self.gateway_url,
                model=self.model,
                trans_langs=self.trans_langs,
                gemini_key=self.gemini_key,
                token=self.token,
                on_transcript=self.dispatcher.on_transcript,
                on_translation=self.dispatcher.on_translation,
                loop=self.vc.loop,
            )
            success = await session.start()
            if not success:
                self._pending_pcm.pop(ssrc, None)
                return None

            # 接続中にターゲット外ユーザーと判明した場合または停止済みの場合は即クローズ
            mapped_uid = self._ssrc_to_user.get(ssrc)
            if not self._is_running or (self.target_user_ids and mapped_uid and mapped_uid not in self.target_user_ids):
                self._pending_pcm.pop(ssrc, None)
                await session.close()
                return None

            if mapped_uid and session.user_id != mapped_uid:
                session.user_id = mapped_uid
                member = self.vc.guild.get_member(mapped_uid) if self.vc and self.vc.guild else None
                if member:
                    session.user_name = member.display_name

            async with self._lock:
                prev = self._sessions.get(ssrc)
                if prev and prev.is_connected and prev is not session:
                    await session.close()
                    return prev
                self._sessions[ssrc] = session
                pending = self._pending_pcm.pop(ssrc, [])

            logger.info(f"🎙️ [VoiceReceiver] Started dedicated Hayamimi stream for SSRC {ssrc} ({session.user_name})")
            if pending:
                logger.info(f"🚀 [VoiceReceiver] Flushing {len(pending)} buffered frames to SSRC {ssrc} ({session.user_name})")
                for chunk in pending:
                    session.push_audio(chunk)
                self._last_recv_time[ssrc] = time.time()
                self._silence_injected[ssrc] = False
            return session
        finally:
            self._connecting_ssrcs.discard(ssrc)

    async def stop(self) -> None:
        """音声受信および全セッションのクリーンアップ"""
        if not self._is_running:
            return
        self._is_running = False

        if self._silence_task and not self._silence_task.done():
            self._silence_task.cancel()

        state = getattr(self.vc, "_connection", None)
        if state and hasattr(state, "remove_socket_listener"):
            try:
                state.remove_socket_listener(self._on_rtp_packet)
            except Exception:
                pass

        # Voice WebSocket フックを元の実装に安全に復元
        ws = getattr(state, "ws", None) if state else None
        if ws and hasattr(ws, "_orig_ws_hook"):
            try:
                ws._hook = ws._orig_ws_hook
            except Exception:
                pass

        # 全早耳セッションの切断
        sessions = list(self._sessions.values())
        self._sessions.clear()
        for s in sessions:
            await s.close()

        self._decoders.clear()
        self._last_recv_time.clear()
        self._silence_injected.clear()
        self._pending_pcm.clear()
        self._connecting_ssrcs.clear()
        logger.info(f"🛑 [VoiceStreamReceiver] Stopped listening on VC for guild {self.vc.guild.id}")
