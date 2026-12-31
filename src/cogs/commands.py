import asyncio
import re
import logging
from pathlib import Path
from typing import Optional, List, Tuple, Any, Dict, Sequence

import discord
from discord import app_commands
from discord.ext import commands

from src.config import AppConfig, reload_config
from src.database import Database
from src.cache_manager import CacheManager
from src.cogs.vc_handler import VCHandlerCog, VCConnectAborted
from src.disaster.parser import format_scale_name
from src.stt.hayamimi_client import (
    HAYAMIMI_LANGUAGE_LABELS,
    HAYAMIMI_TRANSLATE_LANGUAGES,
    normalize_hayamimi_lang,
    resolve_stt_trans_langs,
)
from src.utils.voice_clone_crypto import (
    VoiceCloneCrypto,
    is_clone_speaker_id,
    is_custom_voice_id,
    make_clone_speaker_id,
    parse_clone_owner_id,
)
from src.utils.voice_clone_storage import purge_user_voice_clone_all, set_laugh_enabled
from src.tts.laugh import LAUGH_SOURCE_TYPE
from src.utils.alert_service import (
    alert_service,
    CATEGORY_BOT,
    CATEGORY_MASTER_ENGINE,
    CATEGORY_WORKER,
    CATEGORY_WORKER_ENGINE,
    SEVERITY_ERROR,
    SEVERITY_WARNING
)

logger = logging.getLogger(__name__)

_STT_LANG_1_CHOICES: List[app_commands.Choice[str]] = [
    app_commands.Choice(name="翻訳なし (OFF)", value="none"),
    *[app_commands.Choice(name=label, value=code) for code, label in HAYAMIMI_TRANSLATE_LANGUAGES],
]
_STT_LANG_2_CHOICES: List[app_commands.Choice[str]] = [
    app_commands.Choice(name="指定なし (1言語のみ)", value="none"),
    *[app_commands.Choice(name=label, value=code) for code, label in HAYAMIMI_TRANSLATE_LANGUAGES],
]
_TTS_TRANSLATE_LANG_CHOICES: List[app_commands.Choice[str]] = [
    app_commands.Choice(name=label, value=code) for code, label in HAYAMIMI_TRANSLATE_LANGUAGES
]


def generate_magic_login_url(
    bot: Any,
    user: Any,
    guild: Optional[discord.Guild] = None,
    target_path: str = "/"
) -> Tuple[str, str]:
    """ユーザー専用のワンタイム・マジックログインURLを発行 (有効期限10分)
    戻り値: (magic_url, web_base_url)
    """
    web_server = getattr(bot, "web_server", None)
    if not web_server and hasattr(bot, "bot_pool"):
        web_server = getattr(bot.bot_pool, "web_server", None)

    cfg = getattr(bot, "app_config", None) or getattr(bot, "config", None)
    auth = getattr(web_server, "auth", None)
    if not auth:
        from src.web.auth import DiscordAuth
        session_secret = getattr(cfg, "web_session_secret", "") or "default_secret"
        auth = DiscordAuth(
            client_id=getattr(cfg, "discord_client_id", ""),
            client_secret=getattr(cfg, "discord_client_secret", ""),
            redirect_uri=getattr(cfg, "discord_redirect_uri", ""),
            session_secret=session_secret
        )

    # システム最高管理者判定 (DISCORD_OWNER_USER_ID / ADMIN_USER_IDS のみ。ギルド管理者は各ギルドAPIで評価)
    is_admin = False
    admin_ids = getattr(cfg, "admin_user_ids", []) or []
    env_owner_id = int(getattr(cfg, "discord_owner_user_id", 0) or 0)
    if user.id in admin_ids or (env_owner_id > 0 and user.id == env_owner_id):
        is_admin = True

    username = getattr(user, "name", str(user.id))
    token = auth.create_magic_login_token(
        user_id=user.id,
        username=username,
        is_admin=is_admin,
        target_path=target_path,
        expires_in=600
    )

    base_url = (getattr(cfg, "web_dashboard_url", "") or "http://localhost:8088").rstrip("/")
    magic_url = f"{base_url}/magic?token={token}"
    return magic_url, base_url


class OpenMagicLinkView(discord.ui.View):
    """マジックリンクを開くためのボタンView (ephemeralメッセージ用)"""
    def __init__(self, magic_url: str):
        super().__init__(timeout=600)
        self.add_item(
            discord.ui.Button(
                label="🔓 タップしてマイページを開く（自動ログイン）",
                style=discord.ButtonStyle.link,
                url=magic_url
            )
        )


class WebDashboardButtonView(discord.ui.View):
    """【A案】永続ボタン: [🌐 Webダッシュボードにログイン] (timeout=None で再起動後も永続)"""
    def __init__(self, bot: Any, label: str = "Webダッシュボードにログイン"):
        super().__init__(timeout=None)
        self.bot = bot
        self.dashboard_btn = discord.ui.Button(
            label=label,
            style=discord.ButtonStyle.secondary,
            emoji="🌐",
            custom_id="persistent_web_dashboard_btn"
        )
        self.dashboard_btn.callback = self.open_web_dashboard
        self.add_item(self.dashboard_btn)

    async def open_web_dashboard(self, interaction: discord.Interaction):
        magic_url, _ = generate_magic_login_url(
            bot=self.bot,
            user=interaction.user,
            guild=interaction.guild,
            target_path="/"
        )
        view = OpenMagicLinkView(magic_url)
        await interaction.response.send_message(
            content=(
                f"✨ **Webダッシュボードの本人専用ログインURLを発行しました** (有効期限: 10分)\n"
                f"下のボタンをタップすると、パスワード不要で即座にログイン済みのWeb画面が開きます。\n\n"
                f"⚠️ **注意**: このリンクはあなた専用です。他人に共有しないでください。"
            ),
            view=view,
            ephemeral=True
        )


class DiscordAppLoginView(discord.ui.View):
    """【B案】Discordアプリ ワンタップ承認ログイン (DM送信View, 番号確認付き)"""
    def __init__(
        self,
        req_id: str,
        auth: Any,
        user_id: int,
        user_data: dict,
        verify_code: str,
        is_admin: bool = False
    ):
        super().__init__(timeout=120)
        self.req_id = req_id
        self.auth = auth
        self.user_id = user_id
        self.user_data = user_data
        self.verify_code = str(verify_code)
        self.is_admin = is_admin

        # ボタンを動的に追加
        self.approve_btn = discord.ui.Button(
            label=f"番号【 {self.verify_code} 】で承認する",
            style=discord.ButtonStyle.success,
            emoji="✅",
            custom_id=f"app_login_approve_{req_id}"
        )
        self.approve_btn.callback = self.approve_callback
        self.add_item(self.approve_btn)

        self.reject_btn = discord.ui.Button(
            label="拒否する",
            style=discord.ButtonStyle.danger,
            emoji="❌",
            custom_id=f"app_login_reject_{req_id}"
        )
        self.reject_btn.callback = self.reject_callback
        self.add_item(self.reject_btn)

    async def approve_callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("❌ あなた向けのリクエストではありません。", ephemeral=True)
            return

        token = self.auth.create_session_token(self.user_data, is_admin=self.is_admin)
        succ = self.auth.approve_app_login_request(self.req_id, token, verify_code=self.verify_code)
        if succ:
            for item in self.children:
                item.disabled = True
            await interaction.response.edit_message(
                content=f"✅ **番号【 {self.verify_code} 】のWebログインを承認しました！**\nブラウザ画面に戻ると自動的にログインが完了します。",
                view=self
            )
        else:
            await interaction.response.send_message("⚠️ このリクエストはすでに期限切れか処理済みです。", ephemeral=True)

    async def reject_callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("❌ あなた向けのリクエストではありません。", ephemeral=True)
            return

        self.auth.reject_app_login_request(self.req_id)
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(
            content=f"❌ **番号【 {self.verify_code} 】のWebログインリクエストを拒否しました。**",
            view=self
        )


