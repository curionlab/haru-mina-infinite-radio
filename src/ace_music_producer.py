"""ACE Music V1 Flash music producer and unified Talk/Music program scheduler for AIRadio.

Talks to the local `acemusic` HTTP service (127.0.0.1:23765..23784), generates infinite
non-repeating music tracks, converts them to 44.1kHz stereo s16le WAV segments in ./queue/
with compatible JSON metadata, and coordinates VRAM-safe switching with Haru-4B when
running in `talk_music` mode on 8-12 GB GPUs.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import wave
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

TARGET_SAMPLE_RATE = 44100
TARGET_CHANNELS = 2

MUSIC_STYLES: dict[str, dict[str, Any]] = {
    "lofi": {
        "name": "Midnight Lo-Fi & Jazz",
        "ja_name": "深夜のローファイ＆ジャズ",
        "vocal_ratio": 0.0,
        "bpm_range": (72, 92),
    },
    "citypop": {
        "name": "Tokyo City Pop & Synth",
        "ja_name": "トーキョー・シティポップ",
        "vocal_ratio": 0.55,
        "bpm_range": (104, 122),
    },
    "cafe": {
        "name": "Acoustic Cafe & Bossa",
        "ja_name": "アコースティック・カフェ",
        "vocal_ratio": 0.25,
        "bpm_range": (82, 112),
    },
    "cyber": {
        "name": "Neon Cyber & House",
        "ja_name": "ネオン・サイバー＆ハウス",
        "vocal_ratio": 0.15,
        "bpm_range": (116, 132),
    },
    "jpop": {
        "name": "J-Pop & Vocal Hits",
        "ja_name": "J-POP＆ボーカルヒッツ",
        "vocal_ratio": 1.0,
        "bpm_range": (110, 140),
    },
    "world": {
        "name": "World Radio Shuffle",
        "ja_name": "ワールド・シャッフル",
        "vocal_ratio": 0.8,
        "bpm_range": (85, 135),
    },
}

ALL_STYLE_KEYS = list(MUSIC_STYLES.keys())

_LOFI_STYLES = [
    "lo-fi hip-hop with warm jazzhop chords",
    "late-night chillhop instrumental",
    "warm analog lo-fi jazz beat",
    "rainy-day Rhodes and boom-bap instrumental",
    "dreamy study beats with mellow jazz guitar",
    "Tokyo midnight lo-fi soul instrumental",
]
_LOFI_LEADS = [
    "dusty Fender Rhodes electric piano",
    "warm muted trumpet and felt piano",
    "clean hollow-body jazz guitar with gentle chorus",
    "mellow upright piano with subtle tape wobble",
    "silky alto saxophone over warm electric piano",
    "soft vibraphone and plucked acoustic guitar",
]
_LOFI_TEXTURES = [
    "subtle vinyl crackle, soft rain ambience, warm tape saturation",
    "brushed snare, deep round sub bass, cozy room reverb",
    "crisp swung hi-hats, mellow upright bass, nostalgic cassette warmth",
    "laid-back kick-snare groove, warm analog pads, intimate studio mix",
]
_LOFI_MOODS = [
    "nostalgic and peaceful",
    "cozy, dreamy, and hypnotic",
    "melancholic yet comforting",
    "warm, reflective, and unhurried",
]

_CITYPOP_STYLES = [
    "1980s Japanese city pop",
    "Tokyo midnight AOR and funk-pop",
    "shimmering retro synth-pop and boogie",
    "breezy seaside city pop with jazz-fusion chords",
    "neo-city-pop and modern disco-funk",
]
_CITYPOP_INST = [
    "punchy slap bass, bright DX7 electric piano, crisp drum machine, warm brass stabs",
    "funky clean Stratocaster rhythm guitar, lush analog synth pads, tight disco drums, alto sax fills",
    "grooving electric bass, glassy FM keys, shimmering chorus guitar, lively tambourine and brass section",
    "bouncy synth bass, glossy poly-synth chords, clean acoustic drums, soaring saxophone solo",
]
_CITYPOP_MOODS = [
    "nostalgic, breezy, and sparkling like neon reflections on wet asphalt",
    "upbeat, romantic, and sun-drenched like a coastal highway drive",
    "sophisticated, glossy, and bittersweet midnight Tokyo vibes",
    "groovy, joyful, and effortlessly stylish",
]

_CAFE_STYLES = [
    "intimate bossa nova jazz",
    "warm acoustic cafe folk-jazz",
    "Parisian cafe acoustic swing",
    "sunny Brazilian MPB and gentle samba-jazz",
    "mellow acoustic fingerstyle guitar and piano duo",
]
_CAFE_INST = [
    "nylon-string classical guitar, brushed snare drums, warm upright bass, soft flute melody",
    "fingerpicked acoustic guitar, mellow grand piano, gentle shaker, double bass walking softly",
    "warm acoustic guitar, delicate accordion accents, brushed ride cymbal, intimate cello",
    "bossa nova nylon guitar, soft Rhodes chords, light rimshot percussion, warm melodica",
]
_CAFE_MOODS = [
    "sunlit, gentle, and effortlessly relaxing",
    "warm, breezy, and refined like a quiet Sunday afternoon",
    "cozy, aromatic, and gently uplifting",
    "tender, serene, and softly romantic",
]

_CYBER_STYLES = [
    "neon synthwave and outrun",
    "melodic deep house and progressive electronic",
    "French touch nu-disco and filter house",
    "cyberpunk electro-funk and future bass",
    "uplifting liquid drum and bass with lush synth pads",
]
_CYBER_INST = [
    "pulsing analog bassline, sparkling arpeggiated synths, punchy four-on-the-floor kick, wide stereo pads",
    "sidechained supersaw chords, crisp electronic drums, vocoder textures, soaring lead synth",
    "deep rolling sub bass, hypnotic synth plucks, glossy hi-hats, atmospheric risers",
    "punchy gated-reverb snare, driving retro bass, shimmering bell synths, neon guitar lead",
]
_CYBER_MOODS = [
    "energetic, futuristic, and euphoric",
    "sleek, nocturnal, and propulsive",
    "hypnotic, glowing, and cinematic",
    "driving, vibrant, and electrifying",
]

_JPOP_SUBGENRES: dict[str, list[dict[str, Any]]] = {
    "city": [
        {
            "style": "modern Japanese city pop and urban J-Pop",
            "inst": "punchy slap bass, shimmering DX7 electric piano, funky clean Stratocaster guitar, crisp live drums, warm brass accents",
            "voice": "expressive clear female vocal with glossy harmonies",
            "bpm": (108, 122),
        },
        {
            "style": "groovy Japanese neo-soul and R&B J-Pop",
            "inst": "jazzy Rhodes chords, crisp pocket drums, warm electric bass, clean chorus guitar, silky synth pads",
            "voice": "silky soulful female vocal with smooth stacked harmonies",
            "bpm": (94, 108),
        },
    ],
    "upbeat": [
        {
            "style": "energetic Japanese pop-rock anthem",
            "inst": "bright crunchy electric guitars, driving live drums, sparkling piano accents, tight melodic bassline",
            "voice": "youthful spirited female vocal with soaring chorus",
            "bpm": (126, 144),
        },
        {
            "style": "sparkling upbeat Japanese pop",
            "inst": "bouncy synth bass, bright clean electric guitars, handclaps, lively brass hits, crisp modern drums",
            "voice": "cheerful bright female vocal with catchy backing harmonies",
            "bpm": (118, 134),
        },
        {
            "style": "uplifting Japanese guitar-rock pop",
            "inst": "chiming Telecaster riffs, energetic snare groove, warm organ pads, driving bass",
            "voice": "clear expressive male tenor vocal with anthemic chorus",
            "bpm": (122, 138),
        },
    ],
    "chill": [
        {
            "style": "warm indie J-Pop ballad",
            "inst": "mellow Fender Rhodes electric piano, soft brushed drums, gentle upright bass, lush warm strings",
            "voice": "tender breathy male vocal with intimate delivery",
            "bpm": (76, 92),
        },
        {
            "style": "dreamy late-night Japanese chill-pop",
            "inst": "warm felt piano, soft lo-fi acoustic drums, subtle acoustic guitar arpeggios, dreamy synth pads",
            "voice": "soft airy female vocal with delicate harmonies",
            "bpm": (82, 98),
        },
    ],
    "acoustic": [
        {
            "style": "nostalgic acoustic J-Pop",
            "inst": "fingerpicked acoustic guitar, warm upright piano, lush strings, gentle live drums, warm cello",
            "voice": "clear heartfelt female vocal with cinematic phrasing",
            "bpm": (88, 106),
        },
        {
            "style": "warm Japanese folk-pop",
            "inst": "strummed acoustic guitar, gentle harmonica accents, mellow grand piano, brushed drums, upright bass",
            "voice": "warm natural male vocal with cozy chorus harmonies",
            "bpm": (92, 110),
        },
    ],
    "tech": [
        {
            "style": "sleek modern Japanese electro-pop and synth-J-Pop",
            "inst": "shimmering arpeggiated synths, punchy four-on-the-floor beat, glossy poly-synth chords, deep sub bass",
            "voice": "crisp clear female vocal with airy electronic harmonies",
            "bpm": (118, 132),
        },
        {
            "style": "futuristic Tokyo synth-pop and dance J-Pop",
            "inst": "pulsing analog bassline, sparkling bell synths, tight electronic drums, wide stereo pads",
            "voice": "bright modern vocal with vocoder-tinged backing harmonies",
            "bpm": (120, 134),
        },
    ],
}

_JPOP_ORIG_TITLES: dict[str, list[str]] = {
    "city": ["真夜中のネオン・ドライブ", "星降る屋上のセッション", "湾岸ハイウェイの残像", "ミッドナイト・メトロ", "ネオン街のシルエット"],
    "upbeat": ["青空の向こう側へ", "夏色のサイダー", "風を切るスニーカー", "明日へのスタートライン", "光あふれる坂道"],
    "chill": ["午前二時のコーヒーショップ", "雨音と小さな灯り", "眠らない街のラジオ", "静かな夜のページ", "湯気の向こうのメロディ"],
    "acoustic": ["桜通りの夕暮れ", "木漏れ日の並木道", "夕焼けホームの約束", "季節を運ぶ手紙", "帰り道のギター"],
    "tech": ["デジタル・シティの約束", "光のシグナル", "未来行きの周波数", "星屑のアルゴリズム", "ネオン・アップデート"],
}

_JPOP_VERSE1_POOL: dict[str, list[str]] = {
    "city": [
        "雨上がりの高速道路\n窓の外に流れるネオンの光\nラジオから聴こえる古いメロディ\n今夜だけは遠くまで行こう\nアスファルトに映る街の灯りが\n二人だけの映画みたいに揺れる",
        "ビルの屋上で見上げる夜空\n遠い電車の音がリズムになる\nヘッドフォン分け合って聴いた曲\nそれだけで特別な夜になる\n夜風が頬をそっと撫でていく\n都会のざわめきが遠ざかる",
    ],
    "upbeat": [
        "スニーカーの紐を結び直して\n見上げた空は驚くほど青い\n昨日の迷いもポケットにしまって\n新しいページを今めくろう\n追い風が背中をそっと押す\n心が軽やかに弾んでいく",
        "はじける泡みたいに笑って\n白いシャツが海風に揺れる\n地図なんて開かなくていいよ\n気の向くままに歩いてみよう\n眩しい光が道しるべになる\n今日という日が輝きだす",
    ],
    "chill": [
        "眠れない街の片隅で\n湯気の立つカップを両手に持つ\n少しだけ疲れた今日のことも\nここでは静かに溶けていく\nカウンター越しの小さなラジオが\n懐かしい旋律を運んでくる",
        "窓を叩く優しい雨の音\n部屋の灯りを少しだけ落として\n読みかけの本をそっと閉じる\n急がなくていい夜がある\n静かなビートに身を委ねれば\n心の奥がほどけていく",
    ],
    "acoustic": [
        "オレンジ色に染まる坂道\n舞い落ちる花びらを追いかけた\n変わりゆく季節の真ん中で\n変わらない笑顔を思い出す\n長い影が二つ並んで伸びて\n優しい風が通り過ぎていく",
        "木漏れ日が揺れる午後の並木道\nコーヒーの香りに足を止めた\n忙しい毎日の中で見落とした\n小さな幸せを拾い集めよう\nアコースティックの弦が響くたび\n温かい記憶が蘇る",
    ],
    "tech": [
        "ガラス越しの街に灯るシグナル\n指先ひとつで世界が繋がる\n画面の向こうで笑う君の声\n距離なんて一瞬で飛び越えていく\n光の粒子が夜空を駆ける\n新しい時代の鼓動が聴こえる",
        "星屑みたいなデータの海を\n僕らのメロディが泳いでいく\n昨日まで知らなかった景色が\n目の前に鮮やかに広がっていく\nノイズを抜けたらクリアな視界\n未来の扉が今開く",
    ],
}

_JPOP_PRECHORUS_POOL: list[str] = [
    "時計の針は気にしないで\n心のままに踏み込んだら",
    "立ち止まる理由なんていらない\nほら 風が名前を呼んでいる",
    "急がなくても大丈夫だよと\n誰かがそっと囁いた気がした",
    "言いそびれた言葉がまだ\n胸の奥で優しく光ってる",
    "遠ざかる街のシルエット\n胸の高鳴りがリズムになる",
]

_JPOP_CHORUS_POOL: dict[str, list[str]] = {
    "city": [
        "真夜中の風を切って 走り出そう\n星屑のハイウェイ どこまでも\n君の笑顔が映るバックミラー\n止まらないビートに乗せて\n今夜だけの魔法を信じよう",
        "星降る夜に 揺れるメロディ\n言葉より先に 心が踊るよ\n今だけの魔法が解けないように\nこのまま音に包まれていよう\n夜明けまでそっと揺れていよう",
    ],
    "upbeat": [
        "青空の向こう側へ 駆け出していこう\n風を味方につけて どこまでも高く\n胸の高鳴りが合図になる\n僕らの物語は まだ始まったばかり",
        "眩しい光の中へ 飛び出していこう\n笑い声が空に響き渡る\n忘れられない今日を描こう\n心躍るこのリズムに乗せて",
    ],
    "chill": [
        "午前二時の小さな灯り\n世界が眠るそのあいだに\n言葉にならない気持ちさえ\n優しい音に変わっていく\n焦らなくていい 今のままで",
        "静かな夜に溶けるメロディ\n深呼吸して目を閉じれば\n明日の朝はきっと晴れるから\nまた一歩ずつ歩いていける",
    ],
    "acoustic": [
        "夕暮れの坂道で そっと手を振る\nありがとうの言葉が 風に舞うよ\n離れていても同じ空の下\nこのメロディが二人を繋ぐから",
        "季節が何度巡り変わっても\nここで過ごした日々は消えない\n優しい光に包まれながら\n同じ空を見上げて歌おう",
    ],
    "tech": [
        "デジタル・シティの真ん中で\n僕らのメロディが響き合う\n何億もの星より眩しく\n今この瞬間をアップデートしよう",
        "光のスピードで駆け抜けて\n新しい未来を鳴らそう\n止まらないパルスに身を任せて\n僕らの世界を塗り替えよう",
    ],
}

_JPOP_VERSE2_POOL: list[str] = [
    "遠回りしたって構わないさ\n見つけた景色が宝物になる\nたわいない話で笑い合えたら\nそれ以上は何もいらないね",
    "窓の外を走る最終タクシー\n赤いテールランプが滲んで消えた\nうまくいかない日もあるけれど\nお気に入りの曲が背中を押すよ",
    "駅のホームで揺れる影法師\n新しい季節の匂いがするね\n不安な夜も一人で抱えないで\n見上げればほら 同じ星がある",
    "昨日できなかったことも今日なら\nきっと軽やかに越えていけるはず\n鼓動のテンポが上がっていく\n新しい景色が待っているから",
]

_JPOP_BRIDGE_POOL: list[str] = [
    "涙の跡も いつかは虹になる\n信じた未来へ 手を伸ばせ",
    "深呼吸して ページをめくろう\n新しい風がもうすぐ吹く",
    "季節が何度巡り変わっても\nこのメロディは胸に残り続ける",
    "未来はいつも 僕らの手の中に\n何度でも夢を描き直そう",
]

_WORLD_ORIG_STYLES: list[dict[str, Any]] = [
    {
        "title": "Montmartre Twilight",
        "label": "French Cafe Jazz",
        "caption": "Instrumental Parisian cafe gypsy jazz at 112 BPM with warm acoustic nylon guitar, expressive accordion lead, walking upright bass, and brushed snare drums. Romantic, breezy, and sunlit.",
        "bpm": 112,
    },
    {
        "title": "Copacabana Breeze",
        "label": "Brazilian Bossa",
        "caption": "Instrumental sunny Brazilian bossa nova and samba-jazz at 104 BPM with syncopated nylon guitar, soft Rhodes piano, gentle flute solo, shaker percussion, and warm double bass. Relaxing and joyful.",
        "bpm": 104,
    },
    {
        "title": "Nordic Aurora Piano",
        "label": "Nordic Ambient Jazz",
        "caption": "Instrumental Scandinavian modern jazz at 86 BPM with crystalline grand piano, warm bowed cello, spacious ambient synth pads, and delicate brushed cymbals. Serene, cinematic, and atmospheric.",
        "bpm": 86,
    },
    {
        "title": "Lagos Sunset Groove",
        "label": "Afrobeat Funk",
        "caption": "Instrumental warm Afrobeat and jazz-funk groove at 114 BPM with interlocking clean rhythm guitars, lively brass horn section, deep grooving electric bass, and rich hand percussion. Vibrant and uplifting.",
        "bpm": 114,
    },
    {
        "title": "Mediterranean Coastline",
        "label": "Spanish Acoustic Fusion",
        "caption": "Instrumental warm Mediterranean acoustic guitar fusion at 100 BPM with expressive flamenco-inspired nylon guitar, mellow electric bass, cajon percussion, and warm string swells. Sunlit and soulful.",
        "bpm": 100,
    },
    {
        "title": "Shibuya Jazz Fusion",
        "label": "Tokyo Jazz Fusion",
        "caption": "Instrumental 1980s Tokyo jazz-fusion at 118 BPM with bright electric guitar lead, punchy slap bass, sparkling FM electric piano, crisp tight drums, and soaring saxophone solo. Energetic and stylish.",
        "bpm": 118,
    },
]


def _compose_original_jpop(
    mood_tag: str,
    recent_titles: set[str],
) -> tuple[str, str, str, int]:
    """Compose a 100% original full-length (~4 min) Japanese J-Pop song specification."""
    tag = mood_tag if mood_tag in _JPOP_SUBGENRES else random.choice(list(_JPOP_SUBGENRES.keys()))
    sub = random.choice(_JPOP_SUBGENRES[tag])
    bpm = random.randint(*sub["bpm"])
    caption = (
        f"{sub['style']} at {bpm} BPM with {sub['inst']}. "
        f"{sub['voice']}. Catchy melodic hook, full band arrangement, clean modern studio mix."
    )
    titles = [t for t in _JPOP_ORIG_TITLES[tag] if t not in recent_titles]
    title = random.choice(titles or _JPOP_ORIG_TITLES[tag])
    v1 = random.choice(_JPOP_VERSE1_POOL[tag])
    pre = random.choice(_JPOP_PRECHORUS_POOL)
    chorus = random.choice(_JPOP_CHORUS_POOL[tag])
    v2 = random.choice(_JPOP_VERSE2_POOL)
    bridge = random.choice(_JPOP_BRIDGE_POOL)
    solo_tag = (
        "[Guitar Solo - Melodic Electric Lead]"
        if tag in ("upbeat", "city")
        else ("[Synth Interlude - Shimmering Arpeggios]" if tag == "tech" else "[Instrumental Break - Piano & Strings]")
    )
    lyrics = (
        "[Intro - Atmospheric Opening & Main Motif]\n\n"
        f"[Verse 1 - Clear Lead Vocal, Tight Groove]\n{v1}\n\n"
        f"[Pre-Chorus - Building Arrangement]\n{pre}\n\n"
        f"[Chorus - Full Band, Expressive Vocal & Harmonies]\n{chorus}\n\n"
        f"[Verse 2 - Groove Continues, Warm Backing]\n{v2}\n\n"
        f"[Pre-Chorus - Rising Energy]\n{pre}\n\n"
        f"[Chorus - Full Band, Stacked Harmonies]\n{chorus}\n\n"
        f"{solo_tag}\n\n"
        f"[Bridge - Dynamic Breakdown & Emotional Build]\n{bridge}\n\n"
        f"[Final Chorus - Full Energy, Soaring Vocal]\n{chorus}\n\n"
        "[Outro - Warm Instrumental Fade]"
    )
    return title, caption, lyrics, bpm

_CITYPOP_VOCAL_LYRICS = [
    (
        "[Intro - Sparkling DX7 & Slap Bass]\n\n"
        "[Verse 1 - Breezy Vocal, Tight 80s Groove]\n"
        "Neon lights dancing on the bay tonight\n"
        "Velvet breeze drifting through the city skyline\n"
        "Turn the dial up, let the midnight shine\n"
        "Every heartbeat moving right on time\n\n"
        "[Chorus - Full Brass, Shimmering Synth, Catchy Hook]\n"
        "Cruising down the Tokyo midnight lane\n"
        "Golden echoes washing out the rain\n"
        "Hold the rhythm till the morning glow\n"
        "Spinning on the midnight radio\n\n"
        "[Instrumental Break - Saxophone & Synth Groove]\n\n"
        "[Outro - Smooth Fade with Brass]"
    ),
    (
        "[Intro - Funky Guitar & Drum Machine]\n\n"
        "[Verse 1 - Smooth Vocal, Groovy Bass]\n"
        "Twilight reflections on the ocean side\n"
        "Palm trees swaying in the silver tide\n"
        "Sunset colors fading into blue\n"
        "Every melody leads back to you\n\n"
        "[Chorus - Bright Harmonies, Lush Synth Pads]\n"
        "Stay with me under the neon sky\n"
        "Let the summer groove just carry us high\n"
        "Midnight magic on the stereo\n"
        "Dancing where the coastal breezes blow\n\n"
        "[Outro - Glassy Electric Piano Fade]"
    ),
]

_INSTRUMENTAL_STRUCTURES = [
    (
        "[Intro - Atmospheric Opening]\n\n"
        "[Groove A - Main Theme Enters]\n\n"
        "[Groove B - Melodic Variation & Solo]\n\n"
        "[Breakdown - Stripped Back Texture]\n\n"
        "[Outro - Smooth Warm Fade]"
    ),
    (
        "[Intro - Soft Instrumental Setup]\n\n"
        "[Theme A - Warm Groove Established]\n\n"
        "[Bridge - Expressive Lead Solo]\n\n"
        "[Theme B - Full Arrangement Glow]\n\n"
        "[Outro - Gentle Decay]"
    ),
]

_TITLE_ADJ = [
    "Midnight", "Velvet", "Neon", "Golden", "Rainy", "Silver", "Amber", "Distant",
    "Floating", "Starlit", "Breezy", "Quiet", "Twilight", "Electric", "Warm",
    "Sunlit", "Dreamy", "Harbor", "Shibuya", "Aoyama", "Kyoto", "Pacific",
]
_TITLE_NOUN = [
    "Espresso", "Boulevard", "Horizon", "Cassette", "Mirage", "Frequency", "Serenade",
    "Echoes", "Reverie", "Skyline", "Solitude", "Groove", "Lantern", "Breeze", "Drift",
    "Vinyl", "Nocturne", "Pulse", "Coastline", "Tide", "Moonbeam", "Lounge",
]

# Context-aware topic/news -> musical mood & style mapping rules
_TOPIC_MOOD_RULES: list[dict[str, Any]] = [
    {
        "id": "tech",
        "label_ja": "テクノロジー＆未来",
        "styles": ["cyber", "citypop"],
        "keywords": (
            "ai", "llm", "gpu", "cpu", "pc", "ssd", "monitor", "モニター", "有機el", "半導体",
            "スマホ", "iphone", "android", "アプリ", "開発", "プログラム", "コード", "量子",
            "ロボット", "宇宙", "衛星", "テック", "デジタル", "クラウド", "セキュリティ",
            "zenn", "itmedia", "pc watch", "gigazine", "ガジェット", "vr", "ar",
        ),
        "mood_en": "futuristic, sleek, and intellectually inspiring",
        "flavor_en": "sparkling arpeggiated synths and crisp modern production",
        "bpm_delta": 6,
    },
    {
        "id": "food_life",
        "label_ja": "グルメ＆暮らし",
        "styles": ["cafe", "lofi"],
        "keywords": (
            "グルメ", "料理", "レシピ", "カフェ", "コーヒー", "紅茶", "パン", "スイーツ",
            "ラーメン", "カレー", "夜食", "食", "美味", "家電", "暮らし", "掃除", "収納",
            "インテリア", "旅行", "温泉", "散歩", "公園", "花", "植物", "gourmet", "lifehacker",
            "kaden", "ペット", "猫", "犬",
        ),
        "mood_en": "warm, cozy, and inviting",
        "flavor_en": "organic acoustic warmth and gentle intimate groove",
        "bpm_delta": -4,
    },
    {
        "id": "night_chill",
        "label_ja": "夜・季節・リラックス",
        "styles": ["lofi", "cafe"],
        "keywords": (
            "深夜", "夜", "星空", "夜景", "月", "雨", "雪", "吹雪", "冬", "防寒", "寒",
            "読書", "本", "睡眠", "眠", "癒", "静か", "思い出", "原体験", "ノスタルジー",
            "diy", "ものづくり", "手仕事", "喫茶", "リラックス", "散歩",
        ),
        "mood_en": "nostalgic, calm, and deeply comforting",
        "flavor_en": "soft tape warmth, delicate Rhodes chords, and unhurried pocket",
        "bpm_delta": -8,
    },
    {
        "id": "pop_fun",
        "label_ja": "エンタメ＆ポップカルチャー",
        "styles": ["jpop", "citypop"],
        "keywords": (
            "ゲーム", "game", "アニメ", "映画", "ドラマ", "音楽", "ライブ", "フェス",
            "スポーツ", "野球", "サッカー", "エンタメ", "イベント", "セール", "お買い得",
            "新作", "発売", "話題", "トレンド", "ドライブ", "夏", "海", "旅行", "祭",
        ),
        "mood_en": "upbeat, sparkling, and feel-good",
        "flavor_en": "bright catchy hooks, crisp rhythm section, and energetic lift",
        "bpm_delta": 8,
    },
]

_SEASON_FLAVORS: list[tuple[tuple[str, ...], str]] = [
    (("冬", "雪", "吹雪", "寒", "防寒", "クリスマス", "年末"), "crisp winter air with crystalline electric piano shimmer"),
    (("春", "桜", "花見", "新生活"), "gentle spring breeze with airy melodic brightness"),
    (("夏", "海", "暑", "花火", "サイダー", "涼"), "sun-drenched summer coastal breeze and sparkling groove"),
    (("秋", "紅葉", "夕暮れ", "月見"), "amber autumn twilight warmth and mellow acoustic resonance"),
    (("雨", "梅雨", "傘"), "cozy rainy-window ambience and soft brushed textures"),
]

# High-priority cues extracted directly from Haru's spoken DJ intro before a music track
_HARU_GENRE_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("lofi", ("ジャズ", "ローファイ", "lo-fi", "lofi", "チル", "chill", "バラード", "クラシック", "しっぽり")),
    ("citypop", ("シティポップ", "city pop", "80年代", "レトロ", "都会", "ファンク", "ディスコ", "ドライブ", "おしゃれ")),
    ("cafe", ("ボサノバ", "アコースティック", "カフェ", "アコギ", "フォーク", "カントリー", "ほっこり")),
    ("cyber", ("エレクトロ", "テクノ", "シンセ", "ハウス", "edm", "サイバー", "ダンス", "デジタル", "未来的", "ゲーム音楽")),
    ("jpop", ("j-pop", "jpop", "ポップス", "ポップ", "ロック", "バンド", "アニソン", "ボーカル")),
]
_HARU_INST_HINTS: list[tuple[tuple[str, ...], str]] = [
    (("ピアノ", "鍵盤"), "expressive piano lead"),
    (("アコギ", "アコースティックギター"), "warm acoustic guitar"),
    (("ギター", "エレキ"), "melodic electric guitar"),
    (("サックス",), "silky saxophone solo"),
    (("トランペット", "ブラス", "ホーン"), "warm muted trumpet and brass"),
    (("シンセ",), "shimmering analog synthesizer"),
    (("ストリングス", "バイオリン", "弦"), "lush warm strings"),
    (("ベース",), "groovy deep bassline"),
]
_HARU_MOOD_HINTS: list[tuple[tuple[str, ...], str, int]] = [
    (("明るい", "元気", "楽しい", "アップテンポ", "ノリノリ", "爽やか", "ワクワク"), "bright, joyful, and upbeat", 10),
    (("激しい", "熱い", "かっこいい", "ロック", "疾走"), "energetic, driving, and dynamic", 12),
    (("落ち着", "しっとり", "静か", "ゆったり", "癒", "チル", "眠"), "calm, mellow, and soothing", -10),
    (("切ない", "懐かしい", "ノスタルジ", "エモ", "涙"), "bittersweet, nostalgic, and heartfelt", -4),
]


def _time_of_day_mood() -> tuple[str, str, int]:
    """Return (ja_label, en_atmosphere, bpm_delta) for current local hour."""
    hour = datetime.now().hour
    if 5 <= hour < 11:
        return "朝", "fresh sunlit morning clarity", 4
    if 11 <= hour < 17:
        return "午後", "breezy sunlit afternoon groove", 2
    if 17 <= hour < 21:
        return "夕暮れ", "golden twilight sunset warmth", 0
    return "深夜", "intimate late-night midnight atmosphere", -6


def analyze_topic_for_music(topic_context: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Derive musical style, mood, flavor, and BPM nudge from Haru's spoken pick + topic + time of day."""
    tod_ja, tod_en, tod_bpm = _time_of_day_mood()
    if not topic_context:
        return {
            "matched": False,
            "theme_label_ja": f"{tod_ja}のセレクト",
            "topic_title": "",
            "haru_request": "",
            "preferred_style": None,
            "vocal_override": None,
            "mood_en": tod_en,
            "flavor_en": "",
            "bpm_delta": tod_bpm,
        }

    title = str(topic_context.get("title", "")).strip()
    source_name = str(topic_context.get("source_name", "")).strip()
    haru_req = str(topic_context.get("haru_song_request", "")).strip()
    # Use title + source_name for topic classification (avoid boilerplate time words in detail!)
    haystack = f"{title} {source_name}".lower()
    haru_lower = haru_req.lower()

    # 1. Highest priority: parse Haru's actual spoken song request
    haru_style: Optional[str] = None
    haru_flavors: list[str] = []
    haru_moods: list[str] = []
    haru_bpm_delta = 0
    vocal_override: Optional[bool] = None

    if haru_req:
        best_h_score = 0
        for st_key, kws in _HARU_GENRE_RULES:
            sc = sum(1 for kw in kws if kw in haru_lower)
            if sc > best_h_score:
                best_h_score = sc
                haru_style = st_key
        for kws, inst_en in _HARU_INST_HINTS:
            if any(kw in haru_lower for kw in kws):
                haru_flavors.append(inst_en)
        for kws, mood_en, d_bpm in _HARU_MOOD_HINTS:
            if any(kw in haru_lower for kw in kws):
                haru_moods.append(mood_en)
                haru_bpm_delta += d_bpm
        if any(kw in haru_lower for kw in ("インスト", "歌詞なし", "bgm")):
            vocal_override = False
        elif any(kw in haru_lower for kw in ("ボーカル", "歌", "うた", "ソング")):
            vocal_override = True

    # 2. Topic / news fallback & enrichment
    best_rule: Optional[dict[str, Any]] = None
    best_score = 0
    for rule in _TOPIC_MOOD_RULES:
        score = sum(1 for kw in rule["keywords"] if kw in haystack)
        if score > best_score:
            best_score = score
            best_rule = rule

    season_flavor = ""
    combined_for_season = f"{haru_lower} {haystack}"
    for kws, flavor in _SEASON_FLAVORS:
        if any(kw in combined_for_season for kw in kws):
            season_flavor = flavor
            break

    if haru_style or haru_flavors or haru_moods:
        chosen_style = haru_style or (random.choice(best_rule["styles"]) if best_rule else "jpop")
        mood_parts = haru_moods or ([best_rule["mood_en"]] if best_rule else ["warm and expressive"])
        mood_parts.append(f"with {tod_en}")
        flavor_parts = list(haru_flavors)
        if season_flavor:
            flavor_parts.append(season_flavor)
        return {
            "matched": True,
            "haru_matched": True,
            "theme_label_ja": "ハルの選曲",
            "topic_title": title,
            "haru_request": haru_req,
            "preferred_style": chosen_style,
            "vocal_override": vocal_override,
            "mood_en": ", ".join(mood_parts),
            "flavor_en": ", ".join(flavor_parts),
            "bpm_delta": haru_bpm_delta + tod_bpm,
        }

    if best_rule is not None:
        preferred_style = random.choice(best_rule["styles"])
        mood_en = f"{best_rule['mood_en']}, with {tod_en}"
        flavor_parts = [best_rule["flavor_en"]]
        if season_flavor:
            flavor_parts.append(season_flavor)
        return {
            "matched": True,
            "haru_matched": False,
            "theme_label_ja": best_rule["label_ja"],
            "topic_title": title,
            "haru_request": "",
            "preferred_style": preferred_style,
            "vocal_override": vocal_override,
            "mood_en": mood_en,
            "flavor_en": ", ".join(flavor_parts),
            "bpm_delta": int(best_rule["bpm_delta"]) + tod_bpm,
        }

    # No specific keyword hit: still adapt gracefully to time of day + seasonal cues
    default_style = "jpop" if random.random() < 0.6 else ("lofi" if tod_ja == "深夜" else "citypop")
    return {
        "matched": bool(title),
        "haru_matched": False,
        "theme_label_ja": f"{tod_ja}のラジオセレクト",
        "topic_title": title,
        "haru_request": "",
        "preferred_style": default_style,
        "vocal_override": vocal_override,
        "mood_en": f"thoughtful, urban, and {tod_en}",
        "flavor_en": season_flavor,
        "bpm_delta": tod_bpm,
    }


