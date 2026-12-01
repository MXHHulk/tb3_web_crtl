#!/usr/bin/env python3
"""
單元測試：map_server._body_clearance（車身輪廓離光達點的距離）。不需要 ROS：
從 map_server.py 取出函式原始碼，在假的 rospy／scan 環境執行，用已知位置的牆驗證數值。
  python3 test/test_body_clearance.py
"""
import ast, math, os, sys, threading, types
import numpy as np

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), 'scripts', 'map_server.py')
tree = ast.parse(open(SRC, encoding='utf-8').read())
want = {'_body_clearance'}
code = '\n'.join(ast.get_source_segment(open(SRC, encoding='utf-8').read(), n) for n in tree.body
                 if isinstance(n, ast.FunctionDef) and n.name in want)

class Msg:
    pass

def scan_of(points, stamp=100.0, range_min=0.12):
    """points: 車身座標 (x, y) 的牆點 → 以光達（x=-0.032）為原點換成 360 點 /scan。"""
    m = Msg()
    m.angle_min, m.angle_increment = 0.0, math.radians(1.0)
    r = np.full(360, np.inf)
    for x, y in points:
        dx, dy = x + 0.032, y
        a = math.atan2(dy, dx) % (2 * math.pi)
        i = int(round(a / m.angle_increment)) % 360
        r[i] = min(r[i], math.hypot(dx, dy))
    m.ranges, m.range_min, m.range_max = r.tolist(), range_min, 3.5
    m.header = types.SimpleNamespace(stamp=types.SimpleNamespace(to_sec=lambda: stamp))
    return m

ns = dict(np=np, math=math, scan_lock=threading.Lock(), FP_REAR=0.105, FP_FRONT=0.041, FP_HALF_W=0.105, LASER_X=-0.032,
          rospy=types.SimpleNamespace(Time=types.SimpleNamespace(now=lambda: types.SimpleNamespace(to_sec=lambda: 100.0))),
          scan_msg=None)
exec(code, ns)

def check(name, pts, expect, tol=0.012, **kw):
    ns['scan_msg'] = scan_of(pts, **kw)
    r = ns['_body_clearance']()
    got = None if r is None else r[0]
    ok = (expect is None and got is None) or (expect is not None and got is not None and abs(got - expect) <= tol)
    print(('OK  ' if ok else 'FAIL'), name, '期望', expect, '得到', None if got is None else round(got, 3))
    return ok

res = []
res.append(check('正前方牆，離車頭 10 cm', [(0.141, y) for y in np.linspace(-0.2, 0.2, 80)], 0.10))
res.append(check('正後方牆，離車尾 8 cm', [(-0.185, y) for y in np.linspace(-0.2, 0.2, 80)], 0.08))
res.append(check('左側牆，離車身側面 6 cm', [(x, 0.165) for x in np.linspace(-0.3, 0.3, 120)], 0.06))
res.append(check('前方牆在盲區（離車頭 3 cm，光達 10.3 cm < 12 cm）看不到 → 沒有點', [(0.071, y) for y in np.linspace(-0.05, 0.05, 20)], None))
res.append(check('沒有東西', [], None))
res.append(check('最新一筆超過 1 秒沒更新 → None', [(0.141, 0.0)], None, stamp=98.0))
print('全部通過' if all(res) else '有失敗')
sys.exit(0 if all(res) else 1)
