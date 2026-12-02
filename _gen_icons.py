"""用家肴记官方 logo_icon_v3.jpg 生成所有 PWA 图标尺寸"""
from PIL import Image
import os

# 官方原始 logo（橙色底+白色锅形+心形，无文字）
SRC = r'd:\jiayaoji\frontend\images\logo_icon_v3.jpg'
OUT = r'd:\jiayaoji\frontend\images'

img = Image.open(SRC).convert('RGBA')
print(f'✅ 源图: {img.size}')

def gen(size, filename):
    # cover 缩放，保持比例填满
    src_w, src_h = img.size
    scale = max(size / src_w, size / src_h)
    nw, nh = int(src_w * scale), int(src_h * scale)
    resized = img.resize((nw, nh), Image.LANCZOS)
    left = (nw - size) // 2
    top = (nh - size) // 2
    cropped = resized.crop((left, top, left + size, top + size))
    cropped.save(os.path.join(OUT, filename), 'PNG')
    print(f'  ✅ {filename}: {size}x{size}')

sizes = [
    (192, 'pwa-192.png'),
    (512, 'pwa-512.png'),
    (180, 'apple-touch-icon.png'),
    (144, 'icon-144.png'),
    (96,  'icon-96.png'),
    (72,  'icon-72.png'),
    (48,  'icon-48.png'),
    (32,  'favicon-32.png'),
    (16,  'favicon-16.png'),
]
for s, f in sizes:
    gen(s, f)
print('\n🎉 全部图标生成完毕！')
