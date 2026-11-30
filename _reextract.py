"""Re-extract frames from CURRENT deployed intro_2.mp4 to confirm what needs fixing."""
from moviepy import VideoFileClip
from PIL import Image
import os

out_dir = r'd:\jiayaoji\video_frames_tmp'
os.makedirs(out_dir, exist_ok=True)

# Current deployed intro_2 (was already fixed for brand card)
clip = VideoFileClip(r'd:\jiayaoji\frontend\videos\intro_2.mp4')
for t in [0.5, 1.0, 1.5, 11.0, 11.5, 12.0, 12.5, 13.0, 14.0]:
    f = clip.get_frame(t)
    img = Image.fromarray(f)
    img.save(os.path.join(out_dir, f'cur_intro2_{int(t*2):04d}.png'))
clip.close()
print('Done - check video_frames_tmp/cur_intro2_*.png')
