#!/usr/bin/env python3
"""
colabd model & engine registry (single source of truth for bash CLI/TUI & remote supervisor).
Pure Python standard library (Python 3.9+ compatible).
"""

from __future__ import annotations

import copy
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

FIELD_SEP = "\x1f"

ENGINES: Dict[str, Dict[str, Any]] = {
    "strata": {
        "id": "strata",
        "name": "Strata",
        "repo": "https://github.com/Niko1221/Strata",
        "desc": "Niko1221/Strata — 预编译 CUDA 极速启动（驱动低时自动源码回退），适配 Free T4 Inkling-2-Mini / Qwen3.8 / Qwen3.6 / Hy4-Flash",
        "min_prebuilt_driver": [575, 51],
    },
    "maya": {
        "id": "maya",
        "name": "Project Maya",
        "repo": "https://github.com/mw00/project-maya",
        "desc": "mw00/project-maya — 300B–750B 旗舰 MoE 三层内存引擎，支持 DeepSeek-V4.1 / GLM-5.3 / MiniMax-M3.1 / Hy4-Flash / Inkling-2-Mini",
    },
}

TIERS: List[Dict[str, str]] = [
    {"id": "free", "title": "Free / 入门卡推荐 (T4 16GB, 标准内存)", "short": "Free T4"},
    {"id": "mid", "title": "中端卡推荐 (L4 24GB / A100 40GB / High-RAM)", "short": "中端 L4"},
    {"id": "flagship", "title": "旗舰卡推荐 (A100 80GB / G4 96GB / H100 80GB)", "short": "旗舰 G4/A100"},
    {"id": "custom", "title": "自定义 Hugging Face 仓库 / 量化模型", "short": "自定义"},
]

ALIASES: Dict[str, str] = {
    "inkling-2-mini": "maya-inkling-2-mini",
}

_INKLING_STRATA_REPO = "SC117/Inkling-2-Mini-abliterated-Strata"
_INKLING_STRATA_VISION = "Inkling-2-Mini-Vision.strata"
_INKLING_STRATA_EXTRAS = [_INKLING_STRATA_VISION, "tokenizer.json", "chat_template.jinja"]
_DS4_ABLIT_REPO = "orcarouter/DeepSeek-V4.1-Flash-1017-abliterated-GGUF"
_DS4_ABLIT_URL = f"https://huggingface.co/{_DS4_ABLIT_REPO}"


