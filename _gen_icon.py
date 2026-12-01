"""家肴记 PWA 纯图标生成 —— 橙色底 + 白色锅形（无文字）"""
from PIL import Image, ImageDraw
import os

OUT = r'd:\jiayaoji\frontend\images'
os.makedirs(OUT, exist_ok=True)

def make_icon(size, filename):
    # 1. 透明画布
    img = Image.new('RGBA', (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    # 2. 圆角橙色背景（半径 = size*0.22，完美圆角）
    bg_radius = int(size * 0.22)
    # 用圆形模拟圆角矩形（比直接画圆角矩形兼容性好）
    d.rounded_rectangle(
        [int(size*0.04), int(size*0.04), int(size*0.96), int(size*0.96)],
        radius=bg_radius,
        fill='#EA580C'  # 家肴记主色
    )

    # 3. 白色锅形（居中，占约 55% 面积）
    cx, cy = size // 2, size // 2
    pot_w = int(size * 0.55)
    pot_h = int(size * 0.42)
    pot_x1 = cx - pot_w // 2
    pot_x2 = cx + pot_w // 2
    pot_y1 = cy - pot_h // 2 + int(size * 0.04)
    pot_y2 = cy + pot_h // 2 + int(size * 0.04)

    # 锅身（梯形：上宽下窄）
    top_w = pot_w
    bot_w = int(pot_w * 0.72)
    top_x1 = cx - top_w // 2
    top_x2 = cx + top_w // 2
    bot_x1 = cx - bot_w // 2
    bot_x2 = cx + bot_w // 2
    body = [
        (top_x1, pot_y1),
        (top_x2, pot_y1),
        (bot_x2, pot_y2),
        (bot_x1, pot_y2),
    ]
    d.polygon(body, fill='white')

    # 锅盖（椭圆形，锅身正上方）
    lid_y = pot_y1 - int(size * 0.055)
    lid_h = int(size * 0.06)
    d.ellipse(
        [cx - int(pot_w*0.42), lid_y - lid_h//2, cx + int(pot_w*0.42), lid_y + lid_h//2],
        fill='white'
    )
    # 锅盖把手（小圆）
    d.ellipse(
        [cx - int(size*0.04), lid_y - int(size*0.07), cx + int(size*0.04), lid_y + int(size*0.01)],
        fill='white'
    )

    # 锅耳（左右两个小圆）
    ear_r = int(size * 0.04)
    d.ellipse(
        [pot_x1 - ear_r*2, pot_y1 + pot_h//2 - ear_r, pot_x1, pot_y1 + pot_h//2 + ear_r],
        fill='white'
    )
    d.ellipse(
        [pot_x2, pot_y1 + pot_h//2 - ear_r, pot_x2 + ear_r*2, pot_y1 + pot_h//2 + ear_r],
        fill='white'
    )

    # 锅口高亮（椭圆描边，增加立体感）
    d.ellipse(
        [top_x1, pot_y1 - int(size*0.015), top_x2, pot_y1 + int(size*0.03)],
        outline='#FFD6B0',  # 浅色描边
        width=max(1, size // 120)
    )

    img.save(os.path.join(OUT, filename), 'PNG')
    print(f'✅ {filename}: {size}x{size}')

# 生成所有需要的尺寸
for s, f in [
    (192, 'pwa-192.png'),
    (512, 'pwa-512.png'),
    (180, 'apple-touch-icon.png'),
    (144, 'icon-144.png'),
    (96,  'icon-96.png'),
    (72,  'icon-72.png'),
    (48,  'icon-48.png'),
    (32,  'favicon-32.png'),
]:
    make_icon(s, f)

print('\n🎉 全部图标生成完毕！')
