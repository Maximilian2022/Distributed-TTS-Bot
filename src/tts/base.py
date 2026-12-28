from abc import ABC, abstractmethod
from typing import Optional

class TTSError(Exception):
    """TTS共通エラー"""
    pass

class RateLimitError(TTSError):
    """429クォータ超過・レートリミットエラー"""
    pass

class TTSConnectionError(TTSError):
    """TTS接続エラー・タイムアウト"""
    pass

class EngineScopedTTSError(TTSError):
    """複数エンジン相乗りノードで 1 エンジンだけが失敗したエラー (ノード全体は隔離しない)"""

    engine_scoped = True

    def __init__(self, message: str, cooldown_seconds: Optional[float] = None):
        super().__init__(message)
        self.cooldown_seconds = cooldown_seconds

class NothingToSpeakError(TTSError):
    """読み上げ可能な文字が無いテキスト (記号・絵文字・空白のみ等)。無音が正しい結果なのでエラー扱いしない"""
    pass

class UnsupportedStyleError(TTSError):
    """エンジンは正常だが、指定スタイル (声) を持っていない。版の違うエンジンが混在する更新中に起こるため故障扱いしない"""

    def __init__(self, message: str, style_ids: frozenset):
        super().__init__(message)
        self.style_ids = style_ids  # そのエンジンが実際に持つスタイル ID

# 後方互換用エイリアス
ConnectionError = TTSConnectionError

class BaseTTSClient(ABC):
    """
    TTSプロバイダー用抽象基底クラス (Adapterパターン)
    将来的なエンジン (VOICEVOX, COEIROINK等) の追加にも対応
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """プロバイダー名"""
        pass

    @abstractmethod
    def is_available(self) -> bool:
        """APIキーや認証情報が設定されており利用可能か"""
        pass

    @abstractmethod
    async def synthesize(
        self,
        text: str,
        voice_name: str,
        pitch: str = "0%",
        speed: float = 1.0
    ) -> bytes:
        """
        テキストを音声バイナリ (WAV形式) に変換
        :param text: 読み上げテキスト
        :param voice_name: プロバイダー固有のボイス識別子
        :param pitch: ピッチ設定 (例: '+10%', '-5%', '0%')
        :param speed: 読み上げ速度 (例: 1.0, 1.2)
        :return: WAV形式の音声バイナリデータ
        """
        pass