class AceMusicError(RuntimeError):
    """Raised when an ACE Music API request fails."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class AceMusicClient:
    """Zero-dependency HTTP client for the local acemusic service."""

    def __init__(self, base_url: str = "http://127.0.0.1:23765", binary_path: str = ""):
        self.base_url = base_url.rstrip("/")
        self.binary_path = binary_path.strip()

    def discover(self) -> Optional[str]:
        candidates = [self.base_url] + [
            f"http://127.0.0.1:{p}"
            for p in range(23765, 23785)
            if f"http://127.0.0.1:{p}" != self.base_url
        ]
        for url in candidates:
            try:
                data = self._request_json(url + "/api/identity", timeout=0.6)
                if isinstance(data, dict) and data.get("service") == "acemusic":
                    self.base_url = url
                    return url
            except Exception:
                continue
        return None

    def _request_json(
        self,
        url: str,
        method: str = "GET",
        body: Optional[dict[str, Any]] = None,
        timeout: float = 10.0,
    ) -> Any:
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
            if method == "GET":
                method = "POST"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            try:
                msg = json.loads(err_body).get("error") or err_body
            except Exception:
                msg = err_body or str(exc)
            raise AceMusicError(msg, status=exc.code) from exc
        except urllib.error.URLError as exc:
            raise AceMusicError(f"Cannot reach acemusic service: {exc.reason}") from exc

    def _request_bytes(self, path: str, timeout: float = 60.0) -> bytes:
        req = urllib.request.Request(self.base_url + path, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            raise AceMusicError(f"HTTP {exc.code} for {path}", status=exc.code) from exc
        except urllib.error.URLError as exc:
            raise AceMusicError(f"Cannot reach acemusic service: {exc.reason}") from exc

    def get_info(self) -> dict[str, Any]:
        return self._request_json(self.base_url + "/api/info", timeout=3.0)

    def get_examples(self) -> list[dict[str, Any]]:
        data = self._request_json(self.base_url + "/examples.json", timeout=5.0)
        return data if isinstance(data, list) else []

    def wake(self) -> dict[str, Any]:
        return self._request_json(self.base_url + "/api/model/wake", method="POST", body={}, timeout=5.0)

    def shutdown(self) -> None:
        try:
            self._request_json(self.base_url + "/api/shutdown", method="POST", body={}, timeout=5.0)
        except Exception:
            pass

    def create_session(
        self,
        caption: str,
        lyrics: str = "",
        duration: Optional[int] = None,
        seed: Optional[int] = None,
        bpm: Optional[int] = None,
        streaming: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "caption": caption,
            "lyrics": lyrics,
            "streaming": streaming,
        }
        if duration is not None and duration > 0:
            payload["duration"] = int(duration)
        if seed is not None and seed >= 0:
            payload["seed"] = int(seed)
        if bpm is not None and bpm > 0:
            payload["bpm"] = int(bpm)
        return self._request_json(self.base_url + "/api/sessions", method="POST", body=payload, timeout=15.0)

    def get_events(self, session_id: str, since: int = 0) -> dict[str, Any]:
        return self._request_json(
            f"{self.base_url}/api/sessions/{session_id}/events?since={since}",
            timeout=5.0,
        )

    def stop_session(self, session_id: str) -> None:
        try:
            self._request_json(
                f"{self.base_url}/api/sessions/{session_id}/stop",
                method="POST",
                body={},
                timeout=5.0,
            )
        except Exception:
            pass

    def download_audio(self, session_id: str, fmt: str = "wav") -> bytes:
        fmt = fmt if fmt in ("wav", "flac", "mp3") else "wav"
        return self._request_bytes(f"/api/sessions/{session_id}/{fmt}", timeout=90.0)

    def download_wav(self, session_id: str) -> bytes:
        return self.download_audio(session_id, fmt="wav")

    def find_binary(self) -> Optional[str]:
        if self.binary_path and Path(self.binary_path).exists():
            return self.binary_path
        found = shutil.which("acemusic")
        if found:
            return found
        candidate = Path.home() / ".local" / "bin" / ("acemusic.exe" if os.name == "nt" else "acemusic")
        if candidate.exists():
            return str(candidate)
        return None

    def start_service(self, extra_args: Optional[list[str]] = None) -> None:
        binary = self.find_binary()
        if not binary:
            raise AceMusicError(
                "acemusic binary not found. Install ACE Music V1 Flash first "
                "(irm https://github.com/ACE-Music/ACE-Music-V1-Flash/releases/latest/download/install.ps1 | iex)."
            )
        cmd = [binary, "service", "start"]
        if extra_args:
            cmd.extend(extra_args)
        creationflags = 0
        if os.name == "nt":
            creationflags = (
                subprocess.DETACHED_PROCESS
                | subprocess.CREATE_NEW_PROCESS_GROUP
                | subprocess.CREATE_NO_WINDOW
            )
        env = os.environ.copy()
        if os.name == "nt":
            # Avoid PyTorch AOTAutogradCache hitting Windows 260-char MAX_PATH under ~/.cache/vllm
            env.setdefault("TORCHINDUCTOR_AUTOGRAD_CACHE", "0")
        logger.info("Starting ACE Music service: %s", " ".join(cmd))
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            env=env,
            creationflags=creationflags,
        )


def _extract_singable_lines(lyrics: str) -> list[str]:
    """Extract non-tag lyric lines for live overlay display."""
    lines: list[str] = []
    for raw in lyrics.splitlines():
        s = raw.strip()
        if not s:
            continue
        if s.startswith("[") and s.endswith("]"):
            continue
        lines.append(s)
    return lines


def _norm_section_kind(raw_name: str) -> str:
    """Normalize a section label from ABC comments or lyric tags."""
    s = raw_name.strip().lower()
    if "pre-chorus" in s or "pre chorus" in s or "prechorus" in s:
        return "pre-chorus"
    if "chorus" in s or "hook" in s:
        return "chorus"
    if "verse" in s:
        return "verse"
    if "bridge" in s:
        return "bridge"
    if "intro" in s:
        return "intro"
    if "outro" in s or "ending" in s:
        return "outro"
    if any(k in s for k in ("interlude", "solo", "instrumental", "break")):
        return "interlude"
    return s


def _parse_abc_vocal_sections(abc_text: str, duration_sec: float) -> list[dict[str, Any]]:
    """Parse ACE Music's ABC notation into timed vocal sections and note onset timestamps."""
    if not abc_text or "V:" not in abc_text:
        return []

    m_m = re.search(r"^M:\s*(\d+)/(\d+)", abc_text, re.M)
    m_l = re.search(r"^L:\s*(\d+)/(\d+)", abc_text, re.M)
    m_q = re.search(r"^Q:\s*(?:(\d+)/(\d+)\s*=\s*)?(\d+(?:\.\d+)?)", abc_text, re.M)
    m_num, m_den = (int(m_m.group(1)), int(m_m.group(2))) if m_m else (4, 4)
    l_num, l_den = (int(m_l.group(1)), int(m_l.group(2))) if m_l else (1, 16)
    if m_q:
        q_num = int(m_q.group(1) or 1)
        q_den = int(m_q.group(2) or 4)
        q_bpm = float(m_q.group(3))
    else:
        q_num, q_den, q_bpm = 1, 4, 120.0
    if q_bpm <= 0 or m_den <= 0 or l_den <= 0 or q_num <= 0:
        return []

    whole_sec = (q_den / q_num) * (60.0 / q_bpm)
    bar_sec = (m_num / m_den) * whole_sec
    unit_sec = (l_num / l_den) * whole_sec

    sections: list[dict[str, Any]] = []
    cur_sec: Optional[dict[str, Any]] = None
    cur_voice: Optional[str] = None
    cur_time = 0.0
    prev_tied = False

    def _parse_vocal_line(line: str) -> list[tuple[bool, float, bool]]:
        # Returns list of (is_note, dur_sec, has_tie)
        s = re.sub(r'"[^"]*"', "", line)
        bars = [b.strip() for b in s.split("|") if b.strip()]
        events: list[tuple[bool, float, bool]] = []
        for b in bars:
            mz = re.fullmatch(r"Z(\d*)", b)
            if mz:
                cnt = int(mz.group(1)) if mz.group(1) else 1
                events.append((False, cnt * bar_sec, False))
                continue
            pos = 0
            bar_ev: list[tuple[bool, float, bool]] = []
            while pos < len(b):
                m = re.match(r"(?:[\^_=]*[A-Ga-g][,']*|z|x)(\d*(?:/\d*)?)(-?)", b[pos:])
                if m:
                    tok = m.group(0)
                    dur_str = m.group(1)
                    has_tie = bool(m.group(2))
                    is_rest = tok.startswith("z") or tok.startswith("x")
                    if not dur_str:
                        mult = 1.0
                    elif "/" in dur_str:
                        a, d = dur_str.split("/", 1)
                        mult = (float(a) if a else 1.0) / (float(d) if d else 2.0)
                    else:
                        mult = float(dur_str)
                    bar_ev.append((not is_rest, mult * unit_sec, has_tie and not is_rest))
                    pos += len(tok)
                else:
                    pos += 1
            if bar_ev:
                events.extend(bar_ev)
            else:
                events.append((False, bar_sec, False))
        return events

    for raw in abc_text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("%"):
            kind = _norm_section_kind(line.lstrip("%"))
            cur_sec = {"kind": kind, "start": cur_time, "end": cur_time, "notes": []}
            sections.append(cur_sec)
            continue
        if line.startswith("V:"):
            cur_voice = line[2:].strip().split()[0].lower()
            continue
        if re.match(r"^[A-Z]:", line):
            continue
        if cur_voice == "vocal":
            if cur_sec is None:
                cur_sec = {"kind": "verse", "start": cur_time, "end": cur_time, "notes": []}
                sections.append(cur_sec)
            for is_note, dur, has_tie in _parse_vocal_line(line):
                if is_note:
                    if prev_tied and cur_sec["notes"]:
                        s0, _e0 = cur_sec["notes"][-1]
                        cur_sec["notes"][-1] = (s0, cur_time + dur)
                    else:
                        cur_sec["notes"].append((cur_time, cur_time + dur))
                    prev_tied = has_tie
                else:
                    prev_tied = False
                cur_time += dur
                cur_sec["end"] = cur_time

    if cur_time <= 0.0 or not sections:
        return []

    # Scale ABC timestamps to match the actual rendered WAV duration
    scale = duration_sec / cur_time if duration_sec > 0 else 1.0
    if not (0.75 <= scale <= 1.25):
        scale = 1.0
    for sc in sections:
        sc["start"] *= scale
        sc["end"] *= scale
        sc["notes"] = [(s * scale, e * scale) for s, e in sc["notes"]]

    # Attach pickup (anacrusis) notes at the tail of an intro/interlude to the next vocal section
    non_vocal_kinds = ("intro", "interlude", "outro")
    for i in range(len(sections) - 1):
        sc = sections[i]
        nxt = sections[i + 1]
        if (
            sc["kind"] in non_vocal_kinds
            and sc["notes"]
            and len(sc["notes"]) <= 8
            and (sc["end"] - sc["notes"][0][0]) <= 3.5
            and nxt["kind"] not in non_vocal_kinds
        ):
            nxt["notes"] = sc["notes"] + nxt["notes"]
            sc["notes"] = []

    return [sc for sc in sections if sc["notes"] and sc["kind"] not in non_vocal_kinds]


