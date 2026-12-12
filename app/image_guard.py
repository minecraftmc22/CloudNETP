"""Pillow 全局像素上限。

压缩率极高的 PNG 可以只有几十 KB，却声明上亿像素；`Image.open()` 在真正解码前
就会按尺寸触发 Pillow 的解压炸弹保护。把上限压到 40MP（8K 图约 33MP 也够用），
并把 DecompressionBombWarning 升级成异常，避免「先解压几百 MB 再检查」。
"""

from __future__ import annotations

import warnings

from PIL import Image

MAX_IMAGE_PIXELS = 40_000_000

Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
warnings.filterwarnings("error", category=Image.DecompressionBombWarning)