"""効果音ライブラリ: 公開されている CC0 の効果音を取得し、効果音ワードとして登録する。

音源は GitHub の VoxForge Sounds。版 (コミット) を固定し、目録は SHA-256、音声は目録に書かれた
サイズと SHA-1 で照合する。取得したファイルは `data/sound_library/` に置き、次回から再利用する。
版を上げるときは COMMIT と MANIFEST_SHA256 を合わせて変え、RECOMMENDED の ID が残っているか確かめる。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Tuple, Union

import aiohttp

from src.utils import sound_effects as sfx
from src.utils.sound_effects import MATCH_ALONE, MATCH_ANYWHERE, SoundEffectError

logger = logging.getLogger(__name__)

NAME = "VoxForge Sounds"
LICENSE = "CC0 1.0"
PAGE_URL = "https://github.com/maddoxdunlap1-glitch/voxforge-sounds"
COMMIT = "3fe0f7b43eab6cdd27e1256850c1e8d09f5da66f"
BASE_URL = f"https://raw.githubusercontent.com/maddoxdunlap1-glitch/voxforge-sounds/{COMMIT}"
MANIFEST_SHA256 = "eba6301f1c89411f01d511fba8e032e802849ea574f2989bc0a5808b41594ba5"
_MAX_MANIFEST_BYTES = 2 * 1024 * 1024
_MAX_SOUND_BYTES = 2 * 1024 * 1024
_FILE = re.compile(r"sounds/[a-z0-9-]+/[a-z0-9-]+\.ogg")
_PARALLEL = 4

CATEGORIES = {
    "classics": "定番", "cartoon": "コミカル", "alerts": "警報・電話・時計", "nature": "自然・動物",
    "game": "ゲーム", "music": "ジングル", "drums": "楽器", "scifi": "SF", "impact": "衝撃・打撃",
    "casino": "カード・サイコロ", "foley": "物音", "ui": "操作音", "voice": "英語のかけ声",
}


@dataclass(frozen=True)
class Recommended:
    sound_id: str
    name: str
    words: Tuple[str, ...]
    match_mode: str = MATCH_ALONE


# 普段の文に出る言葉や、別の単語の一部になる言葉は MATCH_ALONE にする
# (「名シーン」「いいじゃーん」「食べちゃった」などで鳴らさないため)
RECOMMENDED: Tuple[Recommended, ...] = (
    Recommended("classics/polite-applause", "拍手（短め）",
                ("パチパチ", "パチパチパチ", "パチパチパチパチ", "ぱちぱち", "ぱちぱちぱち", "ぱちぱちぱちぱち"), MATCH_ANYWHERE),
    Recommended("classics/applause", "大きな拍手", ("拍手", "8888", "88888", "888888")),
    Recommended("classics/victory-fanfare", "勝利のファンファーレ", ("優勝", "大勝利")),
    Recommended("classics/ta-da", "ジャジャーン", ("ジャジャーン", "じゃじゃーん"), MATCH_ANYWHERE),
    Recommended("classics/drum-roll-no-crash", "ドラムロール", ("ドラムロール", "ドゥルルルル", "ダララララ"), MATCH_ANYWHERE),
    Recommended("classics/ba-dum-tss", "オチのドラム", ("なんでやねん", "ダジャレ", "だじゃれ")),
    Recommended("classics/correct-answer", "正解", ("正解", "大正解", "ピンポンピンポン")),
    Recommended("classics/wrong-answer-buzzer", "不正解ブザー", ("不正解", "ブブー", "ぶぶー", "ブッブー", "ぶっぶー", "ハズレ")),
    Recommended("classics/cha-ching", "チャリーン", ("チャリーン", "ちゃりーん"), MATCH_ANYWHERE),
    Recommended("classics/cash-register", "レジ", ("課金", "レジ")),
    Recommended("classics/sad-trombone", "残念なトロンボーン", ("ガーン", "がーん", "ちーん", "チーン", "残念")),
    Recommended("classics/dun-dun-dunnn", "衝撃の展開", ("デデーン", "ででーん", "ジャジャジャジャーン"), MATCH_ANYWHERE),
    Recommended("classics/suspense-hit", "不穏な音", ("ゴゴゴゴ", "ゴゴゴ", "ざわざわ")),
    Recommended("classics/crickets", "静まり返る", ("シーン", "しーん")),
    Recommended("classics/record-scratch", "レコードを止める音", ("ちょっと待った",)),
    Recommended("classics/air-horn", "エアホーン", ("プァーン", "ぷぁーん"), MATCH_ANYWHERE),
    Recommended("classics/vine-boom", "ドーン", ("ドーン", "どーん", "ドンッ"), MATCH_ANYWHERE),
    Recommended("nature/explosion", "爆発", ("ドカーン", "どかーん", "チュドーン", "ちゅどーん"), MATCH_ANYWHERE),
    Recommended("cartoon/boing", "ボヨーン", ("ボヨーン", "ぼよーん", "ビヨーン", "びよーん"), MATCH_ANYWHERE),
    Recommended("cartoon/cartoon-fall", "落ちていく音", ("ヒューン", "ひゅーん"), MATCH_ANYWHERE),
    Recommended("cartoon/clown-horn", "パフパフ", ("パフパフ", "ぱふぱふ"), MATCH_ANYWHERE),
    Recommended("cartoon/bonk", "ポカッ", ("ポカッ", "ボカッ", "ゴツン"), MATCH_ANYWHERE),
    Recommended("cartoon/splat", "ベチャッ", ("ベチャッ", "ベチャ")),
    Recommended("cartoon/fart", "おなら", ("おなら", "オナラ", "ぶりぶり", "ブリブリ")),
    Recommended("alerts/doorbell", "玄関のチャイム", ("ピンポーン", "ぴんぽーん")),
    Recommended("alerts/police-siren-yelp", "パトカー", ("ピーポーピーポー", "ウーウー", "通報")),
    Recommended("alerts/alarm-clock", "目覚まし時計", ("ジリリリ", "ジリリリリ"), MATCH_ANYWHERE),
    Recommended("alerts/phone-ringing", "電話の着信", ("プルルル", "プルルルル"), MATCH_ANYWHERE),
    Recommended("alerts/car-horn-double", "クラクション", ("プップー", "ぷっぷー", "パッパー"), MATCH_ANYWHERE),
    Recommended("alerts/camera-shutter", "シャッター", ("カシャ", "カシャッ", "パシャ", "パシャッ")),
    Recommended("alerts/tick-tock", "時計", ("チクタク", "チックタック"), MATCH_ANYWHERE),
    Recommended("alerts/heartbeat", "心臓の鼓動", ("ドキドキ", "どきどき", "バクバク")),
    Recommended("nature/thunder-far-away", "雷", ("ゴロゴロ", "ピカッ")),
    Recommended("nature/bird-chirps", "ひよこ・小鳥", ("ぴよぴよ", "ピヨピヨ")),
    Recommended("nature/songbird", "すずめ・小鳥", ("ちゅんちゅん", "チュンチュン")),
    Recommended("nature/owl-hoot", "ふくろう", ("ホーホー", "ほーほー")),
    Recommended("nature/frog-croak", "かえる", ("ケロケロ", "ゲコゲコ")),
    Recommended("nature/splash", "水に落ちる音", ("ドボン", "ザブーン", "ざぶーん"), MATCH_ANYWHERE),
    Recommended("drums/gong-small", "銅鑼", ("ゴーン", "ゴング")),
    Recommended("music/magic-sparkle", "キラキラ", ("キラキラ", "きらきら", "キラーン")),
)
_RECOMMENDED_BY_ID = {r.sound_id: r for r in RECOMMENDED}


class SoundLibrary:
    def __init__(self, data_dir: Union[str, Path]) -> None:
        self._dir = Path(data_dir) / "sound_library"
        self._sounds: Dict[str, Dict[str, Any]] = {}
        self._lock = asyncio.Lock()

    async def _download(self, path: str, limit: int) -> bytes:
        timeout = aiohttp.ClientTimeout(total=20, connect=5)
        try:
            async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": "ttsbot"}) as session:
                async with session.get(f"{BASE_URL}/{path}", allow_redirects=False) as resp:
                    if resp.status != 200:
                        raise SoundEffectError(f"効果音ライブラリから取得できませんでした（HTTP {resp.status}）。")
                    data = bytearray()
                    async for chunk in resp.content.iter_chunked(64 * 1024):
                        data += chunk
                        if len(data) > limit:
                            raise SoundEffectError("効果音ライブラリのファイルが大きすぎます。")
                    return bytes(data)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            logger.warning(f"[SoundLibrary] Download of {path} failed: {type(e).__name__}: {e}")
            raise SoundEffectError("効果音ライブラリに接続できませんでした。時間をおいて試してください。") from None

    async def _fetch(self, path: str, cache_name: str, algorithm: str, digest: str, limit: int) -> bytes:
        """照合できたものだけを保存して返す。保存済みのファイルも、使う前に照合する。"""
        cached = self._dir / cache_name
        if cached.is_file():
            data = cached.read_bytes()
            if hashlib.new(algorithm, data).hexdigest() == digest:
                return data
        data = await self._download(path, limit)
        if hashlib.new(algorithm, data).hexdigest() != digest:
            logger.error(f"[SoundLibrary] Checksum mismatch: {path}")
            raise SoundEffectError("取得したファイルが想定した内容と違うため、使用しませんでした。")
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self._dir, suffix=".tmp", delete=False) as f:
                f.write(data)
            os.replace(f.name, cached)
        except OSError as e:
            logger.warning(f"[SoundLibrary] Could not cache {cache_name}: {e}")
        return data

    async def sounds(self) -> Dict[str, Dict[str, Any]]:
        """登録できる長さの音の一覧 (ID → 目録の項目)。"""
        async with self._lock:
            if not self._sounds:
                raw = await self._fetch(
                    "manifest.json", "manifest.json", "sha256", MANIFEST_SHA256, _MAX_MANIFEST_BYTES
                )
                self._sounds = {
                    s["id"]: s for s in json.loads(raw)["sounds"]
                    if s["dur"] <= sfx.MAX_SEC and s["size"] <= _MAX_SOUND_BYTES and _FILE.fullmatch(s["file"])
                }
            return self._sounds

    async def listing(self) -> List[Dict[str, Any]]:
        """画面に出す一覧。言葉の候補があるものを先に並べる。"""
        sounds = await self.sounds()
        order = [r.sound_id for r in RECOMMENDED if r.sound_id in sounds]
        order += [i for i in sounds if i not in _RECOMMENDED_BY_ID]
        out = []
        for sound_id in order:
            sound, rec = sounds[sound_id], _RECOMMENDED_BY_ID.get(sound_id)
            out.append({
                "id": sound_id,
                "name": f"{rec.name}（{sound['name']}）" if rec else sound["name"],
                "category": sound["cat"],
                "duration_sec": round(sound["dur"], 1),
                "tags": sound.get("tags", []),
                "words": list(rec.words) if rec else [],
                "match_mode": rec.match_mode if rec else MATCH_ANYWHERE,
            })
        return out

    async def wav(self, sound_id: Any) -> Tuple[bytes, int]:
        """取得して、登録できる形 (WAV, 長さ ms) に変換する。"""
        sound = (await self.sounds()).get(sound_id) if isinstance(sound_id, str) else None
        if sound is None:
            raise SoundEffectError("効果音が見つかりません。")
        data = await self._fetch(sound["file"], f"{sound['sha1']}.ogg", "sha1", sound["sha1"], sound["size"])
        with tempfile.TemporaryDirectory(prefix="sound_library_") as tmp:
            path = Path(tmp) / "input.ogg"
            path.write_bytes(data)
            return await sfx.effect_from_file(path)


async def add_recommended(
    library: SoundLibrary, db: Any, data_dir: Union[str, Path], guild_id: int, created_by: int
) -> Dict[str, int]:
    """おすすめの音を、登録済みの言葉を除いて登録する。1 件の失敗で残りを止めない。"""
    await library.sounds()  # 接続できないときは、ここでまとめてエラーにする
    result = {"added": 0, "skipped": 0, "failed": 0, "over_limit": 0}
    slots = asyncio.Semaphore(_PARALLEL)

    def _unused(rec: Recommended, effects: Any) -> List[str]:
        return [w for w in rec.words if sfx.find_word_conflict([w], effects) is None]

    async def _prepare(rec: Recommended) -> Any:
        async with slots:
            return await library.wav(rec.sound_id)

    before = await db.list_sound_effects(guild_id)
    targets = [rec for rec in RECOMMENDED if _unused(rec, before)]
    result["skipped"] = len(RECOMMENDED) - len(targets)
    room = max(0, sfx.MAX_EFFECTS_PER_GUILD - len(before))
    result["over_limit"] = max(0, len(targets) - room)
    targets = targets[:room]
    prepared = await asyncio.gather(*(_prepare(rec) for rec in targets), return_exceptions=True)
    for rec, sound in zip(targets, prepared):
        if isinstance(sound, BaseException):
            logger.warning(f"[SoundLibrary] {rec.sound_id} could not be prepared: {sound}")
            result["failed"] += 1
            continue
        # 取得を待つ間に登録された言葉も除く
        words = _unused(rec, await db.list_sound_effects(guild_id))
        if not words:
            result["skipped"] += 1
            continue
        try:
            settings = {"words": words, "match_mode": rec.match_mode, "volume": 100}
            await sfx.store_effect(db, data_dir, guild_id, settings, *sound, created_by)
            result["added"] += 1
        except SoundEffectError:
            result["over_limit"] += 1
    return result