def _preset(
    preset_id: str,
    engine: str,
    tier: str,
    title: str,
    desc: str,
    *,
    gpu: str,
    disk_gb: int,
    mem_gb: int,
    cache_subdir: str,
    high_mem: bool = True,
    context: int = 65536,
    storage: str = "local_nvme",
    has_engram: bool = False,
    engram_gb: int = 0,
    requires_hf_token: bool = False,
    hf_gated_url: str = "",
    strata: Optional[Dict[str, Any]] = None,
    maya: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    spec: Dict[str, Any] = {
        "id": preset_id,
        "engine": engine,
        "tier": tier,
        "title": title,
        "desc": desc,
        "recommended_gpu": gpu,
        "recommended_high_mem": high_mem,
        "recommended_context": context,
        "recommended_storage": storage,
        "disk_gb": disk_gb,
        "mem_gb": mem_gb,
        "has_engram": has_engram,
        "engram_gb": engram_gb,
        "requires_hf_token": requires_hf_token,
        "hf_gated_url": hf_gated_url,
        "cache_subdir": cache_subdir,
    }
    if strata is not None:
        spec["strata"] = strata
    if maya is not None:
        spec["maya"] = maya
    return spec


def _strata_hf_inkling(model_tag: str, model_file: str) -> Dict[str, Any]:
    return {
        "family": "inkling-2-mini",
        "model": model_tag,
        "source": "hf_files",
        "hf_repo": _INKLING_STRATA_REPO,
        "model_file": model_file,
        "extra_files": list(_INKLING_STRATA_EXTRAS),
        "vision_file": _INKLING_STRATA_VISION,
    }


def _strata_catalog(family: str, model: str) -> Dict[str, Any]:
    return {"family": family, "model": model, "source": "catalog"}


def _maya_spec(model_arg: str, family: str, **extra: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {"model_arg": model_arg, "family": family}
    out.update(extra)
    return out


PRESETS: List[Dict[str, Any]] = [
    # ------------------------------------------------------------------
    # Tier 1: Free / Entry (T4 16GB, Standard RAM)
    # ------------------------------------------------------------------
    _preset(
        "strata-inkling-uncensored-sq10", "strata", "free",
        "Inkling-2-Mini Uncensored · SQ-10",
        "SC117 去审查原生 .strata SQ-10 (~9.75 GiB, Free T4 16GB 全显存直装首选, 含 DSpark 与 BF16 视觉)",
        gpu="T4", high_mem=False, context=65536, disk_gb=13, mem_gb=12,
        cache_subdir="Inkling-2-Mini-Abliterated-Strata",
        strata=_strata_hf_inkling("SQ-10", "Inkling-2-Mini-SQ-10-abliterated.strata"),
    ),
    _preset(
        "strata-inkling-uncensored-sq15", "strata", "free",
        "Inkling-2-Mini Uncensored · SQ-15",
        "SC117 去审查原生 .strata SQ-15 (~13.36 GiB, 高精度档, 适配 T4 16GB / L4 24GB)",
        gpu="T4", high_mem=False, context=32768, disk_gb=17, mem_gb=16,
        cache_subdir="Inkling-2-Mini-Abliterated-Strata",
        strata=_strata_hf_inkling("SQ-15", "Inkling-2-Mini-SQ-15-abliterated.strata"),
    ),
    _preset(
        "strata-inkling-uncensored-gguf", "strata", "free",
        "Inkling-2-Mini Uncensored · AD-IQ3_S GGUF",
        "AtomicChat 去审查 GGUF AD-IQ3_S (~13.34 GB, Strata 引擎自动配 Vision 与 DSpark)",
        gpu="T4", high_mem=False, context=32768, disk_gb=17, mem_gb=16,
        cache_subdir="Inkling-2-Mini-Uncensored-GGUF",
        strata={
            "family": "inkling-2-mini",
            "model": "UD-Q3_K_XL",
            "source": "hf_files",
            "hf_repo": "AtomicChat/Inkling-2-Mini-Uncensored-GGUF",
            "model_file": "Inkling-2-Mini-Uncensored-AD-IQ3_S.gguf",
            "extra_files": [],
        },
    ),
    _preset(
        "strata-inkling-sq10", "strata", "free",
        "Inkling-2-Mini 官方 · SQ-10",
        "Strata 官方目录原版 SQ-10 (~10.5 GB, Free T4 16GB 全卡极速运行)",
        gpu="T4", high_mem=False, context=65536, disk_gb=13, mem_gb=12,
        cache_subdir="strata-data/models/inkling-2-mini",
        strata=_strata_catalog("inkling-2-mini", "SQ-10"),
    ),
    _preset(
        "strata-inkling-sq15", "strata", "free",
        "Inkling-2-Mini 官方 · SQ-15",
        "Strata 官方目录原版 SQ-15 (~14.3 GB, 旗舰质量档, 适合 T4 混合 / L4 全卡)",
        gpu="T4", high_mem=False, context=32768, disk_gb=18, mem_gb=16,
        cache_subdir="strata-data/models/inkling-2-mini",
        strata=_strata_catalog("inkling-2-mini", "SQ-15"),
    ),
    _preset(
        "maya-inkling-2-mini", "maya", "free",
        "Inkling-2-Mini 26B (Project Maya)",
        "Project Maya 版 Unsloth UD-Q4_K_XL (~18.3 GB, 内置拒绝消融向量 --ablation on)",
        gpu="T4", high_mem=False, context=32768, disk_gb=22, mem_gb=24,
        cache_subdir="Inkling-2-Mini",
        maya=_maya_spec("inkling-2-mini", "ik2"),
    ),
    # ------------------------------------------------------------------
    # Tier 2: Mid-range (L4 24GB / A100 40GB / High-RAM)
    # ------------------------------------------------------------------
    _preset(
        "strata-inkling-uncensored-sq20", "strata", "mid",
        "Inkling-2-Mini Uncensored · SQ-20 无损",
        "SC117 去审查无损 BF16 SQ-20 (~18.02 GiB, L4 24GB 全卡满速)",
        gpu="L4", disk_gb=22, mem_gb=22,
        cache_subdir="Inkling-2-Mini-Abliterated-Strata",
        strata=_strata_hf_inkling("SQ-20", "Inkling-2-Mini-SQ-20-abliterated.strata"),
    ),
    _preset(
        "strata-qwen36-q4", "strata", "mid",
        "Qwen3.6-35B-A3B · UD-Q4_K_XL",
        "Qwen3.6-35B-A3B Unsloth 4-bit MoE (~22.9 GB, 支持图片与多路并发, 推荐 L4 24GB)",
        gpu="L4", disk_gb=28, mem_gb=32,
        cache_subdir="strata-data/models/qwen36",
        strata=_strata_catalog("qwen36", "UD-Q4_K_XL"),
    ),
    _preset(
        "strata-qwen38-coder", "strata", "mid",
        "Qwen3.8-Flash-Next Coder · IQ1_M",
        "ISTA-DASLab 代码专精版 (~66 GB 含查表, SWE-bench 91% 保留, 需 High-RAM)",
        gpu="L4", disk_gb=70, mem_gb=36,
        cache_subdir="strata-data/models/coder",
        strata=_strata_catalog("coder", "IQ1_M"),
    ),
    _preset(
        "strata-qwen38-gyro-s", "strata", "mid",
        "Qwen3.8-Flash-Next · Gyro-S",
        "agentionai Gyro-S 最小内存通用版 (~58.5 GB 含查表, 约 30 GB RAM+VRAM)",
        gpu="L4", disk_gb=66, mem_gb=32,
        cache_subdir="strata-data/models/gyro",
        strata=_strata_catalog("gyro", "Gyro-S"),
    ),
    _preset(
        "strata-qwen38-q2", "strata", "mid",
        "Qwen3.8-Flash-Next · ISTA Q2_0",
        "ISTA-DASLab Q2_0 极速通用版 (~74 GB 含查表与 MTP, 适合 L4 High-RAM / A100)",
        gpu="L4", disk_gb=80, mem_gb=48,
        cache_subdir="strata-data/models/qwen",
        strata=_strata_catalog("qwen", "Q2_0"),
    ),
    _preset(
        "glm-maya-xs", "maya", "mid",
        "GLM-5.3-Flash 321B · Maya-XS",
        "GLM-5.3-Flash 321B Maya-XS 轻量测试档 (~73.4 GB, 无 Engram 外挂表)",
        gpu="L4", disk_gb=78, mem_gb=84,
        cache_subdir="Maya-XS",
        maya=_maya_spec("glm-maya-xs", "glm"),
    ),
    _preset(
        "glm-maya-s24", "maya", "mid",
        "GLM-5.3-Flash 321B · Maya-S24",
        "GLM-5.3-Flash 321B Maya-S24 (~94.7 GB, 专为 24GB 显存 L4 优化 4-bit Attention)",
        gpu="L4", disk_gb=102, mem_gb=108,
        cache_subdir="Maya-S24",
        maya=_maya_spec("glm-maya-s24", "glm"),
    ),
    _preset(
        "hy4-flash-maya-xs", "maya", "mid",
        "Tencent Hy4-Flash 220B · Maya-XS",
        "腾讯 Hy4-Flash 220B Maya-XS (~44.8 GB 权重 + 63.4 GB SSD Engram, ~64 GB 内存池)",
        gpu="L4", context=32768, disk_gb=116, mem_gb=64, engram_gb=63,
        cache_subdir="Hy4-Flash-Maya-XS",
        maya=_maya_spec("hy4-flash-maya-xs", "hy4"),
    ),
    # ------------------------------------------------------------------
    # Tier 3: Flagship (A100 80GB / G4 96GB / H100 80GB)
    # ------------------------------------------------------------------
    _preset(
        "ds4-abliterated-128g", "maya", "flagship",
        "DeepSeek-V4.1-Flash Uncensored · Mix-128G",
        "DeepSeek-V4.1-Flash-1017 Uncensored Mix-128G (~114 GB 权重 + 161 GB Engram, 需 HF Token)",
        gpu="G4", storage="auto", disk_gb=285, mem_gb=128,
        has_engram=True, engram_gb=161, requires_hf_token=True, hf_gated_url=_DS4_ABLIT_URL,
        cache_subdir="DeepSeek-V4.1-Flash-1017-abliterated-GGUF/Mix-128G",
        maya=_maya_spec(
            "DeepSeek-V4.1-Flash-1017", "ds4",
            ds4_quant="abliterated-128g",
            drive_direct_hf={"hf_repo": _DS4_ABLIT_REPO, "hf_subdir": "Mix-128G"},
        ),
    ),
    _preset(
        "ds4-abliterated-256g", "maya", "flagship",
        "DeepSeek-V4.1-Flash Uncensored · Mix-256G",
        "DeepSeek-V4.1-Flash-1017 Uncensored Mix-256G (~236 GB 权重 + 161 GB Engram, 高精度需 HF Token)",
        gpu="G4", storage="auto", disk_gb=405, mem_gb=256,
        has_engram=True, engram_gb=161, requires_hf_token=True, hf_gated_url=_DS4_ABLIT_URL,
        cache_subdir="DeepSeek-V4.1-Flash-1017-abliterated-GGUF/Mix-256G",
        maya=_maya_spec(
            "DeepSeek-V4.1-Flash-1017", "ds4",
            ds4_quant="abliterated-256g",
            drive_direct_hf={"hf_repo": _DS4_ABLIT_REPO, "hf_subdir": "Mix-256G"},
        ),
    ),
    _preset(
        "deepseek-maya-xs", "maya", "flagship",
        "DeepSeek-V4.1-Flash 748B · Maya-XS",
        "DeepSeek-V4.1-Flash-1017 Maya-XS (~116 GB 权重 + 161 GB Engram, 免 HF Token, 自带 2-bit 投机器)",
        gpu="G4", storage="auto", disk_gb=280, mem_gb=128, has_engram=True, engram_gb=161,
        cache_subdir="DeepSeek-V4.1-Flash-1017-Maya-XS",
        maya=_maya_spec("deepseek-maya-xs", "ds4"),
    ),
    _preset(
        "deepseek-maya-s", "maya", "flagship",
        "DeepSeek-V4.1-Flash 748B · Maya-S",
        "DeepSeek-V4.1-Flash-1017 Maya-S (~179 GB 权重 + 161 GB Engram, 免 HF Token, 92.6% 首字一致)",
        gpu="G4", storage="auto", disk_gb=345, mem_gb=192, has_engram=True, engram_gb=161,
        cache_subdir="DeepSeek-V4.1-Flash-1017-Maya-S",
        maya=_maya_spec("deepseek-maya-s", "ds4"),
    ),
    _preset(
        "glm-5.3-maya-xs", "maya", "flagship",
        "GLM-5.3 744B · Maya-XS",
        "GLM-5.3 744B 满血旗舰 Maya-XS (~170 GB, G4 272GB 内存池全内存常驻, 免 HF Token)",
        gpu="G4", disk_gb=178, mem_gb=192,
        cache_subdir="GLM-5.3-Maya-XS",
        maya=_maya_spec("glm-5.3-maya-xs", "glm"),
    ),
    _preset(
        "glm-maya-m-derisked", "maya", "flagship",
        "GLM-5.3-Flash 321B · Maya-M-Derisked",
        "GLM-5.3-Flash 321B 去拒绝权重版 (~116 GB, 无 Engram 外挂表, 免 HF Token)",
        gpu="G4", disk_gb=122, mem_gb=140,
        cache_subdir="Maya-M-Derisked",
        maya=_maya_spec("glm-maya-m-derisked", "glm"),
    ),
    _preset(
        "glm-maya-l", "maya", "flagship",
        "GLM-5.3-Flash 321B · Maya-L",
        "GLM-5.3-Flash 321B Maya-L (~156.3 GB, 99.2% FP8 零样本精度)",
        gpu="G4", disk_gb=164, mem_gb=176,
        cache_subdir="Maya-L",
        maya=_maya_spec("glm-maya-l", "glm"),
    ),
    _preset(
        "minimax-maya-xs", "maya", "flagship",
        "MiniMax-M3.1-Flash 428B · Maya-XS",
        "MiniMax-M3.1-Flash 428B Maya-XS (~93 GB, 多模态 + DSpark 投机解码, 1M 上下文)",
        gpu="G4", disk_gb=100, mem_gb=112,
        cache_subdir="MiniMax-M3.1-Flash-Maya-XS",
        maya=_maya_spec("minimax-maya-xs", "mm3"),
    ),
    _preset(
        "minimax-maya-s", "maya", "flagship",
        "MiniMax-M3.1-Flash 428B · Maya-S",
        "MiniMax-M3.1-Flash 428B Maya-S (~122 GB, 更高精度 ~2.1 bit 专家)",
        gpu="G4", disk_gb=130, mem_gb=144,
        cache_subdir="MiniMax-M3.1-Flash-Maya-S",
        maya=_maya_spec("minimax-maya-s", "mm3"),
    ),
    _preset(
        "hy4-flash-maya-m", "maya", "flagship",
        "Tencent Hy4-Flash 220B · Maya-M",
        "腾讯 Hy4-Flash 220B Maya-M (~68.4 GB 权重 + 63.4 GB SSD Engram, 3–4 bit 专家)",
        gpu="A100", disk_gb=138, mem_gb=96, engram_gb=63,
        cache_subdir="Hy4-Flash-Maya-M",
        maya=_maya_spec("hy4-flash-maya-m", "hy4"),
    ),
    _preset(
        "hy4-flash-maya-l", "maya", "flagship",
        "Tencent Hy4-Flash 220B · Maya-L",
        "腾讯 Hy4-Flash 220B Maya-L (~89.5 GB 权重 + 63.4 GB SSD Engram, 4–5 bit 高精度)",
        gpu="G4", disk_gb=160, mem_gb=128, engram_gb=63,
        cache_subdir="Hy4-Flash-Maya-L",
        maya=_maya_spec("hy4-flash-maya-l", "hy4"),
    ),
    _preset(
        "strata-qwen38-iq3s", "strata", "flagship",
        "Qwen3.8-Flash-Next · ISTA IQ3_S",
        "ISTA-DASLab IQ3_S 最佳通用质量档 (~82 GB 含查表与 MTP, 推荐 A100 / G4)",
        gpu="A100", context=131072, disk_gb=86, mem_gb=64,
        cache_subdir="strata-data/models/qwen",
        strata=_strata_catalog("qwen", "IQ3_S"),
    ),
    _preset(
        "strata-qwen38-unsloth-q4", "strata", "flagship",
        "Qwen3.8-Flash-Next · Unsloth UD-Q4_K_XL",
        "Unsloth 4-bit 动态量化 (~111 GB, 93.1% Q8 首字一致, 推荐 G4 / A100 High-RAM)",
        gpu="G4", context=131072, disk_gb=120, mem_gb=96,
        cache_subdir="strata-data/models/unsloth",
        strata=_strata_catalog("unsloth", "UD-Q4_K_XL"),
    ),
    _preset(
        "strata-hy4-sq96", "strata", "flagship",
        "Tencent Hy4-Flash · Strata SQ-96",
        "Strata 原生 strata-hy4 SQ-96 (~89.6 GB + 67.6 GB Engram, 内置 DFly2 投机解码)",
        gpu="G4", disk_gb=164, mem_gb=96, engram_gb=68,
        cache_subdir="strata-data/models/hy4-flash",
        strata=_strata_catalog("hy4-flash", "SQ-96"),
    ),
    # ------------------------------------------------------------------
    # Tier 4: Custom HF Repo / Quant
    # ------------------------------------------------------------------
    _preset(
        "strata-custom-hf", "strata", "custom",
        "Strata 自定义 Hugging Face 仓库 / 文件",
        "自定义 HF Repo + .strata/.gguf 文件名 (或 Strata 家族/量化)，并发直落目标盘",
        gpu="T4", high_mem=False, context=32768, disk_gb=30, mem_gb=24,
        cache_subdir="Custom-Strata",
        strata={"family": "inkling-2-mini", "model": "SQ-15", "source": "custom_hf"},
    ),
    _preset(
        "maya-custom", "maya", "custom",
        "Project Maya 自定义模型 ID / HF 仓库",
        "直接传递 Project Maya --model/--ds4-quant 参数，或从自定义 HF Repo 拉取权重并 --model-dir 运行",
        gpu="G4", disk_gb=140, mem_gb=140,
        cache_subdir="Custom-Maya",
        maya=_maya_spec("", "custom"),
    ),
]

PRESET_BY_ID: Dict[str, Dict[str, Any]] = {p["id"]: p for p in PRESETS}

_SIZE_HINTS: Dict[str, Tuple[Tuple[str, ...], str]] = {
    "inkling-2-mini": (
        (
            "SQ-20", "SQ-15", "SQ-10",
            "UD-Q8_K_XL", "UD-Q4_K_XL", "UD-Q4_K_M", "UD-IQ4_XS",
            "UD-Q3_K_XL", "UD-IQ3_XXS", "UD-Q2_K_XL", "UD-IQ2_XXS",
            "UD-IQ1_M", "UD-IQ1_S",
        ),
        "SQ-15",
    ),
    "hy4-flash": (("SQ-128", "SQ-96", "SQ-64"), "SQ-64"),
    "qwen36": (("Q8_0", "UD-Q6_K_XL", "UD-Q4_K_XL"), "UD-Q4_K_XL"),
    "gyro": (("Gyro-M",), "Gyro-S"),
    "coder": ((), "IQ1_M"),
}
_DEFAULT_SIZE_HINTS = (
    "IQ3_S", "IQ3_XXS", "IQ2_XS", "Q2_0",
    "UD-IQ4_XS", "UD-Q4_K_XL", "UD-Q5_K_XL", "UD-Q6_K_XL", "Q8_0",
)


def canonical_preset_id(preset_id: str) -> str:
    pid = (preset_id or "").strip()
    return ALIASES.get(pid, pid)


def _safe_subdir_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (name or "").strip()).strip("._-")
    return cleaned or "custom"


def infer_strata_size_hint(filename: str, family: str) -> str:
    low = (filename or "").lower()
    fam = (family or "inkling-2-mini").lower()
    tags, fallback = _SIZE_HINTS.get(fam, (_DEFAULT_SIZE_HINTS, "IQ2_XS"))
    for tag in tags:
        if tag.lower() in low:
            return tag
    if fam == "inkling-2-mini":
        for needle, mapped in (("q4", "UD-Q4_K_M"), ("iq3", "UD-Q3_K_XL"), ("q3", "UD-Q3_K_XL"), ("iq2", "UD-Q2_K_XL"), ("q2", "UD-Q2_K_XL"), ("iq1", "UD-IQ1_M")):
            if needle in low:
                return mapped
    return fallback


def resolve_spec(
    preset_id: str,
    engine_override: str = "auto",
    custom_hf_repo: str = "",
    custom_hf_file: str = "",
    custom_engine_family: str = "",
) -> Dict[str, Any]:
    """Resolve complete runtime spec for a preset (including custom HF presets and unknown fallback)."""
    cid = canonical_preset_id(preset_id)
    base = PRESET_BY_ID.get(cid)
    if base is not None:
        spec = copy.deepcopy(base)
    else:
        eng = engine_override if engine_override in ENGINES else "maya"
        is_strata = eng == "strata"
        spec = _preset(
            cid or "ds4-abliterated-128g",
            eng,
            "custom",
            cid or "custom",
            f"自定义模型 ({cid})",
            gpu="T4" if is_strata else "G4",
            high_mem=not is_strata,
            context=32768 if is_strata else 65536,
            disk_gb=30 if is_strata else 120,
            mem_gb=24 if is_strata else 140,
            cache_subdir=_safe_subdir_name(cid),
            strata=_strata_catalog(custom_engine_family or "inkling-2-mini", cid) if is_strata else None,
            maya=_maya_spec(cid, "custom") if not is_strata else None,
        )

    if engine_override in ENGINES:
        spec["engine"] = engine_override

    if spec["id"] == "strata-custom-hf":
        fam = (custom_engine_family or "inkling-2-mini").strip() or "inkling-2-mini"
        repo = (custom_hf_repo or "").strip()
        mfile = (custom_hf_file or "").strip()
        if repo:
            spec["cache_subdir"] = "Custom-Strata/" + _safe_subdir_name(repo.replace("/", "__"))
            spec["title"] = f"Strata 自定义 · {repo}" + (f" ({mfile})" if mfile else "")
            spec["desc"] = f"Strata [{fam}] HF: {repo}" + (f" / {mfile}" if mfile else "")
            spec["strata"] = {
                "family": fam,
                "model": infer_strata_size_hint(mfile, fam),
                "source": "hf_files",
                "hf_repo": repo,
                "model_file": mfile,
                "extra_files": [],
            }
        elif mfile:
            spec["title"] = f"Strata 目录 · {fam}/{mfile}"
            spec["desc"] = f"Strata 官方目录模型 --family {fam} --model {mfile}"
            spec["strata"] = _strata_catalog(fam, mfile)
        else:
            spec["strata"] = {
                "family": fam,
                "model": "SQ-15" if fam == "inkling-2-mini" else "IQ2_XS",
                "source": "custom_hf",
                "hf_repo": "",
                "model_file": "",
                "extra_files": [],
            }
    elif spec["id"] == "maya-custom":
        raw_arg = (custom_engine_family or "").strip()
        repo = (custom_hf_repo or "").strip()
        mfile = (custom_hf_file or "").strip()
        maya_cfg: Dict[str, Any] = _maya_spec(raw_arg, "custom")
        if raw_arg.startswith("ds4:"):
            maya_cfg.update({"model_arg": "DeepSeek-V4.1-Flash-1017", "ds4_quant": raw_arg[4:].strip(), "family": "ds4"})
            spec.update({"has_engram": True, "engram_gb": 161, "disk_gb": 300})
        elif raw_arg.startswith("hy4:"):
            maya_cfg.update({"model_arg": "Hy4-Flash", "hy4_quant": raw_arg[4:].strip(), "family": "hy4"})
        if repo:
            maya_cfg.update({"hf_repo": repo, "model_file": mfile})
            spec["cache_subdir"] = "Custom-Maya/" + _safe_subdir_name(repo.replace("/", "__"))
            spec["title"] = f"Maya 自定义 · {repo}"
            spec["desc"] = f"Project Maya HF: {repo}" + (f" ({mfile})" if mfile else "") + (f" [--model {raw_arg}]" if raw_arg else "")
        elif raw_arg:
            spec["title"] = f"Maya 自定义 · {raw_arg}"
            spec["desc"] = f"Project Maya 自定义模型参数: {raw_arg}"
            spec["cache_subdir"] = "Custom-Maya/" + _safe_subdir_name(raw_arg)
        spec["maya"] = maya_cfg

    return spec


_FLAG_ALIASES = {
    "high_mem_flag": "recommended_high_mem",
    "has_engram_flag": "has_engram",
    "requires_hf_token_flag": "requires_hf_token",
}


def _format_field(spec: Dict[str, Any], field: str) -> str:
    if field in _FLAG_ALIASES:
        return "1" if spec.get(_FLAG_ALIASES[field]) else "0"
    val = spec.get(field, "")
    if isinstance(val, bool):
        return "1" if val else "0"
    if isinstance(val, (dict, list)):
        return json.dumps(val, ensure_ascii=False)
    return "" if val is None else str(val)


def _print_field(spec: Dict[str, Any], field: str) -> int:
    print(_format_field(spec, field))
    return 0


def _parse_kv_flags(args: List[str], mapping: Dict[str, str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    i = 0
    while i < len(args):
        key = mapping.get(args[i])
        if key and i + 1 < len(args):
            out[key] = args[i + 1]
            i += 2
        else:
            i += 1
    return out


def _filtered_presets(tier_filter: str = "", engine_filter: str = "") -> List[Dict[str, Any]]:
    return [
        p
        for p in PRESETS
        if (not tier_filter or p["tier"] == tier_filter)
        and (not engine_filter or p["engine"] == engine_filter)
    ]


def _print_table(tier_filter: str = "", engine_filter: str = "") -> None:
    shown = 0
    for t in TIERS:
        tid = t["id"]
        if tier_filter and tid != tier_filter:
            continue
        items = _filtered_presets(tier_filter=tid, engine_filter=engine_filter)
        if not items:
            continue
        print(f"\n[{t['title']}]")
        for p in items:
            hw = f"{p['recommended_gpu']}" + (" High-RAM" if p["recommended_high_mem"] else " Std-RAM")
            token_tag = " [需HF_TOKEN]" if p.get("requires_hf_token") else ""
            print(
                f"  • {p['id']:<32s} | 引擎: {p['engine']:<6s} | 推荐: {hw:<12s} | "
                f"盘~{p['disk_gb']:>3d}GB{token_tag}"
            )
            print(f"    {p['desc']}")
            shown += 1
    if shown == 0:
        print("(未匹配到任何模型预设)")


def main(argv: List[str]) -> int:
    if not argv:
        print("Usage: model_registry.py <list|table|resolve|field|exists|tiers> ...", file=sys.stderr)
        return 2

    cmd, args = argv[0], argv[1:]

    if cmd == "tiers":
        for t in TIERS:
            print(FIELD_SEP.join([t["id"], t["title"], t["short"]]))
        return 0

    if cmd in ("list", "table"):
        opts = _parse_kv_flags(args, {"--tier": "tier", "--engine": "engine"})
        tier_filter = opts.get("tier", "").strip().lower()
        engine_filter = opts.get("engine", "").strip().lower()
        if cmd == "table":
            _print_table(tier_filter=tier_filter, engine_filter=engine_filter)
            return 0
        for p in _filtered_presets(tier_filter=tier_filter, engine_filter=engine_filter):
            print(
                FIELD_SEP.join(
                    [
                        p["id"],
                        p["engine"],
                        p["tier"],
                        p["title"],
                        p["desc"],
                        p["recommended_gpu"],
                        "1" if p["recommended_high_mem"] else "0",
                        str(p["disk_gb"]),
                        str(p["mem_gb"]),
                        "1" if p.get("requires_hf_token") else "0",
                    ]
                )
            )
        return 0

    if cmd == "exists":
        if not args:
            return 1
        cid = canonical_preset_id(args[0])
        if cid in PRESET_BY_ID:
            print(cid)
            return 0
        return 1

    if cmd in ("resolve", "field", "fields"):
        preset_id = args[0] if args else ""
        if cmd == "fields":
            field_names = [a for a in args[1:] if not a.startswith("--")]
            flag_start = 1 + len(field_names)
        else:
            field_names = [args[1]] if (cmd == "field" and len(args) > 1) else []
            flag_start = 2 if cmd == "field" else 1
        opts = _parse_kv_flags(
            args[flag_start:],
            {"--engine": "engine", "--hf-repo": "hf_repo", "--hf-file": "hf_file", "--family": "family"},
        )
        spec = resolve_spec(
            preset_id,
            engine_override=opts.get("engine", os.environ.get("COLABD_ENGINE_TYPE", "auto")),
            custom_hf_repo=opts.get("hf_repo", os.environ.get("COLABD_CUSTOM_HF_REPO", "")),
            custom_hf_file=opts.get("hf_file", os.environ.get("COLABD_CUSTOM_HF_FILE", "")),
            custom_engine_family=opts.get("family", os.environ.get("COLABD_CUSTOM_ENGINE_FAMILY", "")),
        )
        if cmd == "resolve":
            print(json.dumps(spec, ensure_ascii=False))
            return 0
        if cmd == "fields":
            print(FIELD_SEP.join(_format_field(spec, fn).replace(FIELD_SEP, " ").replace("\n", " ") for fn in field_names))
            return 0
        return _print_field(spec, field_names[0] if field_names else "")

    print(f"Unknown model_registry command: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
