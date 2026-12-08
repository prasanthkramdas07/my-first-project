"""Creates a synthetic test video (moving shapes + clock) so you can try the demo
without a real camera.   python tools/make_test_video.py [out.mp4] [seconds]"""
import sys

import cv2
import numpy as np

out = sys.argv[1] if len(sys.argv) > 1 else "data/videos/test_scene.mp4"
seconds = int(sys.argv[2]) if len(sys.argv) > 2 else 60
fps, w, h = 15, 960, 540

import os
os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
vw = cv2.VideoWriter(out, cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
rng = np.random.default_rng(1)
cars = [[rng.integers(0, w), rng.integers(300, 480), rng.integers(3, 9), tuple(int(c) for c in rng.integers(40, 255, 3))]
        for _ in range(6)]
for i in range(fps * seconds):
    frame = np.full((h, w, 3), (90, 110, 100), np.uint8)
    cv2.rectangle(frame, (0, 280), (w, 500), (70, 70, 70), -1)          # road
    for x in range(0, w, 80):
        cv2.line(frame, (x, 390), (x + 40, 390), (230, 230, 230), 3)   # lane marks
    for c in cars:
        c[0] = (c[0] + c[2]) % (w + 120)
        cv2.rectangle(frame, (int(c[0]) - 120, int(c[1]) - 30), (int(c[0]), int(c[1]) + 10), c[3], -1)
    px = int(100 + (i * 2) % (w - 200))
    cv2.circle(frame, (px, 230), 12, (40, 40, 200), -1)                # pedestrian head
    cv2.line(frame, (px, 242), (px, 275), (40, 40, 200), 4)
    cv2.putText(frame, f"TEST CAM  t={i / fps:5.1f}s", (20, 40), cv2.FONT_HERSHEY_SIMPLEX, 1, (255, 255, 255), 2)
    vw.write(frame)
vw.release()
print("wrote", out)