def _parse_lyric_sections(lyrics: str) -> list[dict[str, Any]]:
    """Split lyrics into ordered sections (including instrumental markers)."""
    sections: list[dict[str, Any]] = []
    cur_kind = "verse"
    cur_lines: list[str] = []
    has_tag = False
    for raw in lyrics.splitlines():
        s = raw.strip()
        if not s:
            continue
        if s.startswith("[") and s.endswith("]"):
            if cur_lines or has_tag:
                sections.append({"kind": cur_kind, "lines": cur_lines})
                cur_lines = []
            tag_main = s[1:-1].split(" - ", 1)[0]
            cur_kind = _norm_section_kind(tag_main)
            has_tag = True
        else:
            cur_lines.append(s)
    if cur_lines or has_tag:
        sections.append({"kind": cur_kind, "lines": cur_lines})
    return sections


def _line_weight(line: str) -> float:
    """Estimate relative sung length (mora/syllable count) of a lyric line."""
    cleaned = re.sub(r"[\s\u3000、。,.!?！？・\-—'\"「」『』()（）]", "", line)
    if not cleaned:
        return 2.0
    w = 0.0
    for ch in cleaned:
        w += 0.35 if ord(ch) < 128 else 1.0
    return max(2.0, w)


def _align_lyrics_with_abc(
    lyrics: str,
    abc_text: str,
    duration_sec: float,
    lead_sec: float = 0.4,
) -> Optional[list[tuple[float, str]]]:
    """Align lyric lines to actual vocal melody note timestamps parsed from ACE Music's ABC score."""
    all_l_secs = _parse_lyric_sections(lyrics)
    l_secs = [s for s in all_l_secs if s["lines"]]
    a_secs = _parse_abc_vocal_sections(abc_text, duration_sec)
    if not l_secs or not a_secs:
        return None

    # If the ABC score folded pre-chorus into verse, merge lyric pre-chorus into the preceding verse
    a_has_pre = any(s["kind"] == "pre-chorus" for s in a_secs)
    if not a_has_pre and any(s["kind"] == "pre-chorus" for s in l_secs):
        merged: list[dict[str, Any]] = []
        for ls in l_secs:
            if ls["kind"] == "pre-chorus" and merged and merged[-1]["kind"] == "verse":
                merged[-1]["lines"].extend(ls["lines"])
            else:
                merged.append({"kind": ls["kind"], "lines": list(ls["lines"])})
        l_secs = merged

    def _distribute_on_notes(lines: list[str], notes: list[tuple[float, float]]) -> list[tuple[float, str]]:
        weights = [_line_weight(ln) for ln in lines]
        total_w = sum(weights) or 1.0
        n_notes = len(notes)
        res: list[tuple[float, str]] = []
        cum = 0.0
        for ln, w in zip(lines, weights):
            idx = min(n_notes - 1, int(round((cum / total_w) * n_notes)))
            t = max(0.5, notes[idx][0] - lead_sec)
            res.append((t, ln))
            cum += w
        return res

    raw_pairs: list[tuple[float, str]] = []
    if len(l_secs) == len(a_secs):
        for ls, as_ in zip(l_secs, a_secs):
            raw_pairs.extend(_distribute_on_notes(ls["lines"], as_["notes"]))
    else:
        all_lines = [ln for ls in l_secs for ln in ls["lines"]]
        all_notes = [nt for as_ in a_secs for nt in as_["notes"]]
        raw_pairs = _distribute_on_notes(all_lines, all_notes)

    out: list[tuple[float, str]] = []
    prev_t = 0.6
    max_t = max(1.0, duration_sec - 1.5)
    for t, ln in raw_pairs:
        t = min(max_t, max(prev_t + 0.4, t))
        out.append((round(t, 2), ln))
        prev_t = t
    return out