class VoiceSelectView(discord.ui.View):
    """声質選択用セレクトメニュー ＆ Web連携ボタン"""
    def __init__(self, config: AppConfig, database: Database, user_id: int, guild_id: Optional[int] = None):
        super().__init__(timeout=60)
        self.config = config
        self.db = database
        self.user_id = user_id
        self.guild_id = guild_id

        # ドロップダウンオプションの作成 (Discord API 上限25件のハードガード & 非表示/内部フォールバック用Edge音声除外)
        options = []
        for voice_id, voice in config.voices.items():
            if getattr(voice, "hidden", False) or getattr(voice, "provider", "") == "edge":
                continue
            options.append(
                discord.SelectOption(
                    label=f"{voice.name} ({voice.gender})",
                    value=voice_id,
                    description=voice.description[:100]
                )
            )

        total_voices = len(options)
        if total_voices > 25:
            options = options[:25]
            placeholder = f"声を選択 (上位25件表示中 / /voice補完やWebUI推奨)"
        else:
            placeholder = "使用したい声を選択してください..."

        self.select = discord.ui.Select(
            placeholder=placeholder,
            min_values=1,
            max_values=1,
            options=options
        )
        self.select.callback = self.select_callback
        self.add_item(self.select)

        # Web版で設定・試聴するボタン (A案マジックリンク連携)
        self.dashboard_btn = discord.ui.Button(
            label="Webダッシュボードにログイン",
            style=discord.ButtonStyle.secondary,
            emoji="🌐",
            custom_id=f"voice_view_web_btn_{self.user_id}"
        )
        self.dashboard_btn.callback = self.open_web_dashboard
        self.add_item(self.dashboard_btn)

    async def select_callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("他のユーザーの設定は変更できません。", ephemeral=True)
            return

        chosen_id = self.select.values[0]
        voice_cfg = self.config.voices.get(chosen_id)
        name = voice_cfg.name if voice_cfg else chosen_id

        await self.db.update_user_settings(
            user_id=self.user_id,
            speaker_id=chosen_id,
            guild_id=self.guild_id
        )
        try:
            client = interaction.client
            pool = getattr(client, "bot_pool", None)
            bots = pool.get_all_bots() if (pool and hasattr(pool, "get_all_bots")) else [client]
            seen_cogs = set()
            for b in bots:
                cog = b.get_cog("VCHandlerCog") if b and hasattr(b, "get_cog") else None
                if cog and id(cog) not in seen_cogs and hasattr(cog, "schedule_member_name_precache"):
                    seen_cogs.add(id(cog))
                    cog.schedule_member_name_precache(self.user_id, guild_id=self.guild_id, warmup_model=True)
        except Exception as e:
            logger.debug(f"Failed to trigger member name precache from VoiceSelectView: {e}")

        await interaction.response.edit_message(
            content=f"✅ 声質を **{name}** に変更しました！",
            view=None
        )

    async def open_web_dashboard(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("❌ 他のユーザーのログインリンクは発行できません。", ephemeral=True)
            return
        bot = interaction.client
        magic_url, _ = generate_magic_login_url(bot, interaction.user, interaction.guild, target_path="/")
        view = OpenMagicLinkView(magic_url)
        await interaction.response.send_message(
            content=(
                f"✨ **Webダッシュボードの本人専用ログインURLを発行しました** (有効期限: 10分)\n"
                f"下のボタンをタップすると、パスワード不要で即座にログイン済みのWeb画面が開きます。\n\n"
                f"⚠️ **注意**: このリンクはあなた専用です。他人に共有しないでください。"
            ),
            view=view,
            ephemeral=True
        )

class CommandsCog(commands.Cog):
    """
    Discordスラッシュコマンド群
    - /join, /leave, /skip
    - /voice
    - /dict add, /dict delete, /dict list
    """

    def __init__(
        self,
        bot: commands.Bot,
        config: AppConfig,
        database: Database,
        cache_manager: CacheManager,
        vc_handler: VCHandlerCog,
        bot_pool=None,
        disaster_service=None
    ):
        self.bot = bot
        self.config = config
        self.db = database
        self.cache_manager = cache_manager
        self.vc_handler = vc_handler
        self.bot_pool = bot_pool
        self.disaster_service = disaster_service

    def _iter_vc_cogs(self) -> List[Any]:
        bots: List[Any] = []
        if self.bot_pool and hasattr(self.bot_pool, "get_all_bots"):
            bots.extend(self.bot_pool.get_all_bots() or [])
        elif self.bot_pool and hasattr(self.bot_pool, "bots"):
            bots.extend(self.bot_pool.bots.values())
        if getattr(self, "bot", None) is not None:
            bots.append(self.bot)
        cogs: List[Any] = []
        seen: set = set()
        for b in bots:
            if not b or not hasattr(b, "get_cog"):
                continue
            cog = b.get_cog("VCHandlerCog")
            if cog and id(cog) not in seen:
                seen.add(id(cog))
                cogs.append(cog)
        if not cogs and getattr(self, "vc_handler", None) is not None:
            cogs.append(self.vc_handler)
        return cogs

    def _trigger_member_name_precache(
        self,
        user_id: int,
        guild_id: Optional[int] = None,
        warmup_model: bool = True,
    ) -> None:
        try:
            for cog in self._iter_vc_cogs():
                if hasattr(cog, "schedule_member_name_precache"):
                    cog.schedule_member_name_precache(
                        user_id=user_id,
                        guild_id=guild_id,
                        warmup_model=warmup_model,
                    )
        except Exception as e:
            logger.debug(f"Failed to trigger member name precache for user {user_id}: {e}")

    def _trigger_guild_vc_name_precache(
        self,
        guild_id: int,
        changed_words: Optional[Sequence[str]] = None,
    ) -> None:
        try:
            for cog in self._iter_vc_cogs():
                if hasattr(cog, "schedule_guild_vc_name_precache"):
                    cog.schedule_guild_vc_name_precache(
                        guild_id=guild_id,
                        changed_words=changed_words,
                    )
        except Exception as e:
            logger.debug(f"Failed to trigger guild VC name precache for guild {guild_id}: {e}")

    async def _require_system_admin_perm(self, interaction: discord.Interaction) -> bool:
        """システム最高管理者 (DISCORD_OWNER_USER_ID / ADMIN_USER_IDS / Bot Application Owner) のみ許可"""
        uid = interaction.user.id
        admin_ids = getattr(self.config, "admin_user_ids", []) or []
        env_owner_id = int(getattr(self.config, "discord_owner_user_id", 0) or 0)
        is_app_owner = await self.bot.is_owner(interaction.user)
        if is_app_owner or uid in admin_ids or (env_owner_id > 0 and uid == env_owner_id):
            return True
        await interaction.response.send_message("❌ このコマンドはBotシステム最高管理者のみ実行できます。", ephemeral=True)
        return False

    async def _check_admin_permission(self, interaction: discord.Interaction) -> bool:
        """ギルド管理操作の統一権限チェック (_require_guild_manage_perm へ委譲)"""
        return await self._require_guild_manage_perm(interaction)

    # --- VC制御コマンド ---

    @app_commands.command(name="join", description="実行者が参加しているVCに接続し、このチャンネルを読み上げ対象にします。")
    async def join(self, interaction: discord.Interaction):
        if not isinstance(interaction.user, discord.Member) or not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message("❌ まずボイスチャンネルに参加してから実行してください。", ephemeral=True)
            return

        if not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message("❌ テキストチャンネルで実行してください。", ephemeral=True)
            return

        voice_channel = interaction.user.voice.channel
        text_channel = interaction.channel

        # 同一テキストチャンネルが既に同一ギルド内の別VCのBotに紐付けられていないか事前チェック (二重読み上げ・二重翻訳防止)
        if self.bot_pool and hasattr(self.bot_pool, "bots"):
            for b_idx, b_inst in self.bot_pool.bots.items():
                b_cog = b_inst.get_cog("VCHandlerCog")
                b_guild = b_inst.get_guild(interaction.guild_id)
                if not b_cog or not b_guild or not b_guild.voice_client or not b_guild.voice_client.is_connected():
                    continue
                cur_vc = getattr(b_guild.voice_client, "channel", None)
                st = b_cog.guild_states.get(interaction.guild_id) if hasattr(b_cog, "guild_states") else None
                if cur_vc and cur_vc.id != voice_channel.id and st and st.bound_text_channel_id == text_channel.id:
                    await interaction.response.send_message(
                        f"⚠️ このテキストチャンネル (<#{text_channel.id}>) は既に別のボイスチャンネル (**{cur_vc.name}** / Bot {b_idx}号機) の読み上げに使用されています。\n"
                        f"二重読み上げを防ぐため、**{voice_channel.name}** 専用の別テキストチャンネルから `/join` を実行してください。",
                        ephemeral=True,
                    )
                    return

        await interaction.response.defer(ephemeral=False)
        try:
            assigned_bot = None
            assigned_bot_idx = 1
            if self.bot_pool:
                # 既に接続済みまたは接続処理中のBotを探索
                found = self.bot_pool.find_connected_or_connecting_bot_in_vc(interaction.guild_id, voice_channel.id)
                if found:
                    assigned_bot_idx, assigned_bot = found
                else:
                    avail = self.bot_pool.find_available_bot(interaction.guild_id, target_vc_id=voice_channel.id)
                    if avail:
                        assigned_bot_idx, assigned_bot = avail
                    else:
                        total_bots = len(self.bot_pool.bots) if hasattr(self.bot_pool, "bots") and self.bot_pool.bots else 5
                        await interaction.followup.send(
                            f"⚠️ 現在利用可能なBot（最大{total_bots}台）はすべて他のVCに接続中です。\n空きができるまでお待ちいただくか、使っていないVCで `/leave` を実行してください。",
                            ephemeral=True
                        )
                        return
            else:
                assigned_bot = self.bot

            target_vc_cog = assigned_bot.get_cog("VCHandlerCog") if assigned_bot else self.vc_handler
            target_guild = assigned_bot.get_guild(interaction.guild_id) if assigned_bot else interaction.guild
            target_vc = target_guild.get_channel(voice_channel.id) if target_guild else voice_channel
            target_text = target_guild.get_channel(text_channel.id) if target_guild else text_channel

            await target_vc_cog.connect_vc(target_vc, target_text)

            if self.bot_pool and interaction.guild_id:
                self.bot_pool.clear_vc_manual_disconnect(interaction.guild_id, voice_channel.id)

            bot_label = f" (Bot {assigned_bot_idx}号機)" if self.bot_pool and len(self.bot_pool.tokens) > 1 else ""
            embed = discord.Embed(
                title=f"🔊 ボイスチャンネル接続完了{bot_label}",
                description=(
                    f"**{voice_channel.name}** に接続しました！\n"
                    f"**#{text_channel.name}** のテキストを読み上げます。\n\n"
                    f"💡 Webダッシュボードから声質のカスタマイズや単語辞書の登録が可能です。"
                ),
                color=discord.Color.green()
            )
            view = WebDashboardButtonView(assigned_bot or self.bot, label="Webダッシュボードにログイン")
            await interaction.followup.send(embed=embed, view=view)
        except VCConnectAborted as e:
            logger.info(f"Join VC aborted: {e}")
            await interaction.followup.send(f"ℹ️ ボイスチャンネル接続は安全に中断されました: {e}", ephemeral=True)
        except Exception as e:
            logger.error(f"Error joining VC: {e}")
            await interaction.followup.send(f"❌ 接続中にエラーが発生しました: {e}", ephemeral=True)

    @app_commands.command(name="leave", description="ボイスチャンネルから切断し、読み上げを終了します。")
    async def leave(self, interaction: discord.Interaction):
        if not interaction.guild:
            await interaction.response.send_message("❌ サーバー内で実行してください。", ephemeral=True)
            return

        bots_to_disconnect: List[Tuple[int, commands.Bot]] = []
        if self.bot_pool:
            # 1. 実行者がいるVCに接続中の全Botを走査 (重複Botの一網打尽切断)
            if isinstance(interaction.user, discord.Member) and interaction.user.voice and interaction.user.voice.channel:
                bots_to_disconnect = self.bot_pool.find_all_bots_in_vc(
                    interaction.guild_id, interaction.user.voice.channel.id
                )
            # 2. VCにいなければテキストチャンネルに紐付いているBotを探索
            if not bots_to_disconnect:
                found = self.bot_pool.find_bot_for_text_channel(interaction.guild_id, interaction.channel_id)
                if found:
                    bots_to_disconnect = [found]
        else:
            if interaction.guild.voice_client:
                bots_to_disconnect = [(1, self.bot)]

        if not bots_to_disconnect:
            await interaction.response.send_message("⚠️ このVCまたはテキストチャンネルに接続しているBotはいません。", ephemeral=True)
            return

        disconnected_indices = []
        disconnected_vc_ids = set()
        for idx, bot in bots_to_disconnect:
            target_guild = bot.get_guild(interaction.guild_id)
            target_vc_cog = bot.get_cog("VCHandlerCog")
            if target_guild and target_vc_cog:
                vc_id = target_guild.voice_client.channel.id if (target_guild.voice_client and target_guild.voice_client.channel) else None
                try:
                    await target_vc_cog.disconnect_vc(target_guild)
                    disconnected_indices.append(idx)
                    if vc_id:
                        disconnected_vc_ids.add(vc_id)
                except Exception as e:
                    logger.warning(f"Error disconnecting Bot #{idx} via /leave: {e}")

        # 手動切断されたVCをマーク (通話終了・全員退出まで自動再参加ループを抑止)
        if self.bot_pool and interaction.guild_id:
            for v_id in disconnected_vc_ids:
                self.bot_pool.mark_vc_manually_disconnected(interaction.guild_id, v_id)
            if not disconnected_vc_ids and isinstance(interaction.user, discord.Member) and interaction.user.voice and interaction.user.voice.channel:
                self.bot_pool.mark_vc_manually_disconnected(interaction.guild_id, interaction.user.voice.channel.id)

        if disconnected_indices:
            indices_str = ", ".join(f"#{i}" for i in sorted(disconnected_indices))
            bot_label = f" (Bot {indices_str}号機)" if self.bot_pool and len(self.bot_pool.tokens) > 1 else ""
            await interaction.response.send_message(f"👋 ボイスチャンネルから切断しました。{bot_label}")
        else:
            await interaction.response.send_message("⚠️ 切断可能なボイスチャンネルがありません。", ephemeral=True)

    @app_commands.command(name="skip", description="現在再生中の音声をスキップし、次の音声を再生します。")
    async def skip(self, interaction: discord.Interaction):
        if not interaction.guild:
            await interaction.response.send_message("❌ サーバー内で実行してください。", ephemeral=True)
            return

        target_bot = None
        if self.bot_pool:
            if isinstance(interaction.user, discord.Member) and interaction.user.voice and interaction.user.voice.channel:
                found = self.bot_pool.find_connected_bot_in_vc(interaction.guild_id, interaction.user.voice.channel.id)
                if found:
                    _, target_bot = found
            if not target_bot:
                found = self.bot_pool.find_bot_for_text_channel(interaction.guild_id, interaction.channel_id)
                if found:
                    _, target_bot = found
        else:
            target_bot = self.bot

        if not target_bot:
            await interaction.response.send_message("⚠️ 現在再生中のBotはいません。", ephemeral=True)
            return

        target_guild = target_bot.get_guild(interaction.guild_id)
        target_vc_cog = target_bot.get_cog("VCHandlerCog")
        vc = target_guild.voice_client if target_guild else None
        state = target_vc_cog.get_guild_state(interaction.guild_id) if target_vc_cog else None

        if (vc and vc.is_playing()) or (state and state.is_playing):
            if state and hasattr(state, "abort_current_event"):
                state.abort_current_event.set()
            if vc and vc.is_playing():
                vc.stop()
            await interaction.response.send_message("⏭️ 現在の音声をスキップしました。")
        elif state and not state.queue.empty():
            try:
                state.queue.get_nowait()
                state.queue.task_done()
                await interaction.response.send_message("⏭️ 待機キューの音声を1件スキップしました。")
            except Exception:
                await interaction.response.send_message("⚠️ スキップできる音声がありません。", ephemeral=True)
        else:
            await interaction.response.send_message("⚠️ 現在再生中の音声はありません。", ephemeral=True)

    # --- 声質設定コマンド ---

    async def voice_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str
    ) -> List[app_commands.Choice[str]]:
        """声質のオートコンプリート (インクリメンタル検索・最大25件)"""
        current_lower = current.lower().strip()
        choices = [
            app_commands.Choice(name=f"{v['name']} (カスタム・合成音声)"[:100], value=make_clone_speaker_id(int(v["id"])))
            for v in await self.db.list_usable_custom_voices(interaction.guild_id)
            if not current_lower or current_lower in f"{v['name']} カスタム".lower()
        ][:25]
        for voice_id, voice in self.config.voices.items():
            if len(choices) >= 25:
                break
            if getattr(voice, "hidden", False) or voice.provider == "edge":
                continue
            name_full = f"{voice.name} ({voice.gender}) [{voice.provider}]"
            search_target = f"{voice.name} {voice.gender} {voice.provider} {voice.description}".lower()
            if not current_lower or current_lower in search_target:
                choices.append(app_commands.Choice(name=name_full[:100], value=voice_id))
                if len(choices) >= 25:
                    break
        return choices

    @app_commands.command(name="voice", description="自分の読み上げ声質・ピッチ・速度・音量を設定・変更します。")
    @app_commands.describe(
        speaker="声質・話者 (文字入力で検索・補完できます)",
        pitch="ピッチ調整 (例: +10%, 0%, -10%)",
        speed="読み上げ速度 (0.5 〜 2.0)",
        volume="音量パーセント (0 〜 200, デフォルト: 80)"
    )
    async def voice(
        self,
        interaction: discord.Interaction,
        speaker: Optional[str] = None,
        pitch: Optional[str] = None,
        speed: Optional[float] = None,
        volume: Optional[int] = None
    ):
        user_id = interaction.user.id
        guild_id = interaction.guild_id
        available_speaker_ids = list(self.config.voices.keys())

        # 既存設定の取得または初期設定 (ギルド個別 & 初回他サーバー引き継ぎ)
        settings = await self.db.get_or_create_user_settings(
            user_id=user_id,
            available_speaker_ids=available_speaker_ids,
            default_pitch=self.config.default_pitch,
            default_speed=self.config.default_speed,
            default_volume=0.8,
            guild_id=guild_id
        )

        custom_voices = {
            make_clone_speaker_id(int(v["id"])): f"{v['name']} (カスタム・合成音声)"
            for v in await self.db.list_usable_custom_voices(guild_id)
        }

        # 指定話者のバリデーション
        new_speaker_id = settings["speaker_id"]
        if speaker:
            if speaker in self.config.voices or speaker in custom_voices:
                new_speaker_id = speaker
            else:
                # 部分一致検索でフォールバック
                matched = next((vid for vid, v in self.config.voices.items() if speaker.lower() in v.name.lower()), None)
                if matched:
                    new_speaker_id = matched

        if is_custom_voice_id(parse_clone_owner_id(new_speaker_id)) and new_speaker_id not in custom_voices:
            new_speaker_id = self.config.default_speaker  # 掲載終了や機能 OFF で使えなくなった声

        new_pitch = pitch if pitch is not None else settings["pitch"]
        new_speed = speed if speed is not None else settings["speed"]
        new_volume = (float(volume) / 100.0) if volume is not None else settings.get("volume", 0.8)

        if speed is not None and not (0.5 <= speed <= 2.0):
            await interaction.response.send_message("❌ 速度は 0.5 〜 2.0 の範囲で指定してください。", ephemeral=True)
            return

        if volume is not None and not (0 <= volume <= 200):
            await interaction.response.send_message("❌ 音量は 0 〜 200 (%) の範囲で指定してください。", ephemeral=True)
            return

        # 話者・ピッチ・スピード・音量が指定されている場合は更新
        if speaker is not None or pitch is not None or speed is not None or volume is not None:
            settings = await self.db.update_user_settings(
                user_id=user_id,
                speaker_id=new_speaker_id,
                pitch=new_pitch,
                speed=new_speed,
                volume=new_volume,
                guild_id=guild_id
            )
            if speaker is not None or pitch is not None or speed is not None:
                self._trigger_member_name_precache(
                    user_id=user_id,
                    guild_id=guild_id,
                    warmup_model=(speaker is not None),
                )

        current_speaker_id = settings["speaker_id"]
        speaker_info = self.config.voices.get(current_speaker_id)
        speaker_name = speaker_info.name if speaker_info else custom_voices.get(current_speaker_id, current_speaker_id)
        if current_speaker_id not in custom_voices and is_clone_speaker_id(current_speaker_id):
            owner_id = parse_clone_owner_id(current_speaker_id) or 0
            owner = interaction.guild.get_member(owner_id) if interaction.guild else None
            speaker_name = "マイボイス" if owner_id == user_id else f"{owner.display_name}さんの声 (共有)" if owner else "共有マイボイス"
        dashboard_url = getattr(self.config, "web_dashboard_url", "http://localhost:8088") or "http://localhost:8088"
        vol_pct = int(round(settings.get("volume", 0.8) * 100))

        embed = discord.Embed(
            title="🎙️ あなたの音声設定",
            description=f"💡 [Webダッシュボード]({dashboard_url}) からも設定・試聴が可能です。",
            color=discord.Color.blue()
        )
        embed.add_field(name="話者 (声質)", value=f"**{speaker_name}**", inline=True)
        embed.add_field(name="ピッチ", value=f"`{settings['pitch']}`", inline=True)
        embed.add_field(name="速度", value=f"`{settings['speed']}x`", inline=True)
        embed.add_field(name="音量", value=f"`{vol_pct}%`", inline=True)
        embed.set_footer(
            text="声質を変更したい場合は /voice の検索補完または下のメニューから選択してください。"
        )

        view = VoiceSelectView(self.config, self.db, user_id, guild_id=guild_id)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @voice.autocomplete("speaker")
    async def voice_speaker_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.voice_autocomplete(interaction, current)

    @app_commands.command(name="volume", description="自分の読み上げ音量を設定・確認します (0% 〜 200%, デフォルト: 80%)。")
    @app_commands.describe(
        percent="音量パーセント (0 〜 200, 未指定で現在設定を確認)"
    )
    async def volume_slash(
        self,
        interaction: discord.Interaction,
        percent: Optional[int] = None
    ):
        user_id = interaction.user.id
        guild_id = interaction.guild_id
        available_speaker_ids = list(self.config.voices.keys())

        settings = await self.db.get_or_create_user_settings(
            user_id=user_id,
            available_speaker_ids=available_speaker_ids,
            default_pitch=self.config.default_pitch,
            default_speed=self.config.default_speed,
            default_volume=0.8,
            guild_id=guild_id
        )

        if percent is None:
            current_pct = int(round(settings.get("volume", 0.8) * 100))
            await interaction.response.send_message(
                f"🔊 現在の音量設定は **{current_pct}%** です。(変更例: `/volume 80` または `!volume 80`)",
                ephemeral=True
            )
            return

        if not (0 <= percent <= 200):
            await interaction.response.send_message("❌ 音量は 0 〜 200 (%) の範囲で指定してください。", ephemeral=True)
            return

        new_vol = float(percent) / 100.0
        await self.db.update_user_settings(
            user_id=user_id,
            speaker_id=settings["speaker_id"],
            volume=new_vol,
            guild_id=guild_id
        )
        await interaction.response.send_message(
            f"🔊 読み上げ音量を **{percent}%** に設定しました！",
            ephemeral=True
        )

    @commands.command(name="volume", description="自分の読み上げ音量を設定・確認します (!volume <0-200>)")
    async def volume_prefix(self, ctx: commands.Context, percent: Optional[int] = None):
        user_id = ctx.author.id
        guild_id = ctx.guild.id if ctx.guild else None
        available_speaker_ids = list(self.config.voices.keys())

        settings = await self.db.get_or_create_user_settings(
            user_id=user_id,
            available_speaker_ids=available_speaker_ids,
            default_pitch=self.config.default_pitch,
            default_speed=self.config.default_speed,
            default_volume=0.8,
            guild_id=guild_id
        )

        if percent is None:
            current_pct = int(round(settings.get("volume", 0.8) * 100))
            await ctx.reply(f"🔊 現在の音量設定は **{current_pct}%** です。(変更例: `!volume 80`)")
            return

        if not (0 <= percent <= 200):
            await ctx.reply("❌ 音量は 0 〜 200 (%) の範囲で指定してください。")
            return

        new_vol = float(percent) / 100.0
        await self.db.update_user_settings(
            user_id=user_id,
            speaker_id=settings["speaker_id"],
            volume=new_vol,
            guild_id=guild_id
        )
        await ctx.reply(f"🔊 読み上げ音量を **{percent}%** に設定しました！")

    async def _require_guild_manage_perm(self, interaction: discord.Interaction) -> bool:
        """サーバー管理者・サーバー管理権限・オーナー・指定管理ロール・システム最高管理者のいずれかであるか検証"""
        if not interaction.guild_id or not interaction.guild:
            await interaction.response.send_message("❌ このコマンドはDiscordサーバー内で実行してください。", ephemeral=True)
            return False
        uid = interaction.user.id
        admin_ids = getattr(self.config, "admin_user_ids", []) or []
        env_owner_id = int(getattr(self.config, "discord_owner_user_id", 0) or 0)
        if uid in admin_ids or (env_owner_id > 0 and uid == env_owner_id) or interaction.guild.owner_id == uid:
            return True
        member = interaction.user if isinstance(interaction.user, discord.Member) else interaction.guild.get_member(uid)
        if member:
            if member.guild_permissions.administrator or member.guild_permissions.manage_guild:
                return True
            g_settings = await self.db.get_guild_settings(interaction.guild_id, self.config)
            admin_role_id = int(g_settings.get("admin_role_id", 0) or 0)
            if admin_role_id > 0 and any(r.id == admin_role_id for r in member.roles):
                return True
        await interaction.response.send_message("❌ この操作にはサーバー管理権限または指定された管理ロールが必要です。", ephemeral=True)
        return False

    # --- ユーザー個人専用単語辞書コマンド (/userdict) ---

    userdict_group = app_commands.Group(name="userdict", description="あなた個人の専用単語辞書（自分の発言・名前のみ最優先適用）を管理します。")

    @userdict_group.command(name="add", description="あなた個人の専用辞書に単語と読み方を登録・上書きします。")
    @app_commands.describe(word="登録する単語 (最大50文字)", reading="読み方 (最大100文字)")
    async def userdict_add(self, interaction: discord.Interaction, word: str, reading: str):
        w = word.strip()
        r = reading.strip()
        if not w or not r:
            await interaction.response.send_message("❌ 単語と読み方を正しく入力してください。", ephemeral=True)
            return
        if len(w) > 50 or len(r) > 100:
            await interaction.response.send_message("❌ 単語は50文字以内、読み方は100文字以内で指定してください。", ephemeral=True)
            return
        existing = await self.db.get_user_dictionary_words(interaction.user.id)
        if len(existing) >= 200 and not any(ew == w for ew, _ in existing):
            await interaction.response.send_message("❌ 個人辞書の登録上限（200件）に達しています。不要な単語を削除してください。", ephemeral=True)
            return

        await self.db.add_user_dictionary_word(interaction.user.id, w, r)
        purged = await self.cache_manager.purge_by_word(w) if self.cache_manager else 0
        self._trigger_member_name_precache(interaction.user.id, guild_id=None, warmup_model=False)
        embed = discord.Embed(
            title="👤 マイ個人辞書に登録しました",
            description="他のメンバーの発言には影響せず、**あなたが発言したときだけ**最優先で読み替えられます。",
            color=discord.Color.green(),
        )
        embed.add_field(name="単語", value=w, inline=True)
        embed.add_field(name="読み方", value=r, inline=True)
        if purged > 0:
            embed.set_footer(text=f"関連音声キャッシュ {purged} 件を最新化しました。")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @userdict_group.command(name="delete", description="あなた個人の専用辞書から単語を削除します。")
    @app_commands.describe(word="削除する単語")
    async def userdict_delete(self, interaction: discord.Interaction, word: str):
        w = word.strip()
        if not w:
            await interaction.response.send_message("❌ 削除する単語を指定してください。", ephemeral=True)
            return
        deleted = await self.db.delete_user_dictionary_word(interaction.user.id, w)
        if not deleted:
            await interaction.response.send_message(f"⚠️ **「{w}」** はあなたの個人辞書に登録されていません。", ephemeral=True)
            return
        purged = await self.cache_manager.purge_by_word(w) if self.cache_manager else 0
        self._trigger_member_name_precache(interaction.user.id, guild_id=None, warmup_model=False)
        await interaction.response.send_message(
            f"🗑️ マイ個人辞書から **「{w}」** を削除しました。" + (f"（キャッシュ {purged} 件整理）" if purged else ""),
            ephemeral=True,
        )

    @userdict_delete.autocomplete("word")
    async def userdict_delete_autocomplete(self, interaction: discord.Interaction, current: str) -> List[app_commands.Choice[str]]:
        entries = await self.db.get_user_dictionary_words(interaction.user.id)
        q = (current or "").lower()
        matches = [(w, r) for w, r in entries if not q or q in w.lower() or q in r.lower()]
        return [app_commands.Choice(name=f"{w} ({r})"[:100], value=w[:100]) for w, r in matches[:25]]

    @userdict_group.command(name="list", description="あなた個人の専用辞書に登録されている単語一覧を表示します。")
    async def userdict_list(self, interaction: discord.Interaction):
        entries = await self.db.get_user_dictionary_words(interaction.user.id)
        if not entries:
            view = WebDashboardButtonView(self.bot, label="Webダッシュボードで個人辞書を編集")
            await interaction.response.send_message(
                "👤 あなたの個人辞書にはまだ単語が登録されていません。\n`/userdict add` または Webダッシュボードから登録できます。",
                view=view,
                ephemeral=True,
            )
            return
        lines = [f"• **{w}** → {r}" for w, r in entries[:30]]
        embed = discord.Embed(
            title=f"👤 マイ個人辞書一覧 ({len(entries)}件)",
            description="\n".join(lines),
            color=discord.Color.teal(),
        )
        if len(entries) > 30:
            embed.set_footer(text=f"他 {len(entries) - 30} 件（Webダッシュボードで全件確認・編集可能）")
        view = WebDashboardButtonView(self.bot, label="Webダッシュボードで個人辞書を編集")
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    # --- 単語辞書コマンド (/dict) ---

    dict_group = app_commands.Group(name="dict", description="単語辞書の登録・削除・一覧表示を行います。")

    @dict_group.command(name="add", description="単語とその読み方をサーバー辞書に登録します。")
    @app_commands.describe(word="登録する単語", reading="読み方 (ひらがな・カタカナ等)")
    async def dict_add(self, interaction: discord.Interaction, word: str, reading: str):
        if not await self._require_guild_manage_perm(interaction):
            return

        w = word.strip()
        r = reading.strip()
        if not w or not r:
            await interaction.response.send_message("❌ 単語と読み方を正しく入力してください。", ephemeral=True)
            return

        await self.db.add_dictionary_word(interaction.guild_id, w, r)
        # 単語辞書更新時は当該単語を含むキャッシュのみを選択的パージ
        purged = await self.cache_manager.purge_by_word(w)
        self._trigger_guild_vc_name_precache(interaction.guild_id, changed_words=[w])
        dashboard_url = getattr(self.config, "web_dashboard_url", "http://localhost:8088") or "http://localhost:8088"

        embed = discord.Embed(
            title="📖 辞書登録完了",
            description=f"💡 [Webダッシュボード]({dashboard_url}) からも辞書編集・ユーザー名インポートが可能です。",
            color=discord.Color.green()
        )
        embed.add_field(name="単語", value=w, inline=True)
        embed.add_field(name="読み", value=r, inline=True)
        embed.set_footer(
            text=f"辞書更新に伴い、該当キャッシュ {purged} 件を選択的パージしました。"
        )

        await interaction.response.send_message(embed=embed)

    @dict_group.command(name="delete", description="単語をサーバー辞書から削除します。")
    @app_commands.describe(word="削除する単語")
    async def dict_delete(self, interaction: discord.Interaction, word: str):
        if not await self._require_guild_manage_perm(interaction):
            return

        w = word.strip()
        if not w:
            await interaction.response.send_message("❌ 削除する単語を指定してください。", ephemeral=True)
            return

        dashboard_url = getattr(self.config, "web_dashboard_url", "http://localhost:8088") or "http://localhost:8088"
        deleted = await self.db.delete_dictionary_word(interaction.guild_id, w)
        if deleted:
            # 該当単語を含むキャッシュのみを選択的パージ
            purged = await self.cache_manager.purge_by_word(w)
            self._trigger_guild_vc_name_precache(interaction.guild_id, changed_words=[w])
            embed = discord.Embed(
                title="🗑️ 辞書削除完了",
                description=(
                    f"単語 **「{w}」** をサーバー辞書から削除しました。\n\n"
                    f"💡 [Webダッシュボード]({dashboard_url}) からも辞書編集が可能です。"
                ),
                color=discord.Color.orange()
            )
            embed.set_footer(
                text=f"該当キャッシュ {purged} 件を選択的パージしました。"
            )
            await interaction.response.send_message(embed=embed)
        else:
            await interaction.response.send_message(
                f"⚠️ 単語 **「{w}」** はサーバー辞書に登録されていません。\n"
                f"💡 [Webダッシュボード]({dashboard_url}) で登録状況を確認できます。",
                ephemeral=True
            )

    @dict_group.command(name="list", description="サーバー辞書に登録されている単語一覧を表示します。")
    async def dict_list(self, interaction: discord.Interaction):
        if not interaction.guild_id:
            await interaction.response.send_message("❌ 辞書コマンドはDiscordサーバー内で実行してください。", ephemeral=True)
            return

        dashboard_url = getattr(self.config, "web_dashboard_url", "http://localhost:8088") or "http://localhost:8088"
        words = await self.db.get_dictionary_words(interaction.guild_id)
        if not words:
            view = WebDashboardButtonView(self.bot)
            await interaction.response.send_message(
                f"📖 単語辞書には現在何も登録されていません。\n"
                f"💡 下のボタンからWebダッシュボードを開き、メンバー名の一括インポートや単語登録が可能です。",
                view=view,
                ephemeral=True
            )
            return

        embed = discord.Embed(
            title=f"📖 単語辞書一覧 ({len(words)}件)",
            color=discord.Color.purple()
        )

        # 文字数制限を考慮して最大25件または分割表示
        lines = [f"• **{w}** → {r}" for w, r in words[:25]]
        desc = "\n".join(lines)
        desc += f"\n\n💡 [Webダッシュボード]({dashboard_url}) からも辞書確認・インポートが可能です。"
        embed.description = desc

        if len(words) > 25:
            embed.set_footer(text=f"他 {len(words) - 25} 件（表示上限により省略）")

        view = WebDashboardButtonView(self.bot)
        await interaction.response.send_message(embed=embed, view=view)

    # --- NGワードコマンド (/ng) ---

    ng_group = app_commands.Group(name="ng", description="NGワードの登録・削除・一覧表示を行います。")

    @ng_group.command(name="add", description="NGワードをサーバーに登録します。発言時にピー音に置き換えられます。")
    @app_commands.describe(word="登録するNGワード")
    async def ng_add(self, interaction: discord.Interaction, word: str):
        if not await self._require_guild_manage_perm(interaction):
            return
        w = word.strip()
        if not w:
            await interaction.response.send_message("❌ NGワードを正しく入力してください。", ephemeral=True)
            return

        await self.db.add_ng_word(interaction.guild_id, w)
        # NGワード登録時も当該単語を含むキャッシュを選択的パージ
        purged = await self.cache_manager.purge_by_word(w)
        dashboard_url = getattr(self.config, "web_dashboard_url", "http://localhost:8088") or "http://localhost:8088"

        embed = discord.Embed(
            title="🚫 NGワード登録完了",
            description=(
                f"単語 **「{w}」** をNGワードに登録しました。\n"
                f"今後この単語が使われた発言は、該当部分が自主規制ピー音に置き換えられ、🤫リアクションが付与されます。\n\n"
                f"💡 [Webダッシュボード]({dashboard_url}) からもNGワード管理が可能です。"
            ),
            color=discord.Color.red()
        )
        if purged > 0:
            embed.set_footer(text=f"登録に伴い、該当キャッシュ {purged} 件を選択的パージしました。")

        await interaction.response.send_message(embed=embed)

    @ng_group.command(name="delete", description="NGワードをサーバーから削除します。")
    @app_commands.describe(word="削除するNGワード")
    async def ng_delete(self, interaction: discord.Interaction, word: str):
        if not await self._require_guild_manage_perm(interaction):
            return
        w = word.strip()
        if not w:
            await interaction.response.send_message("❌ 削除するNGワードを指定してください。", ephemeral=True)
            return

        dashboard_url = getattr(self.config, "web_dashboard_url", "http://localhost:8088") or "http://localhost:8088"
        deleted = await self.db.delete_ng_word(interaction.guild_id, w)
        if deleted:
            purged = await self.cache_manager.purge_by_word(w)
            embed = discord.Embed(
                title="🗑️ NGワード削除完了",
                description=(
                    f"NGワード **「{w}」** をサーバーから削除しました。\n\n"
                    f"💡 [Webダッシュボード]({dashboard_url}) からも管理が可能です。"
                ),
                color=discord.Color.orange()
            )
            if purged > 0:
                embed.set_footer(text=f"該当キャッシュ {purged} 件を選択的パージしました。")
            await interaction.response.send_message(embed=embed)
        else:
            await interaction.response.send_message(
                f"⚠️ 単語 **「{w}」** はNGワードに登録されていません。\n"
                f"💡 [Webダッシュボード]({dashboard_url}) で登録状況を確認できます。",
                ephemeral=True
            )

    @ng_group.command(name="list", description="サーバーに登録されているNGワード一覧を表示します。")
    async def ng_list(self, interaction: discord.Interaction):
        if not interaction.guild_id:
            await interaction.response.send_message("❌ NGワードコマンドはDiscordサーバー内で実行してください。", ephemeral=True)
            return

        dashboard_url = getattr(self.config, "web_dashboard_url", "http://localhost:8088") or "http://localhost:8088"
        words = await self.db.get_ng_words(interaction.guild_id)
        if not words:
            await interaction.response.send_message(
                f"🚫 NGワードは現在何も登録されていません。\n"
                f"💡 [Webダッシュボード]({dashboard_url}) からもNGワードの登録・管理が可能です。",
                ephemeral=True
            )
            return

        embed = discord.Embed(
            title=f"🚫 NGワード一覧 ({len(words)}件)",
            color=discord.Color.red()
        )

        lines = [f"• **{w}**" for w in words[:30]]
        desc = "\n".join(lines)
        desc += f"\n\n💡 [Webダッシュボード]({dashboard_url}) からもNGワード確認・追加が可能です。"
        embed.description = desc

        if len(words) > 30:
            embed.set_footer(text=f"他 {len(words) - 30} 件（表示上限により省略）")

        await interaction.response.send_message(embed=embed)

    @ng_group.command(name="preset", description="一般的な標準NGワードプリセット（差別用語・露骨な性的語句等）を一括登録します。")
    async def ng_preset(self, interaction: discord.Interaction):
        if not await self._require_guild_manage_perm(interaction):
            return
        dashboard_url = getattr(self.config, "web_dashboard_url", "http://localhost:8088") or "http://localhost:8088"
        count = await self.db.import_default_ng_words(interaction.guild_id)
        embed = discord.Embed(
            title="📋 標準NGワードプリセット適用完了",
            description=(
                f"標準NGワード {count} 件をサーバーに一括登録しました。\n"
                f"登録された単語は `/ng list` または [Webダッシュボード]({dashboard_url}) から確認・個別削除が可能です。"
            ),
            color=discord.Color.green()
        )
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="info", description="Botの情報、搭載エンジン、各音声モデルの利用規約・クレジット表記を表示します。")
    async def info(self, interaction: discord.Interaction):
        """Bot情報および各TTSモデルのライセンス・規約・クレジット表記を表示"""
        dashboard_url = getattr(self.config, "web_dashboard_url", "http://localhost:8088") or "http://localhost:8088"

        embed = discord.Embed(
            title="ℹ️ Distributed TTS Discord Bot 情報 & 利用規約・クレジット",
            description=(
                "本Botは、複数の音声合成エンジンに対応した読み上げBotです。\n"
                "生成された音声をご利用・配信・公開される際は、各エンジンの**利用規約およびクレジット表記**を必ず遵守してください。"
            ),
            color=discord.Color.blue()
        )

        embed.add_field(
            name="🎙️ 対応している音声合成エンジン",
            value=(
                "• **VOICEVOX**: 33キャラクター / 99スタイル (ローカル / Worker)\n"
                "• **SHAREVOX**: 9キャラクター / 14スタイル (ローカル / Worker)\n"
                "• **COEIROINK**: 公認14キャラ(78スタイル) + MYCOEIROINK(あみたろ・松嘩りすく) (ローカル / Worker)\n"
                "• **OpenJTalk**: 名工大メイ・たくみ・標準男声・ゆっくり風 (ローカル)\n"
                "• **Microsoft Edge TTS**: ニューラル音声 (API キー不要)\n"
                "• **Azure AI Speech**: 東日本リージョンのニューラル音声\n"
                "• **Google Cloud TTS**: 東京リージョン (Neural2/WaveNet/Standard)\n"
                "• **マイボイス / カスタム音声**: 登録した声による合成音声 (Irodori-TTS / Chatterbox)"
            ),
            inline=False
        )

        embed.add_field(
            name="📜 ローカルTTS クレジット表記ルール (必須)",
            value=(
                "ローカルエンジン（VOICEVOX / SHAREVOX / COEIROINK / OpenJTalk）の音声を利用・公開する際は、**クレジット表記が必須**です。\n"
                "• **VOICEVOX**: `VOICEVOX:キャラクター名` ([規約](https://voicevox.hiroshiba.jp/))\n"
                "• **SHAREVOX**: `SHAREVOX:キャラクター名` ([規約](https://sharevox.app/terms))\n"
                "• **COEIROINK**: `COEIROINK:キャラクター名` ([規約](https://coeiroink.com/terms))\n"
                "• **OpenJTalk**: `Open JTalk (名工大 MMDAgent)` ([詳細](http://open-jtalk.sourceforge.net/))\n"
                "*※キャラクターごとに個別規約（商用利用条件等）が異なります。*"
            ),
            inline=False
        )

        embed.add_field(
            name="🌐 クラウドTTS 帰属表記",
            value=(
                "• Powered by Microsoft Azure Speech / Microsoft Edge TTS\n"
                "• Powered by Google Cloud Text-to-Speech"
            ),
            inline=False
        )

        embed.add_field(
            name="🔗 Webダッシュボード & 詳細ヘルプ",
            value=(
                f"全キャラクターの個別利用規約リンク一覧や試聴機能はWebUIに掲載されています。\n"
                f"👉 **[Webダッシュボード（ヘルプ＆規約）]({dashboard_url})**"
            ),
            inline=False
        )

        embed.set_footer(text="マイボイス・カスタム音声の出力には電子透かしが入ります")
        view = WebDashboardButtonView(self.bot)
        await interaction.response.send_message(embed=embed, view=view)

    @app_commands.command(name="help", description="全スラッシュコマンド一覧と便利な使い方を表示します。")
    async def help_cmd(self, interaction: discord.Interaction):
        dashboard_url = getattr(self.config, "web_dashboard_url", "http://localhost:8088") or "http://localhost:8088"
        embed = discord.Embed(
            title="📖 Distributed-TTS-Bot コマンド & 使い方ガイド",
            description=(
                "テキストの読み上げ (TTS) と、早耳 Live による音声認識・翻訳 (STT) に対応した Bot です。\n"
                f"🌐 **[Webダッシュボード]({dashboard_url})** では全話者の試聴・辞書管理・詳細設定が行えます。"
            ),
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name="🔊 VC・再生制御",
            value=(
                "• `/join` — 参加中のVCへBotを呼び出し、このチャンネルを読み上げます\n"
                "• `/leave` — VCからBotを退出させます\n"
                "• `/skip` — 再生中の読み上げを 1 件止めます\n"
                "• `；：` とだけ投稿 — 自分の再生中・順番待ちの読み上げを取り消します（ワードは Web で変更可）"
            ),
            inline=False,
        )
        embed.add_field(
            name="🎙️ 声質・辞書・モデレーション",
            value=(
                "• `/voice` — 声色（話者）・速度・ピッチ・音量を変更します\n"
                "• `/volume` — 自分の読み上げ音量を設定します\n"
                "• `/userdict add|delete|list` — **あなた個人の専用単語辞書**を管理します\n"
                "• `/dict add|delete|list` — サーバー共有の単語辞書（変更は管理者/指定ロール）\n"
                "• `/ng add|delete|list|preset` — NGワードのピー音置換設定（変更は管理者/指定ロール）\n"
                "• 効果音に置き換える言葉は、Web の「辞書・NGワード・効果音」で確認・登録できます（登録は管理者/指定ロール）\n"
                "• `/ignore list|add|delete|set|reset` — 読み上げスキップ開始文字（既定 `;`）の設定\n"
                "• 💡 発言に **❌ リアクション** を付けると AI が誤読箇所を推論しワンクリック登録を提案します"
            ),
            inline=False,
        )
        embed.add_field(
            name="🧬 マイボイス（自分の声での読み上げ）",
            value=(
                "• `/myvoice consent|status|delete` — 同意・状態の確認・全データの削除\n"
                "• `/myvoice enroll|autocollect|candidates|activate` — 録音・自動収集・候補の確認・有効化\n"
                "• `/myvoice laugh|report` — 笑い声の切り替え・不適切な利用の通報\n"
                "• `（小声）` `（叫び）` `（早口）` `（ゆっくり）` `（眠い）` `（泣）` `（棒）` — 投稿に書くと、その部分の話し方が変わります"
            ),
            inline=False,
        )
        embed.add_field(
            name="🌍 リアルタイム音声認識 (STT) & 多言語翻訳",
            value=(
                "• `/stt start|stop|status` — VC音声のリアルタイム文字起こし・翻訳・ゲームPC連携\n"
                "• `/translate status|set` — 投稿チャットの双方向自動翻訳リプライ設定"
            ),
            inline=False,
        )
        embed.add_field(
            name="🚨 防災速報・クレジット情報",
            value=(
                "• `/disaster status|test|set` — 緊急地震速報・津波・気象警報の割り込み速報設定\n"
                "• `/info` — 搭載エンジン一覧・キャラクター利用規約・クレジット表記"
            ),
            inline=False,
        )
        view = WebDashboardButtonView(self.bot, label="Webダッシュボードを開く")
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    # --- 防災速報コマンドグループ ---
    disaster_group = app_commands.Group(name="disaster", description="防災速報（地震・津波・気象警報）の設定・テスト")

    @disaster_group.command(name="status", description="このサーバーでの防災速報（地震・津波・気象警報）の設定を確認します。")
    async def disaster_status(self, interaction: discord.Interaction):
        if not interaction.guild:
            await interaction.response.send_message("❌ サーバー内で実行してください。", ephemeral=True)
            return

        settings = await self.db.get_guild_settings(interaction.guild_id, self.config)
        enabled = bool(settings.get("disaster_alert_enabled", 1))
        min_scale = int(settings.get("disaster_min_scale", 30))
        scale_name = format_scale_name(min_scale)
        pref = settings.get("disaster_pref_filter", "").strip() or "全国（絞り込みなし）"
        weather = bool(settings.get("disaster_alert_weather", 1))
        vol_pct = int(float(settings.get("disaster_volume", 1.0) if settings.get("disaster_volume") is not None else 1.0) * 100)

        embed = discord.Embed(
            title="🚨 防災速報（地震・津波・気象警報）設定状況",
            description="現在Botが接続しているVCおよびペアテキストチャンネルへ速報を配信します。",
            color=discord.Color.green() if enabled else discord.Color.greyple()
        )
        embed.add_field(name="速報配信機能", value="**有効 (ON)** ✅" if enabled else "**無効 (OFF)** ❌", inline=True)
        embed.add_field(name="地震通知の最小震度", value=f"**{scale_name}** 以上", inline=True)
        embed.add_field(name="速報読み上げ音量", value=f"**{vol_pct}%**", inline=True)
        embed.add_field(name="気象警報・特別警報", value="**通知する** ✅" if weather else "**通知しない** ❌", inline=True)
        embed.add_field(name="対象地域フィルター", value=f"`{pref}`", inline=False)
        embed.set_footer(text="緊急地震速報 (EEW) および 津波警報 は命に関わるため設定に関わらず最優先配信されます。")

        await interaction.response.send_message(embed=embed, ephemeral=True)

    @disaster_group.command(name="test", description="防災速報の動作テストを行います（現在参加中のVCとチャンネルに配信）。")
    @app_commands.describe(
        alert_type="テストする速報の種類 (earthquake: 地震, weather: 気象警報)"
    )
    @app_commands.choices(alert_type=[
        app_commands.Choice(name="地震速報テスト (震度4)", value="earthquake"),
        app_commands.Choice(name="気象警報テスト (大雨・洪水)", value="weather")
    ])
    async def disaster_test(self, interaction: discord.Interaction, alert_type: str = "earthquake"):
        if not await self._require_guild_manage_perm(interaction):
            return

        if not self.disaster_service:
            await interaction.response.send_message("⚠️ 防災速報サービスが初期化されていません。", ephemeral=True)
            return

        await interaction.response.send_message("🚀 防災速報テストを発信します...", ephemeral=True)
        await self.disaster_service.trigger_test_alert(interaction.guild_id, alert_type=alert_type)

    @disaster_group.command(name="set", description="防災速報の設定を変更します（管理者専用）。")
    @app_commands.describe(
        enabled="速報配信を有効にするか",
        min_scale="地震通知の最小震度 (10: 震度1, 20: 震度2, 30: 震度3, 40: 震度4)",
        pref_filter="対象都道府県（空文字で全国、カンマ区切りで複数可 例: 東京都,神奈川県）",
        weather_alert="気象警報・特別警報を通知するか",
        volume="速報読み上げ音量 (0〜200%, デフォルト: 100%)"
    )
    async def disaster_set(
        self,
        interaction: discord.Interaction,
        enabled: Optional[bool] = None,
        min_scale: Optional[int] = None,
        pref_filter: Optional[str] = None,
        weather_alert: Optional[bool] = None,
        volume: Optional[app_commands.Range[int, 0, 200]] = None
    ):
        if not await self._require_guild_manage_perm(interaction):
            return

        update_kwargs = {}
        if enabled is not None:
            update_kwargs["disaster_alert_enabled"] = 1 if enabled else 0
        if min_scale is not None:
            if min_scale not in [10, 20, 30, 40, 45, 50]:
                await interaction.response.send_message("❌ 最小震度は 10(震度1), 20(震度2), 30(震度3), 40(震度4) のいずれかで指定してください。", ephemeral=True)
                return
            update_kwargs["disaster_min_scale"] = min_scale
        if pref_filter is not None:
            update_kwargs["disaster_pref_filter"] = pref_filter.strip()
        if weather_alert is not None:
            update_kwargs["disaster_alert_weather"] = 1 if weather_alert else 0
        if volume is not None:
            update_kwargs["disaster_volume"] = max(0.0, min(2.0, float(volume) / 100.0))

        if not update_kwargs:
            await interaction.response.send_message("⚠️ 変更する設定項目を指定してください。", ephemeral=True)
            return

        await self.db.update_guild_settings(interaction.guild_id, **update_kwargs)
        await interaction.response.send_message("✅ 防災速報の設定を更新しました！ `/disaster status` で確認できます。", ephemeral=True)

    @app_commands.command(name="reload", description="【システム最高管理者専用】設定ファイル (config.yaml / .env) を安全にホットリロードします。")
    async def reload_cmd(self, interaction: discord.Interaction):
        if not await self._require_system_admin_perm(interaction):
            return

        await interaction.response.defer(ephemeral=True)
        try:
            reload_config(self.config)
            if self.db:
                try:
                    creds = await self.db.get_all_credentials()
                    bots = await self.db.get_bot_tokens()
                    self.config.apply_db_credentials(creds, bots)
                except Exception as ce:
                    logger.warning(f"Failed to reapply DB credentials on /reload: {ce}")
                if hasattr(self.db, "invalidate_guild_cache"):
                    self.db.invalidate_guild_cache()
                if hasattr(self.db, "invalidate_user_cache"):
                    self.db.invalidate_user_cache()
            tts_mgr = getattr(self.bot, "tts_manager", None) or getattr(self.vc_handler, "tts_manager", None)
            if tts_mgr:
                if hasattr(tts_mgr, "load_cached_voices"):
                    tts_mgr.load_cached_voices()
                if hasattr(tts_mgr, "reload_cloud_credentials"):
                    tts_mgr.reload_cloud_credentials(
                        azure_key=self.config.azure_speech_key,
                        azure_region=self.config.azure_speech_region,
                        google_json=self.config.google_credentials_json,
                        google_api_key=self.config.google_api_key,
                    )
                if hasattr(tts_mgr, "reload_nodes"):
                    tts_mgr.reload_nodes()

            logger.info(f"Configuration safely reloaded by system admin {interaction.user} (ID: {interaction.user.id})")
            await interaction.followup.send("✅ 設定（config.yaml / .env / DB認証情報 / ローカル話者）を安全にホットリロードしました！", ephemeral=True)
        except Exception as e:
            logger.error(f"Failed to reload config via Discord command: {e}")
            await interaction.followup.send(f"❌ 設定のリロードに失敗しました: {e}", ephemeral=True)

    # --- 読み上げ除外プレフィックス設定 (/ignore) ---
    ignore_group = app_commands.Group(name="ignore", description="特定の文字から始まるテキストの読み上げ除外設定")

    @ignore_group.command(name="list", description="このサーバーで読み上げを行わないプレフィックス（開始文字）の一覧を表示します。")
    async def ignore_list(self, interaction: discord.Interaction):
        if not interaction.guild_id:
            await interaction.response.send_message("❌ サーバー内で実行してください。", ephemeral=True)
            return

        settings = await self.db.get_guild_settings(interaction.guild_id, self.config)
        prefixes = settings.get("ignore_prefixes", [";", "；"])
        dashboard_url = getattr(self.config, "web_dashboard_url", "http://localhost:8088") or "http://localhost:8088"

        embed = discord.Embed(
            title="🚫 読み上げ除外プレフィックス設定状況",
            description="これらの文字・記号から始まるメッセージは、読み上げを行わずにスキップされます。",
            color=discord.Color.blue()
        )
        if prefixes:
            items_str = " ".join([f"`{p}`" for p in prefixes])
            embed.add_field(name=f"登録済みプレフィックス ({len(prefixes)}件)", value=items_str, inline=False)
        else:
            embed.add_field(name="登録済みプレフィックス", value="*(なし - 全てのメッセージが読み上げられます)*", inline=False)

        embed.add_field(
            name="💡 コマンド一覧",
            value=(
                "• 追加: `/ignore add prefix:;`\n"
                "• 削除: `/ignore delete prefix:;`\n"
                "• 一括設定: `/ignore set prefixes:; , ； , //`\n"
                "• 初期化: `/ignore reset`\n"
                f"• WebUI: **[Webダッシュボード]({dashboard_url})** からも設定可能"
            ),
            inline=False
        )
        await interaction.response.send_message(embed=embed)

    @ignore_group.command(name="add", description="読み上げを除外する開始文字・記号を追加します（管理者専用）。")
    @app_commands.describe(prefix="除外する開始文字（例: ; や // など）")
    async def ignore_add(self, interaction: discord.Interaction, prefix: str):
        if not await self._require_guild_manage_perm(interaction):
            return
        settings = await self.db.get_guild_settings(interaction.guild_id, self.config)

        p = prefix.strip()
        if not p:
            await interaction.response.send_message("❌ 有効なプレフィックス文字を入力してください。", ephemeral=True)
            return
        if len(p) > 20:
            await interaction.response.send_message("❌ プレフィックスは最大20文字までです。", ephemeral=True)
            return

        current_prefixes = list(settings.get("ignore_prefixes", [";", "；"]))
        if p in current_prefixes:
            await interaction.response.send_message(f"⚠️ `{p}` は既に除外プレフィックスに登録されています。", ephemeral=True)
            return

        current_prefixes.append(p)
        await self.db.update_guild_settings(interaction.guild_id, ignore_prefixes=current_prefixes)

        items_str = " ".join([f"`{x}`" for x in current_prefixes])
        embed = discord.Embed(
            title="✅ 読み上げ除外プレフィックスを追加しました",
            description=f"メッセージの先頭が `{p}` で始まる場合は読み上げをスキップします。",
            color=discord.Color.green()
        )
        embed.add_field(name="現在の登録一覧", value=items_str, inline=False)
        await interaction.response.send_message(embed=embed)

    @ignore_group.command(name="delete", description="読み上げを除外する開始文字・記号を削除します（管理者専用）。")
    @app_commands.describe(prefix="削除する開始文字")
    async def ignore_delete(self, interaction: discord.Interaction, prefix: str):
        if not await self._require_guild_manage_perm(interaction):
            return
        settings = await self.db.get_guild_settings(interaction.guild_id, self.config)

        p = prefix.strip()
        current_prefixes = list(settings.get("ignore_prefixes", [";", "；"]))
        if p not in current_prefixes:
            await interaction.response.send_message(f"❌ `{p}` は除外プレフィックスに登録されていません。", ephemeral=True)
            return

        current_prefixes.remove(p)
        await self.db.update_guild_settings(interaction.guild_id, ignore_prefixes=current_prefixes)

        items_str = " ".join([f"`{x}`" for x in current_prefixes]) if current_prefixes else "*(なし)*"
        embed = discord.Embed(
            title="🗑️ 読み上げ除外プレフィックスを削除しました",
            description=f"`{p}` を除外リストから削除しました。",
            color=discord.Color.orange()
        )
        embed.add_field(name="現在の登録一覧", value=items_str, inline=False)
        await interaction.response.send_message(embed=embed)

    @ignore_group.command(name="set", description="読み上げを除外するプレフィックスを一括設定します（管理者専用）。")
    @app_commands.describe(prefixes="カンマや空白で区切って複数指定（例: ; , ； , //）。空にする場合は「none」")
    async def ignore_set(self, interaction: discord.Interaction, prefixes: str):
        if not await self._require_guild_manage_perm(interaction):
            return

        raw = prefixes.strip()
        if raw.lower() in ("none", "なし", "クリア", "clear"):
            new_prefixes = []
        else:
            parts = [p.strip() for p in re.split(r'[,、\s]+', raw) if p.strip()]
            new_prefixes = []
            for p in parts:
                if p not in new_prefixes:
                    new_prefixes.append(p[:20])

        await self.db.update_guild_settings(interaction.guild_id, ignore_prefixes=new_prefixes)
        items_str = " ".join([f"`{x}`" for x in new_prefixes]) if new_prefixes else "*(なし)*"
        embed = discord.Embed(
            title="✅ 読み上げ除外プレフィックスを一括更新しました",
            color=discord.Color.green()
        )
        embed.add_field(name="現在の登録一覧", value=items_str, inline=False)
        await interaction.response.send_message(embed=embed)

    @ignore_group.command(name="reset", description="読み上げ除外プレフィックスを初期設定（; と ；）にリセットします（管理者専用）。")
    async def ignore_reset(self, interaction: discord.Interaction):
        if not await self._require_guild_manage_perm(interaction):
            return

        default_prefixes = [";", "；"]
        await self.db.update_guild_settings(interaction.guild_id, ignore_prefixes=default_prefixes)
        items_str = " ".join([f"`{x}`" for x in default_prefixes])
        embed = discord.Embed(
            title="🔄 読み上げ除外プレフィックスを初期化しました",
            description="初期値（セミコロン「;」「；」）にリセットしました。",
            color=discord.Color.green()
        )
        embed.add_field(name="現在の登録一覧", value=items_str, inline=False)
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="alert_test", description="【Bot管理者専用】指定した分類のエラー検知DM通知をテスト送信します。")
    @app_commands.describe(target="テスト通知する障害分類を選択してください")
    @app_commands.choices(target=[
        app_commands.Choice(name="🤖 Bot本体のエラー", value="bot"),
        app_commands.Choice(name="🎙️ Masterエンジンのエラー", value="master_engine"),
        app_commands.Choice(name="🖥️ Workerノードのエラー", value="worker"),
        app_commands.Choice(name="⚡ Workerエンジンのエラー", value="worker_engine"),
    ])
    async def alert_test(self, interaction: discord.Interaction, target: str):
        if not await self._require_system_admin_perm(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        test_cases = {
            "bot": {
                "title": "[テスト] Bot内部例外の検知",
                "message": "これはBot本体エラー検知のテスト通知です。未処理の例外やイベントエラー、DB接続障害などが検知された際に即座に送信されます。",
                "category": CATEGORY_BOT,
                "severity": SEVERITY_ERROR,
                "details": "Traceback (most recent call last):\n  File \"src/main.py\", line 42, in test_fn\n    raise RuntimeError('Bot internal test exception')"
            },
            "master_engine": {
                "title": "[テスト] Masterエンジン障害の検知",
                "message": "これはMaster自機エンジンのエラー検知テスト通知です。VOICEVOX/SHAREVOX/COEIROINKの応答不能やタイムアウト、Edge-TTSへの退避時に送信されます。",
                "category": CATEGORY_MASTER_ENGINE,
                "severity": SEVERITY_ERROR,
                "node_name": "Master (自機)",
                "engine_name": "VOICEVOX",
                "details": "TTSConnectionError: VOICEVOX synthesis timed out on http://voicevox:50021 after 10.0s"
            },
            "worker": {
                "title": "[テスト] Workerノード途絶の検知",
                "message": "これはWorkerノードエラー検知のテスト通知です。分散Workerマシンからのハートビート途絶やオフライン化、完全再構成失敗時に送信されます。",
                "category": CATEGORY_WORKER,
                "severity": SEVERITY_WARNING,
                "node_name": "GPU-Worker-01 (RTX 3090)",
                "engine_name": "WorkerAgent",
                "details": "HeartbeatTimeout: No heartbeat received from worker_GPU-01 for 68.4s (> 65s)"
            },
            "worker_engine": {
                "title": "[テスト] Workerエンジン障害・隔離の検知",
                "message": "これはWorker上のTTSエンジン障害検知のテスト通知です。外部GPUノード上のVOICEVOX/SHAREVOX/COEIROINKの推論失敗時に送信されます。",
                "category": CATEGORY_WORKER_ENGINE,
                "severity": SEVERITY_ERROR,
                "node_name": "Compute-Worker-02",
                "engine_name": "COEIROINK",
                "details": "aiohttp.ClientResponseError: 500, message='Internal Server Error during inference query'"
            }
        }

        tc = test_cases.get(target, test_cases["bot"])
        success = await alert_service.send_alert(
            title=tc["title"],
            message=tc["message"],
            category=tc["category"],
            severity=tc["severity"],
            node_name=tc.get("node_name"),
            engine_name=tc.get("engine_name"),
            details=tc.get("details"),
            cooldown_seconds=0.0
        )

        if success:
            await interaction.followup.send(f"✅ 管理者DMへ `{tc['category']}` のテスト通知を送信しました！DMをご確認ください。", ephemeral=True)
        else:
            await interaction.followup.send(f"❌ 管理者DMへの送信に失敗しました。Botコンソールログを確認してください。", ephemeral=True)

    # ========================================================
    # 🎙️ 早耳 Live (Hayamimi) リアルタイム音声認識 (STT) ＆ 翻訳コマンド
    # ========================================================
    stt_group = app_commands.Group(name="stt", description="早耳 Live (Hayamimi) リアルタイム音声認識 ＆ 多言語翻訳")

    @stt_group.command(name="start", description="VC音声のリアルタイム文字起こし・翻訳を開始します。")
    @app_commands.describe(
        target="字幕化する対象メンバー (未指定で実行者自身 / all_members有効時は無視)",
        all_members="VC内の全メンバーを対象にするか (True: 全員, False: targetまたは実行者)",
        trans_langs="第1リアルタイム翻訳先言語 (未指定時はWebUI既定値を使用)",
        trans_lang_2="第2リアルタイム翻訳先言語 (任意・2言語同時翻訳用)",
        output="字幕の出力先 (both: 聞き専＋ゲームPC, channel: 聞き専のみ, game: ゲームPCのみ)",
        channel="出力先のテキストチャンネル (未指定でVC紐付けチャンネルまたは実行チャンネル)"
    )
    @app_commands.choices(
        trans_langs=_STT_LANG_1_CHOICES,
        trans_lang_2=_STT_LANG_2_CHOICES,
        output=[
            app_commands.Choice(name="聞き専チャンネル ＋ ゲームPC (両方)", value="both"),
            app_commands.Choice(name="聞き専チャンネルのみ", value="channel"),
            app_commands.Choice(name="ゲームPCのみ (Discordチャット無投稿)", value="game"),
        ]
    )
    async def stt_start(
        self,
        interaction: discord.Interaction,
        target: Optional[discord.Member] = None,
        all_members: Optional[bool] = False,
        trans_langs: Optional[str] = None,
        trans_lang_2: Optional[str] = None,
        output: Optional[str] = "both",
        channel: Optional[discord.TextChannel] = None,
    ) -> None:
        if not interaction.guild:
            await interaction.response.send_message("❌ このコマンドはサーバー内でのみ使用できます。", ephemeral=True)
            return

        # マルチBotプール対応: 該当VCまたはテキストチャンネルに接続中のBotを検索
        target_bot = None
        target_guild = None
        vc = None
        assigned_bot_idx = 1

        if self.bot_pool:
            if isinstance(interaction.user, discord.Member) and interaction.user.voice and interaction.user.voice.channel:
                found = self.bot_pool.find_connected_bot_in_vc(interaction.guild_id, interaction.user.voice.channel.id)
                if found:
                    assigned_bot_idx, target_bot = found
            if not target_bot:
                found = self.bot_pool.find_bot_for_text_channel(interaction.guild_id, interaction.channel_id)
                if found:
                    assigned_bot_idx, target_bot = found
            if not target_bot:
                for b_idx, b in self.bot_pool.bots.items():
                    g = b.get_guild(interaction.guild_id)
                    if g and g.voice_client and g.voice_client.is_connected():
                        assigned_bot_idx = b_idx
                        target_bot = b
                        target_guild = g
                        vc = g.voice_client
                        break

        if not target_bot:
            target_bot = self.bot

        if not target_guild:
            target_guild = target_bot.get_guild(interaction.guild_id)
        if not vc and target_guild:
            vc = target_guild.voice_client

        if not vc or not vc.is_connected():
            await interaction.response.send_message(
                "❌ Bot がボイスチャンネルに接続していません。先に `/join` で接続してください。",
                ephemeral=True
            )
            return

        from src.stt.manager import STTManager
        stt_mgr = STTManager.get_instance()
        if not stt_mgr:
            stt_mgr = STTManager(self.bot, self.db, self.config)

        gateway_url = getattr(self.config, "hayamimi_ws_url", "").strip()
        if not gateway_url:
            await interaction.response.send_message(
                "⚠️ **早耳 Live Gateway URL が設定されていません。**\n"
                "WebUI の「🔑 API・外部サービス連携設定」タブから `HAYAMIMI_WS_URL` を設定してください。",
                ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=False)

        # ターゲット話者の決定
        target_set = set()
        target_desc = ""
        if all_members:
            target_set = set()  # 空集合は全員 (All)
            target_desc = "👥 VC内の全員 (All - 最大8人)"
        elif target:
            target_set.add(target.id)
            target_desc = f"{target.mention} (特定話者)"
        else:
            # target 未指定かつ all_members=False 時はコマンド実行者自身
            target_set.add(interaction.user.id)
            target_desc = f"{interaction.user.mention} (コマンド実行者)"

        # 出力先チャンネルの決定
        text_channel_id = None
        if output in ("both", "channel"):
            if channel is not None:
                text_channel_id = channel.id
            else:
                target_vc_cog = target_bot.get_cog("VCHandlerCog") or self.vc_handler
                state = target_vc_cog.get_guild_state(interaction.guild.id)
                text_channel_id = state.bound_text_channel_id or interaction.channel.id

        langs = resolve_stt_trans_langs(
            trans_langs,
            trans_lang_2,
            getattr(self.config, "hayamimi_trans_langs", "")
        )
        success = await stt_mgr.start_stt(
            guild=target_guild,
            text_channel_id=text_channel_id,
            target_user_ids=target_set,
            trans_langs=langs,
            voice_client=vc,
            bot_client=target_bot,
            bot_index=assigned_bot_idx,
        )

        if success:
            embed = discord.Embed(
                title="🎙️ 早耳 Live 音声認識 (STT) を開始しました",
                color=0x2ecc71,
                description="VC 内の発話をリアルタイムで文字起こしし、テキストとして出力します。"
            )
            embed.add_field(name="🎯 対象話者", value=target_desc, inline=True)
            embed.add_field(name="🤖 担当Bot", value=f"Bot {assigned_bot_idx}号機", inline=True)
            embed.add_field(name="🌐 早耳 Gateway", value=f"`{gateway_url}`", inline=True)
            if langs:
                embed.add_field(name="🌍 リアルタイム翻訳", value=f"`{langs}`", inline=True)

            ch_mention = f"<#{text_channel_id}>" if text_channel_id else "なし"
            out_text = (
                f"聞き専 ({ch_mention}) ＋ ゲームPC"
                if output == "both"
                else (f"聞き専のみ ({ch_mention})" if output == "channel" else "ゲームPCのみ")
            )
            embed.add_field(name="📤 出力先", value=out_text, inline=True)

            if output in ("both", "game"):
                embed.add_field(
                    name="🎮 ゲームPC自動入力ツール",
                    value="ゲーム画面へ自動貼り付け＆Enter送信を行う場合、PCで以下から `run.bat` を実行してください：\n"
                          f"📥 [run.bat ダウンロード]({self.config.web_dashboard_url}/stt/run.bat)",
                    inline=False
                )

            embed.set_footer(text="停止するには /stt stop を実行してください")
            await interaction.followup.send(embed=embed)
        else:
            await interaction.followup.send(
                "❌ 早耳 Live STT の開始に失敗しました。Gateway への接続状況やログを確認してください。",
                ephemeral=True
            )

    def _resolve_stt_bot_index(self, interaction: discord.Interaction) -> Optional[int]:
        """コマンド実行者の参加VCまたはテキストチャンネルに紐付くBot号機番号を特定"""
        if not self.bot_pool or not interaction.guild:
            return None
        if isinstance(interaction.user, discord.Member) and interaction.user.voice and interaction.user.voice.channel:
            found = self.bot_pool.find_connected_bot_in_vc(interaction.guild.id, interaction.user.voice.channel.id)
            if found:
                return found[0]
        if hasattr(self.bot_pool, "bots"):
            for b_idx, b_inst in self.bot_pool.bots.items():
                b_cog = b_inst.get_cog("VCHandlerCog")
                st = b_cog.guild_states.get(interaction.guild.id) if (b_cog and hasattr(b_cog, "guild_states")) else None
                if st and st.bound_text_channel_id == interaction.channel_id:
                    return b_idx
        return None

    @stt_group.command(name="stop", description="VC音声のリアルタイム文字起こし・翻訳を終了します。")
    async def stt_stop(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            await interaction.response.send_message("❌ このコマンドはサーバー内でのみ使用できます。", ephemeral=True)
            return

        from src.stt.manager import STTManager
        stt_mgr = STTManager.get_instance()
        target_bot_idx = self._resolve_stt_bot_index(interaction)
        if not stt_mgr or not stt_mgr.is_active(interaction.guild.id, bot_index=target_bot_idx):
            await interaction.response.send_message("ℹ️ 対象のボイスチャンネルでは STT 音声認識は稼働していません。", ephemeral=True)
            return

        await stt_mgr.stop_stt(interaction.guild.id, bot_index=target_bot_idx)
        await interaction.response.send_message("🛑 早耳 Live 音声認識 (STT) を停止しました。")

    @stt_group.command(name="status", description="リアルタイム音声認識の稼働状況を表示します。")
    async def stt_status(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            await interaction.response.send_message("❌ このコマンドはサーバー内でのみ使用できます。", ephemeral=True)
            return

        from src.stt.manager import STTManager
        stt_mgr = STTManager.get_instance()
        target_bot_idx = self._resolve_stt_bot_index(interaction)
        is_active = bool(stt_mgr and stt_mgr.is_active(interaction.guild.id, bot_index=target_bot_idx))

        embed = discord.Embed(
            title="🎙️ 早耳 Live STT 稼働ステータス",
            color=0x3498db if is_active else 0x95a5a6
        )
        embed.add_field(name="状態", value="🟢 稼働中 (Active)" if is_active else "⚪ 停止中 (Idle)", inline=True)
        embed.add_field(name="早耳 Gateway", value=f"`{getattr(self.config, 'hayamimi_ws_url', '未設定')}`", inline=True)
        embed.add_field(name="ASR モデル", value=getattr(self.config, "hayamimi_model", "reazon"), inline=True)
        embed.add_field(name="Discord 連投抑制バッファ", value=f"{getattr(self.config, 'hayamimi_buffer_seconds', 1.0)} 秒", inline=True)
        embed.add_field(name="最大同時話者数", value=f"{getattr(self.config, 'hayamimi_max_speakers', 8)} 人", inline=True)

        if is_active and stt_mgr:
            receiver, dispatcher = stt_mgr.get_session_pair(interaction.guild.id, bot_index=target_bot_idx)
            if receiver:
                speakers = len(receiver._sessions)
                embed.add_field(name="現在接続中の話者セッション", value=f"{speakers} 名", inline=True)
                targets = "全員 (All)" if not receiver.target_user_ids else ", ".join(f"<@{u}>" for u in receiver.target_user_ids)
                embed.add_field(name="🎯 対象話者", value=targets, inline=True)
                active_langs = getattr(receiver, "trans_langs", "") or "翻訳なし"
                embed.add_field(name="🌍 リアルタイム翻訳", value=f"`{active_langs}`", inline=True)
            if dispatcher:
                ch_str = f"<#{dispatcher.text_channel_id}> (`{dispatcher.text_channel_id}`)" if dispatcher.text_channel_id else "ゲームPCのみ (Discord出力なし)"
                embed.add_field(name="📤 出力先テキストCh", value=ch_str, inline=True)

        await interaction.response.send_message(embed=embed, ephemeral=True)

    # --- 読み上げチャンネル投稿テキスト自動翻訳表示設定 (/translate) ---
    translate_group = app_commands.Group(
        name="translate",
        description="読み上げチャンネルに投稿されたテキストの自動翻訳表示を設定・確認します。"
    )

    @translate_group.command(name="status", description="このサーバーの投稿テキスト自動翻訳設定を確認します。")
    async def translate_status(self, interaction: discord.Interaction) -> None:
        if not interaction.guild_id:
            await interaction.response.send_message("❌ サーバー内で実行してください。", ephemeral=True)
            return

        settings = await self.db.get_guild_settings(interaction.guild_id, self.config)
        enabled = bool(settings.get("tts_translate_enabled", 0))
        target_lang = normalize_hayamimi_lang(settings.get("tts_translate_lang"), default="en")
        lang_label = HAYAMIMI_LANGUAGE_LABELS.get(target_lang, target_lang)

        embed = discord.Embed(
            title="🌐 読み上げチャンネル 自動翻訳表示設定",
            description=(
                "テキストの読み上げ（日本語音声）はそのままに、投稿メッセージの下へ翻訳結果をリプライ表示します。\n"
                "外国語で投稿された場合は自動で判定し、日本語へ翻訳して表示します。"
            ),
            color=discord.Color.green() if enabled else discord.Color.greyple()
        )
        embed.add_field(name="翻訳表示機能 (サーバー全体)", value="**有効 (ON)** ✅" if enabled else "**無効 (OFF)** ❌", inline=True)
        embed.add_field(name="日本語投稿時の翻訳先言語", value=f"`{target_lang}` — {lang_label}", inline=True)

        pair_lines = []
        for p in (settings.get("auto_join_pairs") or []):
            if isinstance(p, dict) and p.get("translate_enabled"):
                tid = p.get("text_id")
                plang = normalize_hayamimi_lang(p.get("translate_lang"), default="en")
                plabel = HAYAMIMI_LANGUAGE_LABELS.get(plang, plang)
                pair_lines.append(f"• <#{tid}> → `{plang}` ({plabel}) ＆ 多言語は日本語訳読み上げ")
        if pair_lines:
            embed.add_field(
                name="🔗 自動参加ペア別 翻訳モード有効チャンネル",
                value="\n".join(pair_lines),
                inline=False,
            )

        embed.set_footer(text="設定を変更するには /translate set または WebUI の自動参加ペアリング設定から変更できます")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @translate_group.command(name="set", description="読み上げチャンネル投稿テキストの自動翻訳表示を設定します（管理者専用）。")
    @app_commands.describe(
        enabled="自動翻訳表示を有効にするか (True: 有効, False: 無効)",
        target_lang="日本語投稿時の翻訳先言語 (他言語の投稿は自動で日本語に翻訳されます)"
    )
    @app_commands.choices(target_lang=_TTS_TRANSLATE_LANG_CHOICES)
    async def translate_set(
        self,
        interaction: discord.Interaction,
        enabled: Optional[bool] = None,
        target_lang: Optional[str] = None,
    ) -> None:
        if not await self._require_guild_manage_perm(interaction):
            return

        if enabled is None and target_lang is None:
            await interaction.response.send_message(
                "⚠️ `enabled`（有効/無効）または `target_lang`（翻訳先言語）のいずれかを指定してください。",
                ephemeral=True
            )
            return

        update_kwargs: Dict[str, Any] = {}
        if enabled is not None:
            update_kwargs["tts_translate_enabled"] = 1 if enabled else 0
        if target_lang is not None:
            update_kwargs["tts_translate_lang"] = normalize_hayamimi_lang(target_lang, default="en")

        updated = await self.db.update_guild_settings(interaction.guild_id, **update_kwargs)
        cur_enabled = bool(updated.get("tts_translate_enabled", 0))
        cur_lang = normalize_hayamimi_lang(updated.get("tts_translate_lang"), default="en")
        lang_label = HAYAMIMI_LANGUAGE_LABELS.get(cur_lang, cur_lang)

        status_str = "**有効 (ON)** ✅" if cur_enabled else "**無効 (OFF)** ❌"
        hint = ""
        if not cur_enabled and target_lang is not None and enabled is None:
            hint = "\nℹ️ 現在この機能は無効 (OFF) です。動作させるには `/translate set enabled:True` を実行してください。"

        await interaction.response.send_message(
            f"✅ **自動翻訳表示設定を更新しました**\n"
            f"• 状態: {status_str}\n"
            f"• 日本語投稿時の翻訳先言語: `{cur_lang}` ({lang_label}){hint}",
            ephemeral=True
        )

    # ============================================================
    # 本人限定ボイスクローン (/myvoice) コマンド群
    # ============================================================

    myvoice_group = app_commands.Group(
        name="myvoice",
        description="本人限定ボイスクローン (合成音声) の同意・録音・状態・削除・通報を管理します。",
    )

    def _vc_data_dir(self) -> str:
        data_dir = getattr(self.config, "data_dir", None)
        if data_dir:
            return str(data_dir)
        return str(Path(getattr(self.config, "db_path", "data/bot.db")).parent)

    async def _vc_defer(self, interaction: discord.Interaction) -> bool:
        resp = getattr(interaction, "response", None)
        if resp is not None and hasattr(resp, "defer"):
            try:
                await resp.defer(ephemeral=True)
                return True
            except Exception:
                return False
        return False

    async def _vc_reply(self, interaction: discord.Interaction, content: str, deferred: bool = False) -> None:
        if deferred and getattr(interaction, "followup", None) is not None and hasattr(interaction.followup, "send"):
            await interaction.followup.send(content, ephemeral=True)
        else:
            await interaction.response.send_message(content, ephemeral=True)

    @staticmethod
    def _resolve_cog_guild(cog: Any, guild: discord.Guild) -> discord.Guild:
        bot = getattr(cog, "bot", None)
        if bot is not None and hasattr(bot, "get_guild"):
            g = bot.get_guild(guild.id)
            if g is not None:
                return g
        return guild

    @myvoice_group.command(name="consent", description="本人限定ボイスクローン利用・音声収集に同意します。")
    @app_commands.describe(auto_collect="VCでの自動収集を有効にするか (Falseなら /myvoice enroll のみ)")
    async def myvoice_consent(self, interaction: discord.Interaction, auto_collect: bool = True) -> None:
        deferred = await self._vc_defer(interaction)
        crypto = VoiceCloneCrypto(data_dir=self._vc_data_dir())
        if not crypto.is_enabled():
            await self._vc_reply(
                interaction,
                "⚠️ 現在このサーバーではボイスクローン機能が無効です（管理者が暗号鍵を設定すると有効になります）。",
                deferred=deferred,
            )
            return
        uid = interaction.user.id
        existing = await self.db.get_voice_clone_profile(uid) if hasattr(self.db, "get_voice_clone_profile") else None
        if existing and existing.get("status") in ("collecting", "pending_approval", "active") and existing.get("wrapped_dek"):
            await self._vc_reply(
                interaction,
                "ℹ️ 既に同意済みです（現在の状態: `" + str(existing.get("status")) + "`）。\n"
                "最初から作り直す場合は、先に `/myvoice delete` を実行してください。",
                deferred=deferred,
            )
            return
        if existing and existing.get("status") == "revoked":
            await purge_user_voice_clone_all(
                self.db,
                self.cache_manager,
                self._vc_data_dir(),
                uid,
                fallback_speaker=self.config.default_speaker or "nanami",
            )
        dek = crypto.generate_user_dek()
        wrapped_dek = crypto.wrap_dek(dek, uid)
        prof = await self.db.upsert_voice_clone_consent(
            user_id=uid,
            consent_version="2026-12-v1",
            wrapped_dek=wrapped_dek,
            auto_collect_enabled=auto_collect,
        )
        # 既に VC 在室中なら収集タップ同期を試行 (マルチBot対応: cog ごとの Guild を解決)
        if interaction.guild:
            for cog in self._iter_vc_cogs():
                if hasattr(cog, "sync_voice_clone_collection"):
                    try:
                        cog_guild = self._resolve_cog_guild(cog, interaction.guild)
                        await cog.sync_voice_clone_collection(cog_guild)
                    except Exception:
                        pass
        await self._vc_reply(
            interaction,
            "✅ **本人限定ボイスクローンの同意を記録しました**\n"
            f"• 同意バージョン: `{prof.get('consent_version')}`\n"
            f"• 自動収集: `{'ON' if auto_collect else 'OFF'}`（話し声に加えて、笑い声も「笑」「w」の再現用に保存します。不要なら `/myvoice laugh enabled:False`）\n"
            "• いつでも `/myvoice delete` で全データ（暗号鍵・参照音声・候補・キャッシュ）を即時完全削除できます。",
            deferred=deferred,
        )

    @myvoice_group.command(name="status", description="あなたのマイボイスクローンの現在の状態を表示します。")
    async def myvoice_status(self, interaction: discord.Interaction) -> None:
        uid = interaction.user.id
        crypto_on = VoiceCloneCrypto(data_dir=self._vc_data_dir()).is_enabled()
        prof = await self.db.get_voice_clone_profile(uid) if hasattr(self.db, "get_voice_clone_profile") else None
        if not prof:
            await interaction.response.send_message(
                "ℹ️ マイボイスクローンは未登録です。利用する場合は `/myvoice consent` から開始してください。"
                f"\n• サーバー機能状態: `{'有効' if crypto_on else '無効'}`",
                ephemeral=True,
            )
            return
        samples = await self.db.list_voice_clone_samples(uid) if hasattr(self.db, "list_voice_clone_samples") else []
        laugh_count = sum(1 for s in samples if s.get("source_type") == LAUGH_SOURCE_TYPE)
        samples = [s for s in samples if s.get("source_type") != LAUGH_SOURCE_TYPE]
        total_dur = round(sum(float(s.get("duration_sec") or 0.0) for s in samples), 1)
        best_q = max((float(s.get("quality_score") or 0.0) for s in samples), default=0.0)
        from src.stt.voice_clone_collector import (
            MAX_LAUGH_SAMPLES_PER_USER,
            PROMOTION_MIN_BEST_QUALITY,
            PROMOTION_MIN_SAMPLES,
            PROMOTION_MIN_TOTAL_SEC,
        )
        last_reject_reason = ""
        listening = False
        for cog in self._iter_vc_cogs():
            coll = getattr(cog, "voice_clone_collector", None)
            if coll and hasattr(coll, "get_user_progress_snapshot"):
                snap = coll.get_user_progress_snapshot(uid)
                if snap.get("listening_guilds"):
                    listening = True
                if snap.get("last_reject_reason") and not last_reject_reason:
                    last_reject_reason = str(snap["last_reject_reason"])
        status_val = str(prof.get("status") or "none")
        if status_val == "collecting":
            if not prof.get("auto_collect_enabled"):
                next_action = "自動収集を ON にするか、`/myvoice enroll` で明示録音してください。"
            elif len(samples) < PROMOTION_MIN_SAMPLES or total_dur < PROMOTION_MIN_TOTAL_SEC:
                next_action = f"Bot と同じ VC で少し話してください（目標: {PROMOTION_MIN_SAMPLES}件以上 / 合計{PROMOTION_MIN_TOTAL_SEC:.1f}秒以上・品質{PROMOTION_MIN_BEST_QUALITY:.2f}以上）。"
            else:
                next_action = f"よりクリアな音声をもう 1 回話すと承認待ちへ進みます（最良品質目標: {PROMOTION_MIN_BEST_QUALITY:.2f}以上）。"
        elif status_val == "pending_approval":
            next_action = "WebUI または `/myvoice approve` で試聴・有効化してください。"
        elif status_val == "active":
            next_action = "利用可能です。声質設定からマイボイスを選択できます。"
        else:
            next_action = "`/myvoice consent` から開始してください。"
        reason_ja = {
            "too_short": "短すぎ(<1.5秒)",
            "contaminated": "同時発話(重なり)",
            "too_quiet": "音量不足",
            "clipped": "音割れ",
            "low_voiced_ratio": "無音が多い",
            "low_snr": "環境ノイズ多い",
            "noise_or_se": "ノイズ/SE判定",
            "speaker_mismatch": "話者不一致",
            "sample_limit_reached": "候補上限(12件)",
            "locked_by_other_bot": "他Bot収集中",
            "auto_collect_disabled": "自動収集OFF",
        }.get(last_reject_reason, last_reject_reason)
        u_set = (
            await self.db.get_guild_user_settings(interaction.guild_id, uid)
            if interaction.guild_id
            else await self.db.get_user_settings(uid)
        )
        cur_spk = (u_set or {}).get("speaker_id", "-")
        tts_mgr = getattr(self.bot, "tts_manager", None) or getattr(self.vc_handler, "tts_manager", None)
        vc_client = getattr(tts_mgr, "voice_clone_client", None)
        engine_count = vc_client.running_engine_count() if vc_client is not None else 0
        await interaction.response.send_message(
            "🎙️ **マイボイスクローン ステータス**\n"
            f"• サーバー暗号鍵: `{'有効' if crypto_on else '無効'}` / 推論エンジン: `{f'稼働中 {engine_count} 台' if engine_count else '稼働中のものなし'}`\n"
            f"• 状態: `{status_val}` (epoch `{prof.get('epoch')}`) / 収集タップ: `{'稼働中' if listening else '待機中'}`\n"
            f"• 同意バージョン: `{prof.get('consent_version') or '-'}` / VC自動収集: `{'ON' if prof.get('auto_collect_enabled') else 'OFF'}`\n"
            f"• 候補: `{len(samples)}/{PROMOTION_MIN_SAMPLES}` 件 / 合計: `{total_dur:.1f}/{PROMOTION_MIN_TOTAL_SEC:.1f}` 秒 / 最良品質: `{best_q:.2f}/{PROMOTION_MIN_BEST_QUALITY:.2f}`\n"
            f"• 笑い声の再現: `{'ON' if prof.get('laugh_enabled', 1) else 'OFF'}` / 収集済みの笑い声: `{laugh_count}/{MAX_LAUGH_SAMPLES_PER_USER}` 件\n"
            f"• 直近スキップ理由: `{reason_ja or 'なし'}`\n"
            f"• 次のステップ: {next_action}\n"
            f"• 現在の話者ID: `{cur_spk}`",
            ephemeral=True,
        )

    @myvoice_group.command(name="enroll", description="VCで定型台本を読み上げてマイボイス候補を明示録音します。")
    @app_commands.describe(seconds="録音秒数 (10〜30秒、既定20秒)")
    async def myvoice_enroll(self, interaction: discord.Interaction, seconds: int = 20) -> None:
        deferred = await self._vc_defer(interaction)
        if not VoiceCloneCrypto(data_dir=self._vc_data_dir()).is_enabled():
            await self._vc_reply(interaction, "⚠️ ボイスクローン機能は現在無効です。", deferred=deferred)
            return
        uid = interaction.user.id
        prof = await self.db.get_voice_clone_profile(uid)
        if not prof or prof.get("status") not in ("collecting", "pending_approval", "active") or not prof.get("wrapped_dek"):
            await self._vc_reply(interaction, "⚠️ 先に `/myvoice consent` で同意してください。", deferred=deferred)
            return
        guild = interaction.guild
        if not guild:
            await self._vc_reply(interaction, "⚠️ サーバー内で実行してください。", deferred=deferred)
            return
        user_vc_id = getattr(getattr(getattr(interaction.user, "voice", None), "channel", None), "id", None)
        target_cog = None
        target_guild = None
        fallback_pair = None
        for cog in self._iter_vc_cogs():
            if not hasattr(cog, "voice_clone_collector"):
                continue
            cog_guild = self._resolve_cog_guild(cog, guild)
            vc = getattr(cog_guild, "voice_client", None)
            if vc and vc.is_connected():
                vc_ch_id = getattr(getattr(vc, "channel", None), "id", None)
                if user_vc_id is not None and vc_ch_id == user_vc_id:
                    target_cog, target_guild = cog, cog_guild
                    break
                if fallback_pair is None:
                    fallback_pair = (cog, cog_guild)
        if target_cog is None and fallback_pair is not None:
            target_cog, target_guild = fallback_pair
        if target_cog is None or target_guild is None:
            await self._vc_reply(interaction, "⚠️ 先に `/join` でBotをVCへ呼んでください。", deferred=deferred)
            return

        dur = max(10, min(30, int(seconds or 20)))
        fut = target_cog.voice_clone_collector.start_enroll_capture(target_guild.id, uid, seconds=dur)
        await target_cog.sync_voice_clone_collection(target_guild)
        await self._vc_reply(
            interaction,
            f"🎙️ **{dur} 秒間の明示録音を開始しました**（あなたの声のみ記録・合成音声利用には承認が必要）\n"
            "以下の台本を自然な声で読んでください:\n"
            "> 「おはよう、今日もよろしくね。昨日のアップデートで動作がずいぶん快適になったよ。明日の午後3時から会議室で新しい企画について話し合う予定です。」",
            deferred=deferred,
        )
        try:
            res = await asyncio.wait_for(fut, timeout=dur + 30.0)
            if res and res.get("accepted"):
                if res.get("re_enroll"):
                    await interaction.followup.send(
                        f"✅ 新しい録音候補を追加しました (長さ `{res.get('duration_sec')}s`, 品質 `{res.get('quality_score')}`)。\n"
                        "現在有効な声はそのまま維持されています。WebUI で試聴して承認すると切り替わります。",
                        ephemeral=True,
                    )
                else:
                    await interaction.followup.send(
                        f"✅ 録音が採用されました (長さ `{res.get('duration_sec')}s`, 品質 `{res.get('quality_score')}`, 状態 `{res.get('status')}`)。\n"
                        "WebUI で試聴して承認するか、`/myvoice activate` で有効化できます。",
                        ephemeral=True,
                    )
            else:
                await interaction.followup.send(
                    f"⚠️ 録音を採用できませんでした (`{(res or {}).get('reason', 'unknown')}`)。静かな環境でもう一度お試しください。",
                    ephemeral=True,
                )
        except asyncio.TimeoutError:
            if hasattr(target_cog.voice_clone_collector, "cancel_enroll_capture"):
                target_cog.voice_clone_collector.cancel_enroll_capture(target_guild.id, uid, reason="timeout")
            try:
                await interaction.followup.send(
                    "⚠️ 録音がタイムアウトしました。静かな環境でもう一度 `/myvoice enroll` をお試しください。",
                    ephemeral=True,
                )
            except Exception:
                pass
        except Exception as e:
            logger.debug(f"/myvoice enroll followup error: {e}")

    @myvoice_group.command(name="candidates", description="あなたの収集済み音声候補一覧を表示します。")
    async def myvoice_candidates(self, interaction: discord.Interaction) -> None:
        uid = interaction.user.id
        samples = await self.db.list_voice_clone_samples(uid)
        if not samples:
            await interaction.response.send_message("ℹ️ まだ収集済みの候補はありません。", ephemeral=True)
            return
        lines = ["🎧 **マイボイス候補一覧** (最大12件表示):"]
        for s in samples[:12]:
            lines.append(
                f"• ID `{s['id']}` | `{s.get('source_type')}` | `{s.get('duration_sec', 0):.1f}s` "
                f"| 品質 `{s.get('quality_score')}` | 類似度 `{s.get('ecapa_similarity')}` | `{s.get('status')}`"
            )
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @myvoice_group.command(name="activate", description="承認済み候補をマイボイス (合成音声) として有効化します。")
    @app_commands.describe(use_now="このサーバーでの自分の話者も即座にマイボイスへ切り替えるか")
    async def myvoice_activate(self, interaction: discord.Interaction, use_now: bool = True) -> None:
        if not VoiceCloneCrypto(data_dir=self._vc_data_dir()).is_enabled():
            await interaction.response.send_message("⚠️ ボイスクローン機能は現在無効です。", ephemeral=True)
            return
        uid = interaction.user.id
        prof = await self.db.get_voice_clone_profile(uid)
        if not prof or not prof.get("wrapped_dek") or not prof.get("reference_rel_path"):
            await interaction.response.send_message("⚠️ 承認可能な参照音声がまだありません。", ephemeral=True)
            return
        if prof.get("status") not in ("pending_approval", "active"):
            await interaction.response.send_message(f"⚠️ 現在の状態 (`{prof.get('status')}`) からは有効化できません。", ephemeral=True)
            return
        await self.db.update_voice_clone_profile_state(uid, status="active")
        if use_now:
            await self.db.update_user_settings(
                user_id=uid,
                speaker_id=make_clone_speaker_id(uid),
                guild_id=interaction.guild_id,
            )
        await interaction.response.send_message(
            "✅ **マイボイス (合成音声) を有効化しました**"
            + ("\n• このサーバーでのあなたの話者をマイボイスへ切り替えました。" if use_now else ""),
            ephemeral=True,
        )

    @myvoice_group.command(name="autocollect", description="VC での自動収集の ON/OFF を切り替えます。")
    async def myvoice_autocollect(self, interaction: discord.Interaction, enabled: bool) -> None:
        uid = interaction.user.id
        prof = await self.db.get_voice_clone_profile(uid)
        if not prof or prof.get("status") == "revoked":
            await interaction.response.send_message("⚠️ 先に `/myvoice consent` で同意してください。", ephemeral=True)
            return
        await self.db.update_voice_clone_profile_state(uid, auto_collect_enabled=bool(enabled))
        if interaction.guild:
            for cog in self._iter_vc_cogs():
                if hasattr(cog, "sync_voice_clone_collection"):
                    try:
                        cog_guild = self._resolve_cog_guild(cog, interaction.guild)
                        await cog.sync_voice_clone_collection(cog_guild)
                    except Exception:
                        pass
        await interaction.response.send_message(
            f"✅ VC自動収集を **{'ON' if enabled else 'OFF'}** にしました。",
            ephemeral=True,
        )

    @myvoice_group.command(name="laugh", description="「笑」「w」をあなたの声の笑い声にする機能の ON/OFF を切り替えます。")
    @app_commands.describe(enabled="OFF にすると笑い声の収集も止め、収集済みの笑い声を削除します")
    async def myvoice_laugh(self, interaction: discord.Interaction, enabled: bool) -> None:
        uid = interaction.user.id
        prof = await self.db.get_voice_clone_profile(uid)
        if not prof or prof.get("status") == "revoked":
            await interaction.response.send_message("⚠️ 先に `/myvoice consent` で同意してください。", ephemeral=True)
            return
        removed = await set_laugh_enabled(self.db, self._vc_data_dir(), uid, enabled)
        await interaction.response.send_message(
            "✅ 「笑」「w」を笑い声で読み上げます。" if enabled
            else f"✅ 笑い声機能を **OFF** にしました（収集済みの笑い声 {removed} 件を削除）。",
            ephemeral=True,
        )

    @myvoice_group.command(name="delete", description="同意を撤回し、あなたの全ボイスクローンデータを即時完全削除します。")
    async def myvoice_delete(self, interaction: discord.Interaction) -> None:
        deferred = await self._vc_defer(interaction)
        uid = interaction.user.id
        res = await purge_user_voice_clone_all(
            self.db,
            self.cache_manager,
            self._vc_data_dir(),
            uid,
            fallback_speaker=self.config.default_speaker or "nanami",
        )
        for cog in self._iter_vc_cogs():
            coll = getattr(cog, "voice_clone_collector", None)
            if coll and hasattr(coll, "purge_user_memory"):
                try:
                    coll.purge_user_memory(uid)
                except Exception:
                    pass
            if interaction.guild and hasattr(cog, "sync_voice_clone_collection"):
                try:
                    cog_guild = self._resolve_cog_guild(cog, interaction.guild)
                    await cog.sync_voice_clone_collection(cog_guild)
                except Exception:
                    pass
        await self._vc_reply(
            interaction,
            "🗑️ **マイボイスクローンの全データを即時完全削除し、同意を撤回しました**\n"
            f"• 暗号化ファイル削除: `{res.get('storage_removed')}` / 専用キャッシュ削除: `{res.get('cache_removed')}` 件\n"
            f"• 話者設定リセット: `{(res.get('db') or {}).get('reset_settings', 0)}` 件",
            deferred=deferred,
        )

    @myvoice_group.command(name="report", description="不適切なボイスクローン利用を管理者へ通報します。")
    @app_commands.describe(target_user="通報対象のユーザー", reason="通報理由 (500文字以内)")
    async def myvoice_report(self, interaction: discord.Interaction, target_user: discord.Member, reason: str) -> None:
        clean_reason = str(reason or "").strip()
        if not clean_reason:
            await interaction.response.send_message("⚠️ 通報理由を入力してください。", ephemeral=True)
            return
        report_id = await self.db.create_voice_clone_report(
            target_user_id=target_user.id,
            reporter_user_id=interaction.user.id,
            guild_id=interaction.guild_id or 0,
            reason=clean_reason,
        )
        try:
            alert_service.notify(
                title=f"ボイスクローン通報 (#{report_id})",
                message=(
                    f"対象ユーザー: `{target_user.id}` ({target_user.display_name})\n"
                    f"通報者: `{interaction.user.id}`\n理由: {clean_reason[:200]}"
                ),
                category=CATEGORY_BOT,
                severity=SEVERITY_WARNING,
            )
        except Exception:
            pass
        await interaction.response.send_message(
            f"✅ 通報を受け付けました (受付番号: `#{report_id}`)。管理者が確認します。",
            ephemeral=True,
        )



