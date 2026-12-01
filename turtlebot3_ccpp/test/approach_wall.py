#!/usr/bin/env python3
# 在車上跑：轉向最近的牆，慢慢開近，直到「輪軸到牆」= TARGET 公尺就停。全程用即時光達，停止後一律送 0 速度。
import rospy, math, json, time, urllib.request
import numpy as np
from sensor_msgs.msg import LaserScan
LX = -0.032
TARGET = float(__import__('sys').argv[1]) if len(__import__('sys').argv) > 1 else 0.16
rospy.init_node('approach_wall', anonymous=True)
def tele(v, w):
    req = urllib.request.Request('http://127.0.0.1:8080/teleop', data=json.dumps({'v': v, 'w': w}).encode(), headers={'Content-Type': 'application/json'})
    try: urllib.request.urlopen(req, timeout=1)
    except Exception as e: print('teleop err', e)
def scan():
    m = rospy.wait_for_message('/scan', LaserScan, timeout=2)
    r = np.array(m.ranges); a = m.angle_min + m.angle_increment * np.arange(len(r))
    ok = np.isfinite(r) & (r > m.range_min) & (r < m.range_max)
    x = LX + r * np.cos(a); y = r * np.sin(a)
    return a[ok], np.hypot(x, y)[ok], x[ok], y[ok]
def wrap(a): return (a + math.pi) % (2 * math.pi) - math.pi
try:
    # 1. 找最近的牆方向，原地轉向它（最近牆 ≥ 20 cm 才轉，轉動中若有東西進到 15 cm 內就停）
    a, d, x, y = scan(); i = np.argmin(d); ang0 = wrap(a[i]); print('最近牆 %.1f cm，方向 %.0f°' % (d[i]*100, math.degrees(ang0)))
    assert d.min() > 0.20, '離牆太近，不自動轉向'
    t0 = time.time()
    while time.time() - t0 < 20:
        a, d, x, y = scan(); i = np.argmin(d); ang = wrap(a[i])
        if abs(ang) < math.radians(6): break
        if d.min() < 0.15: print('轉向中太近，停'); raise SystemExit
        tele(0.0, 0.35 * (1 if ang > 0 else -1)); time.sleep(0.1)
    tele(0, 0); time.sleep(0.5)
    # 2. 慢速向前，直到前方 ±20° 的「輪軸到牆」距離 ≤ TARGET
    t0 = time.time()
    while time.time() - t0 < 25:
        a, d, x, y = scan(); sel = np.abs(wrap_ang := np.array([wrap(v) for v in a])) < math.radians(20)
        front = d[sel].min() if sel.any() else 9
        print('前方離輪軸 %.1f cm' % (front*100))
        if front <= TARGET: break
        v = 0.25 if front > TARGET + 0.08 else 0.12     # 比例值，×0.18 m/s
        tele(v, 0.0); time.sleep(0.1)
finally:
    for _ in range(5): tele(0, 0); time.sleep(0.1)
    a, d, x, y = scan(); print('停止。360° 離輪軸最近 %.1f cm' % (d.min()*100))