def _estimate_lyrics_by_structure(lyrics: str, duration_sec: float) -> list[tuple[float, str]]:
    """Fallback structure-aware lyric pacing when ABC score is unavailable."""
    sections = _parse_lyric_sections(lyrics)
    if not sections:
        return []

    # Assign relative time weights to both vocal lines and instrumental sections (intro/interlude/outro)
    items: list[tuple[Optional[str], float]] = []
    for sec in sections:
        kind = sec["kind"]
        lines = sec["lines"]
        if lines:
            for ln in lines:
                items.append((ln, _line_weight(ln)))
        elif kind == "intro":
            items.append((None, 28.0))
        elif kind == "outro":
            items.append((None, 42.0))
        elif kind == "interlude":
            items.append((None, 24.0))

    total_w = sum(w for _, w in items) or 1.0
    out: list[tuple[float, str]] = []
    cum = 0.0
    prev_t = 0.6
    max_t = max(1.0, duration_sec - 2.0)
    for ln, w in items:
        if ln is not None:
            t = max(prev_t + 0.4, min(max_t, (cum / total_w) * duration_sec - 0.4))
            out.append((round(t, 2), ln))
            prev_t = t
        cum += w
    return out


def _build_music_subtitles(
    title: str,
    style_label: str,
    caption: str,
    lyrics: str,
    duration_sec: float,
    bpm: Optional[float],
    keyscale: Optional[str],
    abc_text: str = "",
) -> tuple[list[str], list[dict[str, Any]]]:
    """Create transcript_lines and paced transcript_raw events so /overlay & YouTube Live look great."""
    meta_parts = [style_label]
    if bpm:
        meta_parts.append(f"{int(round(bpm))} BPM")
    if keyscale:
        meta_parts.append(str(keyscale))
    meta_summary = " · ".join(meta_parts)

    singable = _extract_singable_lines(lyrics)
    transcript_lines = [f"♪ {title} ({meta_summary})"]
    raw_events: list[dict[str, Any]] = [
        {"t": 0.5, "speaker": "♪ NOW PLAYING", "text": f"「{title}」 ({meta_summary})"}
    ]

    if singable:
        transcript_lines.extend(singable[:24])
        aligned = _align_lyrics_with_abc(lyrics, abc_text, duration_sec)
        if not aligned:
            aligned = _estimate_lyrics_by_structure(lyrics, duration_sec)
        for t_sec, line in aligned:
            raw_events.append(
                {
                    "t": t_sec,
                    "speaker": "♪ LYRICS",
                    "text": line,
                }
            )
    else:
        # Instrumental track: show style & arrangement info cleanly
        short_cap = caption if len(caption) <= 140 else caption[:137] + "..."
        transcript_lines.append(f"[Instrumental] {short_cap}")
        raw_events.append(
            {
                "t": min(5.0, duration_sec * 0.1),
                "speaker": "♪ STYLE",
                "text": short_cap,
            }
        )
        raw_events.append(
            {
                "t": max(12.0, duration_sec * 0.45),
                "speaker": "♪ AI RADIO",
                "text": "ACE Music V1 Flash がリアルタイムに作曲・演奏したオリジナル楽曲をお届けしています。",
            }
        )

    return transcript_lines, raw_events


