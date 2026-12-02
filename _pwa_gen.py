"""用用户提供的原始家肴记logo，生成所有PWA图标尺寸"""
from PIL import Image
import os

# 用户上传的原始logo（左上角家肴记纯图标）
SRC = r'c:\Users\HUAWEI\AppData\Roaming\Trae CN\User\workspaceStorage\756691d24ed1ff2503d19365f8de3d6f\paste-files\df2d06f5-c64b-4223-b1a2-9f70010adeea_image.png'
OUT = r'd:\jiayaoji\frontend\images'
os.makedirs(OUT, exist_ok=True)

img = Image.open(SRC).convert('RGBA')
print(f'原图: {img.size}')

def gen(size, filename):
    # cover 方式缩放：保持比例，填满，多余裁掉
    src_w, src_h = img.size
    target = size
    scale = max(target / src_w, target / src_h)
    nw, nh = int(src_w * scale), int(src_h * scale)
    resized = img.resize((nw, nh), Image.LANCZOS)
    # 中心裁剪
    left = (nw - target) // 2
    top = (nh - target) // 2
    cropped = resized.crop((left, top, left + target, top + target))
    cropped.save(os.path.join(OUT, filename), 'PNG')
    print(f'  ✅ {filename}: {target}x{target}')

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
