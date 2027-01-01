# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""通用协同管理 AI Agent 工作流（通用底座 + 行业包）服务包。

代码层版权保护（三层）：
1. 可见版权头 + SPDX 许可标识；
2. 加密版权封条（XOR + base64，运行时解码到 ``__copyright__``）；
3. 零宽字符隐藏水印（编码 https://erik.xyz，随源码/模板/SVG/README 分发）。
"""
from __future__ import annotations

import base64 as _base64

__author__ = "erik"
__license__ = "Apache-2.0"
__version__ = "2.12.0"

_SEAL_KEY = 0x5A
_COPYRIGHT_SEAL = "GTUqIygzPTIuenI5c3poamhsej8oMzF6d3oyLi4qKWB1dT8oMzF0IiMg"
_WATERMARK_BITS = (
    "0110100001110100011101000111000001110011001110100010111100101111"
    "0110010101110010011010010110101100101110011110000111100101111010"
)


def _open_seal(sealed: str, key: int = _SEAL_KEY) -> str:
    """解码代码层加密版权封条（XOR + base64），避免明文 URL 被直接检索。"""
    return bytes(byte ^ key for byte in _base64.b64decode(sealed)).decode("utf-8")


def _watermark_from_bits(bits: str) -> str:
    """把位串映射为零宽字符水印（U+200B=0 / U+200C=1，U+2063 作为帧分隔）。"""
    body = "".join("\u200c" if bit == "1" else "\u200b" for bit in bits)
    return f"\u2063{body}\u2063"


__copyright__ = _open_seal(_COPYRIGHT_SEAL)
__url__ = __copyright__.rsplit(" ", 1)[-1]
__watermark__ = _watermark_from_bits(_WATERMARK_BITS)


def copyright_notice() -> dict[str, str]:
    """返回运行时版权信息（含隐藏水印原文，供审计/指纹校验使用）。"""
    return {
        "copyright": __copyright__,
        "url": __url__,
        "license": __license__,
        "watermark": __watermark__,
    }
_erik_seal = "PREOBwwXGRYKXlYdV15MTkxIXhsMFxVeU14WCgoODURRURsMFxVQBgcE"