@dataclass
class GeneratedMusicSegment:
    title: str
    style_id: str
    style_label: str
    wav_path: Path
    meta_path: Path
    duration_sec: float
    gen_sec: float
    session_id: str
    bpm: Optional[float] = None
    keyscale: Optional[str] = None
    seed: Optional[int] = None


class AceMusicEngine:
    """Manages the ACE Music V1 Flash service and generates radio-ready WAV segments."""

    def __init__(self, config: dict, base_dir: Path):
        self.config = config
        self.base_dir = base_dir
        mcfg = config.get("music", {})

        self.api_url = str(mcfg.get("api_url", "http://127.0.0.1:23765"))
        self.binary_path = str(mcfg.get("binary_path", ""))
        self.auto_start = bool(mcfg.get("auto_start_service", True))
        self.staged = bool(mcfg.get("staged", False))
        self.default_style = str(mcfg.get("style", "mix")).strip().lower() or "mix"
        self.jpop_ratio = max(0.0, min(1.0, float(mcfg.get("jpop_ratio", 0.6))))
        self.use_builtin_examples = bool(mcfg.get("use_builtin_examples", False))
        self.match_topic_mood = bool(mcfg.get("match_topic_mood", True))
        self.default_duration = int(mcfg.get("duration_sec", 240))
        self.fade_sec = float(mcfg.get("fade_sec", 1.2))
        self.startup_timeout_sec = float(mcfg.get("startup_timeout_sec", 360.0))
        self.archive_dir = str(mcfg.get("archive_dir", "")).strip()
        self.archive_format = str(mcfg.get("archive_format", "flac")).strip().lower()
        if self.archive_format not in ("flac", "mp3", "wav"):
            self.archive_format = "flac"
        self.custom_prompts: list[dict[str, Any]] = list(mcfg.get("custom_prompts") or [])

        self.client = AceMusicClient(base_url=self.api_url, binary_path=self.binary_path)
        self._lock = threading.Lock()
        self._recent_titles: list[str] = []
        self._examples_cache: Optional[list[dict[str, Any]]] = None
        self._mix_index = 0

    def is_running(self) -> bool:
        return self.client.discover() is not None

    def ensure_ready(
        self,
        stop_event: Optional[threading.Event] = None,
        status_cb: Optional[Callable[[str], None]] = None,
    ) -> None:
        """Ensure the acemusic HTTP service is running and models are loaded (`ready`)."""
        if not self.client.discover():
            if not self.auto_start:
                raise AceMusicError("acemusic service is not running and auto_start_service is false.")
            if status_cb:
                status_cb("starting acemusic service...")
            extra = ["--staged"] if self.staged else []
            self.client.start_service(extra_args=extra)

        deadline = time.monotonic() + self.startup_timeout_sec
        woke = False
        while time.monotonic() < deadline:
            if stop_event and stop_event.is_set():
                raise InterruptedError("Stopped while waiting for acemusic service.")
            if self.client.discover():
                try:
                    info = self.client.get_info()
                    readiness = str(info.get("readiness", ""))
                    if readiness == "ready":
                        return
                    if readiness == "cold" and not woke:
                        self.client.wake()
                        woke = True
                    if readiness == "failed":
                        raise AceMusicError("acemusic service reported readiness=failed.")
                    if status_cb:
                        status_cb(f"loading ACE Music models ({readiness})...")
                except AceMusicError:
                    pass
            time.sleep(1.5)
        raise AceMusicError(f"Timed out waiting for acemusic service readiness ({self.startup_timeout_sec:.0f}s).")

    def shutdown_service(self, wait_sec: float = 20.0) -> None:
        """Gracefully stop acemusic service to release GPU VRAM (for talk_music mode)."""
        if not self.client.discover():
            return
        logger.info("Shutting down ACE Music service to release GPU VRAM...")
        self.client.shutdown()
        deadline = time.monotonic() + wait_sec
        while time.monotonic() < deadline:
            if not self.client.discover():
                logger.info("ACE Music service stopped (VRAM released).")
                return
            time.sleep(0.5)
        logger.warning("ACE Music service did not close within %.0fs.", wait_sec)

    def _get_examples(self) -> list[dict[str, Any]]:
        if self._examples_cache is not None:
            return self._examples_cache
        try:
            self._examples_cache = self.client.get_examples()
            return self._examples_cache
        except Exception:
            self._examples_cache = []
            return self._examples_cache

    def _compose_spec(
        self,
        style: Optional[str] = None,
        duration_sec: Optional[int] = None,
        topic_context: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        target_dur = int(duration_sec or self.default_duration)
        req_style = (style or self.default_style or "mix").strip().lower()
        mood_ctx = analyze_topic_for_music(topic_context) if self.match_topic_mood else None

        # Custom prompts from config.yaml take turns if defined and style == "custom" or 20% in mix
        if self.custom_prompts and (req_style == "custom" or (req_style == "mix" and random.random() < 0.25)):
            item = random.choice(self.custom_prompts)
            return {
                "style_id": "custom",
                "style_label": str(item.get("style", "Custom AI Music")),
                "title": str(item.get("title") or f"{random.choice(_TITLE_ADJ)} {random.choice(_TITLE_NOUN)}"),
                "caption": str(item["caption"]),
                "lyrics": str(item.get("lyrics", "")),
                "duration": int(item.get("duration_sec", target_dur)),
                "bpm_hint": item.get("bpm"),
                "inspired_by": "",
                "theme_label_ja": "",
            }

        if req_style == "mix" or req_style not in MUSIC_STYLES:
            if mood_ctx and mood_ctx.get("haru_matched") and mood_ctx.get("preferred_style") in MUSIC_STYLES:
                chosen = str(mood_ctx["preferred_style"])
            elif random.random() < self.jpop_ratio:
                chosen = "jpop"
            elif mood_ctx and mood_ctx.get("preferred_style") in MUSIC_STYLES and mood_ctx.get("matched"):
                chosen = str(mood_ctx["preferred_style"])
            else:
                # Rotate across non-jpop styles for variety
                cycle = ["citypop", "lofi", "cafe", "cyber", "world"]
                chosen = cycle[self._mix_index % len(cycle)]
                self._mix_index += 1
        else:
            chosen = req_style

        st = MUSIC_STYLES[chosen]
        lo_bpm, hi_bpm = st["bpm_range"]
        bpm = random.randint(lo_bpm, hi_bpm)
        if mood_ctx and mood_ctx.get("bpm_delta"):
            bpm = max(lo_bpm - 6, min(hi_bpm + 6, bpm + int(mood_ctx["bpm_delta"])))
        use_vocal = random.random() < st["vocal_ratio"]
        if mood_ctx and mood_ctx.get("vocal_override") is not None:
            use_vocal = bool(mood_ctx["vocal_override"])
        recent_set = set(self._recent_titles[-15:])

        def _unique_title() -> str:
            for _ in range(8):
                t = f"{random.choice(_TITLE_ADJ)} {random.choice(_TITLE_NOUN)}"
                if t not in recent_set:
                    return t
            return f"{random.choice(_TITLE_ADJ)} {random.choice(_TITLE_NOUN)}"

        if chosen == "lofi":
            caption = (
                f"Instrumental {random.choice(_LOFI_STYLES)} at {bpm} BPM. "
                f"Featuring {random.choice(_LOFI_LEADS)}, {random.choice(_LOFI_TEXTURES)}. "
                f"Mood is {random.choice(_LOFI_MOODS)}. No vocals."
            )
            lyrics = random.choice(_INSTRUMENTAL_STRUCTURES)
            title = _unique_title()
            style_label = "Lo-Fi / Chillhop"
        elif chosen == "citypop":
            if use_vocal:
                voice = random.choice([
                    "breezy clear female vocal with glossy 80s harmonies",
                    "smooth male tenor vocal with retro chorus harmonies",
                ])
                caption = (
                    f"{random.choice(_CITYPOP_STYLES)} at {bpm} BPM with {random.choice(_CITYPOP_INST)}. "
                    f"{voice}. {random.choice(_CITYPOP_MOODS)}."
                )
                lyrics = random.choice(_CITYPOP_VOCAL_LYRICS)
                style_label = "City Pop (Vocal)"
            else:
                caption = (
                    f"Instrumental {random.choice(_CITYPOP_STYLES)} at {bpm} BPM with {random.choice(_CITYPOP_INST)}. "
                    f"{random.choice(_CITYPOP_MOODS)}. No vocals."
                )
                lyrics = random.choice(_INSTRUMENTAL_STRUCTURES)
                style_label = "City Pop (Inst.)"
            title = _unique_title()
        elif chosen == "cafe":
            if use_vocal:
                caption = (
                    f"{random.choice(_CAFE_STYLES)} at {bpm} BPM with {random.choice(_CAFE_INST)}, "
                    f"accompanied by a soft intimate breathy female vocal. Mood is {random.choice(_CAFE_MOODS)}."
                )
                lyrics = (
                    "[Intro - Warm Nylon Guitar]\n\n"
                    "[Verse 1 - Soft Breathy Vocal, Brushed Drums]\n"
                    "Sunlight spills across the wooden table\n"
                    "Quiet steam rising from a porcelain cup\n"
                    "Gentle breeze drifting through the open doorway\n"
                    "Slowing all the hurried hours down\n\n"
                    "[Chorus - Upright Bass & Gentle Flute]\n"
                    "Stay a little while in the afternoon glow\n"
                    "Let the soft guitar play sweet and slow\n"
                    "Only warm cafe light and melody\n\n"
                    "[Outro - Nylon Guitar Fade]"
                )
                style_label = "Cafe Bossa (Vocal)"
            else:
                caption = (
                    f"Instrumental {random.choice(_CAFE_STYLES)} at {bpm} BPM with {random.choice(_CAFE_INST)}. "
                    f"Mood is {random.choice(_CAFE_MOODS)}. No vocals."
                )
                lyrics = random.choice(_INSTRUMENTAL_STRUCTURES)
                style_label = "Acoustic Cafe"
            title = _unique_title()
        elif chosen == "cyber":
            caption = (
                f"Instrumental {random.choice(_CYBER_STYLES)} at {bpm} BPM. "
                f"{random.choice(_CYBER_INST)}. Mood is {random.choice(_CYBER_MOODS)}. "
                f"Clean modern club mix, no vocals."
            )
            lyrics = random.choice(_INSTRUMENTAL_STRUCTURES)
            title = _unique_title()
            style_label = "Cyber / Electronic"
        elif chosen == "jpop":
            examples = [e for e in self._get_examples() if e.get("language") == "ja"] if self.use_builtin_examples else []
            if examples and random.random() < 0.5:
                ex = random.choice(examples)
                caption = str(ex["caption"])
                lyrics = str(ex.get("lyrics", ""))
                title = f"{ex.get('style', 'J-Pop')} #{ex['id']}"
                style_label = f"J-Pop · {ex.get('style', 'Vocal')}"
                bpm = 0
            else:
                theme_ja = (mood_ctx or {}).get("theme_label_ja", "")
                if "テクノロジー" in theme_ja:
                    tag = random.choice(["tech", "city"])
                elif "夜・季節" in theme_ja:
                    tag = random.choice(["chill", "acoustic"])
                elif "エンタメ" in theme_ja:
                    tag = random.choice(["upbeat", "city"])
                elif "グルメ" in theme_ja:
                    tag = random.choice(["acoustic", "city", "chill"])
                else:
                    tag = random.choice(list(_JPOP_SUBGENRES.keys()))
                title, caption, lyrics, bpm = _compose_original_jpop(tag, recent_set)
                style_label = "J-Pop Vocal"
        else:  # world
            examples = self._get_examples() if self.use_builtin_examples else []
            if examples:
                ex = random.choice(examples)
                caption = str(ex["caption"])
                lyrics = str(ex.get("lyrics", ""))
                lang = str(ex.get("language") or "inst").upper()
                style_name = str(ex.get("style") or ex.get("family") or "World")
                title = f"{style_name} ({lang} #{ex['id']})"
                style_label = f"{lang} · {style_name}"
                bpm = 0
            else:
                w = random.choice(_WORLD_ORIG_STYLES)
                title = w["title"]
                caption = w["caption"]
                lyrics = random.choice(_INSTRUMENTAL_STRUCTURES)
                style_label = w["label"]
                bpm = int(w["bpm"])

        self._recent_titles.append(title)
        if len(self._recent_titles) > 40:
            self._recent_titles = self._recent_titles[-40:]

        # Weave topic & time-of-day mood/flavor directly into the ACE Music caption
        inspired_by = ""
        haru_request = ""
        theme_label_ja = ""
        if mood_ctx:
            extras: list[str] = []
            if mood_ctx.get("mood_en"):
                extras.append(f"Overall atmosphere: {mood_ctx['mood_en']}.")
            if mood_ctx.get("flavor_en"):
                extras.append(f"Sonic accents: {mood_ctx['flavor_en']}.")
            if extras:
                caption = f"{caption} {' '.join(extras)}"
            inspired_by = str(mood_ctx.get("topic_title", "")).strip()
            haru_request = str(mood_ctx.get("haru_request", "")).strip()
            theme_label_ja = str(mood_ctx.get("theme_label_ja", "")).strip()

        return {
            "style_id": chosen,
            "style_label": style_label,
            "title": title,
            "caption": caption,
            "lyrics": lyrics,
            "duration": target_dur,
            "bpm_hint": bpm or None,
            "inspired_by": inspired_by,
            "haru_request": haru_request,
            "theme_label_ja": theme_label_ja,
        }

    def generate_track(
        self,
        out_dir: Path,
        style: Optional[str] = None,
        duration_sec: Optional[int] = None,
        stop_event: Optional[threading.Event] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
        topic_context: Optional[dict[str, Any]] = None,
    ) -> GeneratedMusicSegment:
        """Generate one AI song via ACE Music V1 Flash and master it to 44.1kHz stereo WAV."""
        with self._lock:
            out_dir.mkdir(parents=True, exist_ok=True)
            self.ensure_ready(stop_event=stop_event, status_cb=progress_cb)

            spec = self._compose_spec(style=style, duration_sec=duration_sec, topic_context=topic_context)
            t0 = time.monotonic()
            logger.info(
                "Starting ACE Music track '%s' [%s] (target=%ds)",
                spec["title"],
                spec["style_label"],
                spec["duration"],
            )
            if progress_cb:
                progress_cb(f"composing ♪ {spec['title']} ({spec['style_label']})...")

            session = self.client.create_session(
                caption=spec["caption"],
                lyrics=spec["lyrics"],
                duration=spec["duration"],
                bpm=spec["bpm_hint"],
                streaming=True,
            )
            session_id = str(session["id"])
            seed = session.get("options", {}).get("seed")

            seen = 0
            bpm: Optional[float] = spec.get("bpm_hint")
            keyscale: Optional[str] = None
            abc_text = ""
            audio_sec = 0.0
            final_status = "running"
            error_msg = ""

            try:
                while True:
                    if stop_event and stop_event.is_set():
                        self.client.stop_session(session_id)
                        raise InterruptedError("Stopped during ACE Music generation.")

                    prev_seen = seen
                    page = self.client.get_events(session_id, since=seen)
                    evs = page.get("events", [])
                    for ev in evs:
                        seen = max(seen, int(ev.get("seq", seen)))
                        etype = ev.get("event")
                        if etype == "metadata":
                            md = ev.get("metadata") or {}
                            if md.get("bpm"):
                                bpm = float(md["bpm"])
                            if md.get("keyscale"):
                                keyscale = str(md["keyscale"])
                        elif etype == "abc":
                            txt = ev.get("text")
                            if isinstance(txt, str) and txt:
                                abc_text = txt
                        elif etype == "audio":
                            sr = int(ev.get("sample_rate") or 48000)
                            audio_sec = float(ev.get("end", 0)) / float(max(1, sr))
                            pct = min(99.0, (audio_sec / max(1.0, float(spec["duration"]))) * 100.0)
                            if progress_cb:
                                progress_cb(
                                    f"generating ♪ {spec['title']} ({pct:.0f}%, {audio_sec:.0f}s/{spec['duration']}s)"
                                )
                        elif etype == "lm_progress" and audio_sec <= 0:
                            stage = ev.get("stage", "plan")
                            if progress_cb:
                                progress_cb(f"generating ♪ {spec['title']} ({stage}...)")
                        elif etype == "error":
                            error_msg = str(ev.get("message", "unknown error"))

                    final_status = str(page.get("status", "running"))
                    # Drain all paged events (ABC score spans multiple pages) before exiting or sleeping
                    if evs and seen > prev_seen:
                        continue
                    if final_status in ("complete", "stopped", "failed", "paused"):
                        break
                    time.sleep(1.0)
            except Exception:
                raise

            if final_status != "complete":
                raise AceMusicError(f"ACE Music session {session_id} ended with status={final_status}: {error_msg}")

            if progress_cb:
                progress_cb(f"mastering ♪ {spec['title']}...")

            wav_bytes = self.client.download_wav(session_id)

            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            rand_id = random.randint(1000, 9999)
            base_name = f"seg_{stamp}_{rand_id}"
            raw_48k = out_dir / f".{base_name}.raw48k.wav"
            tmp_44k = out_dir / f"{base_name}.tmp.wav"
            final_wav = out_dir / f"{base_name}.wav"
            meta_path = out_dir / f"{base_name}.json"

            try:
                raw_48k.write_bytes(wav_bytes)
                # Probe exact duration of the generated 48kHz WAV
                with wave.open(str(raw_48k), "rb") as wf:
                    raw_dur = wf.getnframes() / float(max(1, wf.getframerate()))

                # Resample 48kHz -> 44.1kHz stereo s16le with smooth fade-in / fade-out
                fade = min(self.fade_sec, max(0.2, raw_dur * 0.08))
                fade_out_start = max(0.0, raw_dur - fade)
                af = f"afade=t=in:st=0:d={fade:.2f},afade=t=out:st={fade_out_start:.2f}:d={fade:.2f}"
                cmd = [
                    "ffmpeg",
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    str(raw_48k),
                    "-af",
                    af,
                    "-ar",
                    str(TARGET_SAMPLE_RATE),
                    "-ac",
                    str(TARGET_CHANNELS),
                    "-sample_fmt",
                    "s16",
                    "-f",
                    "wav",
                    str(tmp_44k),
                ]
                proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
                if proc.returncode != 0:
                    raise RuntimeError(f"FFmpeg resampling failed: {proc.stderr.strip()}")

                with wave.open(str(tmp_44k), "rb") as wf:
                    final_dur = wf.getnframes() / float(max(1, wf.getframerate()))

                detail_parts = [spec["style_label"]]
                if bpm:
                    detail_parts.append(f"{int(round(bpm))} BPM")
                if keyscale:
                    detail_parts.append(str(keyscale))
                if spec.get("theme_label_ja"):
                    detail_parts.append(f"テーマ連動: {spec['theme_label_ja']}")
                detail_parts.append("ACE Music V1 Flash")
                detail_str = " · ".join(detail_parts)

                transcript_lines, transcript_raw = _build_music_subtitles(
                    title=spec["title"],
                    style_label=spec["style_label"],
                    caption=spec["caption"],
                    lyrics=spec["lyrics"],
                    duration_sec=final_dur,
                    bpm=bpm,
                    keyscale=keyscale,
                    abc_text=abc_text,
                )
                if spec.get("haru_request"):
                    short_req = spec["haru_request"]
                    if len(short_req) > 54:
                        short_req = short_req[:53] + "…"
                    transcript_raw.insert(
                        1,
                        {
                            "t": 2.2,
                            "speaker": "♪ ハルの選曲",
                            "text": f"「{short_req}」",
                        },
                    )
                elif spec.get("inspired_by"):
                    short_topic = spec["inspired_by"]
                    if len(short_topic) > 42:
                        short_topic = short_topic[:41] + "…"
                    transcript_raw.insert(
                        1,
                        {
                            "t": 2.5,
                            "speaker": "♪ THEME",
                            "text": f"「{short_topic}」の雰囲気に合わせた選曲（{spec.get('theme_label_ja') or spec['style_label']}）",
                        },
                    )

                meta = {
                    "segment_type": "music",
                    "paired_talk_id": str((topic_context or {}).get("talk_id", "")),
                    "topic": {
                        "title": f"♪ {spec['title']}",
                        "detail": detail_str,
                        "source": f"acemusic:{spec['style_id']}",
                        "source_name": f"ACE Music ({spec['style_label']})",
                    },
                    "music": {
                        "session_id": session_id,
                        "title": spec["title"],
                        "style_id": spec["style_id"],
                        "style_label": spec["style_label"],
                        "caption": spec["caption"],
                        "lyrics": spec["lyrics"],
                        "bpm": bpm,
                        "keyscale": keyscale,
                        "seed": seed,
                    },
                    "duration_sec": round(final_dur, 2),
                    "generated_at": datetime.now().isoformat(timespec="seconds"),
                    "gen_sec": round(time.monotonic() - t0, 2),
                    "transcript_lines": transcript_lines,
                    "transcript_raw": transcript_raw,
                }
                meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
                tmp_44k.replace(final_wav)

                # Archive generated song permanently if archive_dir is configured (e.g. F:/ACEMusic)
                if self.archive_dir:
                    try:
                        arch_root = Path(self.archive_dir)
                        arch_root.mkdir(parents=True, exist_ok=True)
                        safe_title = "".join(
                            "_" if ch in '<>:"/\\|?*\r\n\t' else ch for ch in str(spec["title"])
                        ).strip(" .")[:60] or "track"
                        arch_stem = f"{stamp}_{safe_title}_{spec['style_id']}"
                        arch_audio = arch_root / f"{arch_stem}.{self.archive_format}"
                        arch_meta = arch_root / f"{arch_stem}.json"
                        if self.archive_format == "wav":
                            shutil.copy2(final_wav, arch_audio)
                        else:
                            arch_bytes = self.client.download_audio(session_id, fmt=self.archive_format)
                            arch_audio.write_bytes(arch_bytes)
                        arch_meta.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
                        logger.info("Archived ACE Music track to %s", arch_audio)
                    except Exception as arch_exc:
                        logger.warning("Failed to archive track to %s: %s", self.archive_dir, arch_exc)
            finally:
                for p in (raw_48k, tmp_44k):
                    try:
                        if p.exists():
                            p.unlink()
                    except OSError:
                        pass

            gen_sec = time.monotonic() - t0
            logger.info(
                "Generated ACE Music segment '%s' (%.1fs audio in %.1fs -> %s)",
                spec["title"],
                final_dur,
                gen_sec,
                final_wav.name,
            )
            return GeneratedMusicSegment(
                title=spec["title"],
                style_id=spec["style_id"],
                style_label=spec["style_label"],
                wav_path=final_wav,
                meta_path=meta_path,
                duration_sec=final_dur,
                gen_sec=gen_sec,
                session_id=session_id,
                bpm=bpm,
                keyscale=keyscale,
                seed=seed,
            )


class ProgramProducerWorker:
    """Unified background producer supporting `talk`, `music`, and `talk_music` program modes.

    In `talk_music` mode on 8-12 GB GPUs (`vram_exclusive: true`), cleanly releases Haru-4B's
    VRAM before generating music with ACE Music V1 Flash, and shuts down the ACE Music
    service before reloading Haru-4B for the next talk corner.
    """

    def __init__(
        self,
        mode: str,
        config: dict,
        base_dir: Path,
        haru_engine: Optional[Any] = None,
        topic_manager: Optional[Any] = None,
        music_engine: Optional[AceMusicEngine] = None,
    ):
        self.mode = mode  # "talk" | "music" | "talk_music"
        self.config = config
        self.base_dir = base_dir
        self.haru_engine = haru_engine
        self.topic_manager = topic_manager
        self.music_engine = music_engine

        qcfg = config.get("queue", {})
        pcfg = config.get("program", {})
        self.queue_dir = base_dir / qcfg.get("dir", "queue")
        self.max_segments = int(qcfg.get("max_segments", 4))
        self.poll_interval = float(qcfg.get("poll_interval_sec", 2.0))

        self.talk_count = max(1, int(pcfg.get("talk_count", 1)))
        self.music_count = max(1, int(pcfg.get("music_count", 1)))
        self.start_with = str(pcfg.get("start_with", "talk")).strip().lower()
        self.vram_exclusive = bool(pcfg.get("vram_exclusive", True))

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.status_text = "idle"
        self.last_error: Optional[str] = None
        self._last_topic_context: Optional[dict[str, Any]] = None
        self._slot_index = 0

    def _next_unpaired_talk_context_from_queue(self, queued: list[Path]) -> Optional[dict[str, Any]]:
        """Find the oldest talk segment in queue that does not yet have a paired music track."""
        paired_ids: set[str] = set()
        talks: list[tuple[Path, dict[str, Any]]] = []
        for p in queued:
            meta_p = p.with_suffix(".json")
            if not meta_p.exists():
                continue
            try:
                data = json.loads(meta_p.read_text(encoding="utf-8"))
            except Exception:
                continue
            kind = str(data.get("segment_type", "talk")).lower()
            if kind == "music":
                pid = str(data.get("paired_talk_id", "")).strip()
                if pid:
                    paired_ids.add(pid)
            else:
                talks.append((p, data))

        for p, data in talks:
            if p.stem not in paired_ids:
                tmeta = data.get("topic") or {}
                if tmeta.get("title"):
                    return {
                        "talk_id": p.stem,
                        "title": str(tmeta.get("title", "")),
                        "detail": str(tmeta.get("detail", "")),
                        "source_name": str(tmeta.get("source_name", "")),
                        "haru_song_request": str(data.get("haru_song_request", "")),
                    }
        return None

    def queued_wavs(self) -> list[Path]:
        if not self.queue_dir.exists():
            return []
        return sorted(
            p
            for p in self.queue_dir.iterdir()
            if p.is_file() and p.suffix == ".wav" and not p.name.endswith(".tmp.wav")
        )

    def _queue_kind_counts(self, queued: list[Path]) -> tuple[int, int]:
        talk_n = 0
        music_n = 0
        for p in queued:
            meta_p = p.with_suffix(".json")
            kind = "talk"
            if meta_p.exists():
                try:
                    kind = str(json.loads(meta_p.read_text(encoding="utf-8")).get("segment_type", "talk")).lower()
                except Exception:
                    pass
            if kind == "music":
                music_n += 1
            else:
                talk_n += 1
        return talk_n, music_n

    def _next_segment_kind(self, queued: Optional[list[Path]] = None) -> str:
        if self.mode == "talk":
            return "talk"
        if self.mode == "music":
            return "music"
        if queued:
            talk_n, music_n = self._queue_kind_counts(queued)
            # Balance existing queue first (e.g. if leftover talk files exist, generate music immediately)
            if talk_n > 0 and music_n == 0:
                return "music"
            if music_n > 0 and talk_n == 0:
                return "talk"
        cycle = (
            (["talk"] * self.talk_count + ["music"] * self.music_count)
            if self.start_with != "music"
            else (["music"] * self.music_count + ["talk"] * self.talk_count)
        )
        kind = cycle[self._slot_index % len(cycle)]
        return kind

    def start(self) -> None:
        self.queue_dir.mkdir(parents=True, exist_ok=True)
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="ProgramProducer", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=8.0)
        if self.haru_engine is not None:
            try:
                self.haru_engine.close()
            except Exception:
                pass

    def _loop(self) -> None:
        logger.info(
            "ProgramProducerWorker started (mode=%s, target_queue=%d, vram_exclusive=%s)",
            self.mode,
            self.max_segments,
            self.vram_exclusive,
        )
        while not self._stop_event.is_set():
            try:
                queued = self.queued_wavs()
                if len(queued) >= self.max_segments:
                    self.status_text = f"standby ({self.mode}, queue full: {len(queued)}/{self.max_segments})"
                    self._stop_event.wait(self.poll_interval)
                    continue

                kind = self._next_segment_kind(queued)
                if kind == "talk":
                    assert self.haru_engine is not None and self.topic_manager is not None
                    if self.vram_exclusive and self.music_engine is not None and self.music_engine.is_running():
                        self.status_text = "switching GPU: stopping ACE Music for Haru-4B..."
                        self.music_engine.shutdown_service()

                    topic = self.topic_manager.next_topic(mark=True)
                    self.status_text = f"generating talk: {topic.title} (0%)"
                    self.last_error = None

                    def _on_talk_progress(
                        done: int, total: int, pct: float, _eta_s: float, eta_str: str
                    ) -> None:
                        self.status_text = (
                            f"generating talk: {topic.title} ({pct:.0f}%, {done}/{total} frames, {eta_str})"
                        )

                    seg = self.haru_engine.generate_segment(
                        topic=topic,
                        out_dir=self.queue_dir,
                        stop_event=self._stop_event,
                        progress_cb=_on_talk_progress,
                        next_is_music=(self.mode == "talk_music"),
                    )
                    self._last_topic_context = {
                        "talk_id": seg.wav_path.stem,
                        "title": getattr(topic, "title", ""),
                        "detail": getattr(topic, "detail", ""),
                        "source_name": getattr(topic, "source_name", ""),
                        "haru_song_request": getattr(seg, "haru_song_request", ""),
                    }
                    self._slot_index += 1

                else:  # music
                    assert self.music_engine is not None
                    if self.vram_exclusive and self.haru_engine is not None:
                        self.status_text = "switching GPU: unloading Haru-4B for ACE Music..."
                        self.haru_engine.close()

                    self.last_error = None
                    # Always pair with the oldest unpaired talk in queue first so playback order matches 1:1
                    topic_ctx = self._next_unpaired_talk_context_from_queue(queued) or self._last_topic_context
                    if topic_ctx is self._last_topic_context:
                        self._last_topic_context = None

                    def _on_music_progress(msg: str) -> None:
                        self.status_text = msg

                    self.music_engine.generate_track(
                        out_dir=self.queue_dir,
                        stop_event=self._stop_event,
                        progress_cb=_on_music_progress,
                        topic_context=topic_ctx,
                    )
                    self._slot_index += 1

            except InterruptedError:
                break
            except Exception as exc:
                self.last_error = str(exc)
                self.status_text = f"error: {exc}"
                logger.exception("ProgramProducerWorker error: %s", exc)
                self._stop_event.wait(5.0)
        self.status_text = "stopped"
        logger.info("ProgramProducerWorker stopped.")
