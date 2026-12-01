#!/usr/bin/env python3
"""
離線單元測試：map_server.py 的光達轉向保護（_scan_body_points／_scan_near），不需要 ROS。
  python3 test/test_scan_guard.py
從 map_server.py 原始碼抽出這兩個函式與相關常數執行；用假的 /scan（平直的牆）檢查
  1. 車尾、側面的牆在不同距離時有沒有被偵測到
  2. 落在車身矩形內的點（車子自己的零件）不算障礙
  3. 雷射 0.12 m 內量不到的盲區：貼著車身的牆偵測不到（要靠地圖）——測試把這個限制寫清楚
"""
import ast, math, os, threading, types
import numpy as np

SRC = open(os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), 'scripts', 'map_server.py'),
           encoding='utf-8').read()
tree = ast.parse(SRC)
NS = {'np': np, 'math': math, 'scan_lock': threading.Lock(), 'scan_msg': None}
want_names = {'FP_REAR', 'FP_FRONT', 'FP_HALF_W', 'ROT_SWEEP', 'ROT_CLEAR', 'LDS_X', 'ROT_SCAN_GUARD', 'ROT_STOP_R'}
for node in tree.body:
    if isinstance(node, ast.Assign):
        names = {t.id for t in node.targets if isinstance(t, ast.Name)} | \
                {e.id for t in node.targets if isinstance(t, ast.Tuple) for e in t.elts}
        if names & want_names:
            exec(compile(ast.Module([node], []), 'map_server', 'exec'), NS)
    elif isinstance(node, ast.FunctionDef) and node.name in ('_scan_body_points', '_scan_near'):
        exec(compile(ast.Module([node], []), 'map_server', 'exec'), NS)

ROT_CLEAR, ROT_STOP_R, LDS_X = NS['ROT_CLEAR'], NS['ROT_STOP_R'], NS['LDS_X']


def scan_of(points_body, n=360, rmin=0.12, rmax=3.5):
    """給車身座標的牆點（輪軸為原點），產生 LDS-01 的 /scan：每度一條射線，取該方向最近的點。"""
    ang = np.radians(np.arange(n)) - math.pi
    rng = np.full(n, float('inf'))
    for x, y in points_body:
        lx, ly = x - LDS_X, y                      # 轉到雷射座標
        a, r = math.atan2(ly, lx), math.hypot(lx, ly)
        i = int(round((a + math.pi) / math.radians(1.0))) % n
        rng[i] = min(rng[i], r)
    return types.SimpleNamespace(ranges=list(rng), angle_min=-math.pi, angle_increment=math.radians(1.0),
                                 range_min=rmin, range_max=rmax)


def wall(kind, d):
    """d＝牆面到輪軸的垂直距離（公尺）。kind: rear／left／front。"""
    t = np.linspace(-0.5, 0.5, 400)
    if kind == 'rear':  return [(-d, y) for y in t]
    if kind == 'front': return [(d, y) for y in t]
    return [(x, d) for x in t]


def check(label, pts, expect_hit):
    NS['scan_msg'] = scan_of(pts)
    r = NS['_scan_near'](ROT_CLEAR)
    got = r is not None
    flag = 'OK ' if got == expect_hit else 'FAIL'
    print(f'{flag} {label}：{"偵測到 %.1f cm" % (r[0] * 100) if got else "沒偵測到"}（預期{"偵測" if expect_hit else "沒有"}）')
    return got == expect_hit


ok = True
print(f'ROT_CLEAR={ROT_CLEAR*100:.1f} cm  ROT_STOP_R={ROT_STOP_R*100:.1f} cm  LDS_X={LDS_X*100:.1f} cm')
# 車尾的牆：牆離輪軸 d。雷射距離 = d - 0.032。可量範圍要 > 0.12 → d > 0.152
ok &= check('車尾牆 d=20 cm（餘裕足夠）', wall('rear', 0.20), False)
ok &= check('車尾牆 d=16 cm（在旋轉圓外緣，雷射 12.8 cm）', wall('rear', 0.16), True)
# 牆面正後方那一小段雷射量不到（< 0.12 m），但牆很寬，偏離中線的點離雷射較遠、仍量得到，所以平直的牆還是偵測得到
ok &= check('車尾牆 d=14 cm（正後方在盲區，但牆兩側量得到）', wall('rear', 0.14), True)
ok &= check('車尾牆 d=11 cm（貼著車身，兩側仍量得到）', wall('rear', 0.11), True)
# 真正的盲區：窄小物體（單一點）正對車尾、離雷射不到 12 cm → 量不到，只能靠地圖
ok &= check('車尾單點障礙 d=14 cm（雷射 10.8 cm，盲區）', [(-0.14, 0.0)], False)
ok &= check('車尾單點障礙 d=16 cm（雷射 12.8 cm，可量）', [(-0.16, 0.0)], True)
ok &= check('側面牆 d=16 cm', wall('left', 0.16), True)
ok &= check('側面牆 d=13 cm（雷射 13 cm，剛好可量）', wall('left', 0.13), True)
ok &= check('側面牆 d=22 cm', wall('left', 0.22), False)
ok &= check('車頭牆 d=14 cm（雷射 17.2 cm）', wall('front', 0.14), True)
# 車身自己的零件（矩形內）不算
own = [(-0.05, 0.05), (0.0, -0.08), (-0.1, 0.0), (0.03, 0.09)]
NS['scan_msg'] = scan_of(own, rmin=0.0)
r = NS['_scan_near'](ROT_CLEAR); good = r is None
print(f'{"OK " if good else "FAIL"} 車身矩形內的點不算障礙：{r}'); ok &= good
NS['scan_msg'] = None
good = NS['_scan_near'](ROT_CLEAR) is None
print(f'{"OK " if good else "FAIL"} 還沒收到 /scan → None'); ok &= good
NS['ROT_SCAN_GUARD'] = False
NS['scan_msg'] = scan_of(wall('rear', 0.16))
good = NS['_scan_near'](ROT_CLEAR) is None
print(f'{"OK " if good else "FAIL"} 功能關閉 → None'); ok &= good
print('\n全部通過' if ok else '\n有失敗')
raise SystemExit(0 if ok else 1)
