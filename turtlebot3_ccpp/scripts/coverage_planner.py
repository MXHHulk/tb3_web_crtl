#!/usr/bin/env python3
"""
牛耕式覆蓋路徑規劃核心演算法（無 ROS 依賴，可被多個節點共用）

流程：
  0. remove_noise         去掉 SLAM 留下的零星假障礙（只影響規劃用的地圖）
  1. apply_safety_margin  障礙物形態學膨脹，得到可走格
  2. principal_axes       對可走格做 PCA，取長軸（掃描方向）與短軸（換行方向）
  3. _slice_runs          沿短軸切掃描帶，對每條帶的中心線取樣，切出連續可走區間
  4. _build_cells         區間數改變處即為臨界點，把空間分解成數個 cell
  5. plan                 每個 cell 各自蛇行，再以貪婪最近鄰決定 cell 走訪順序
  6. _perimeter           最後沿可走區外緣補走一圈，掃到掃描線兩端內縮留下的牆邊帶

每個路點都帶一個「怎麼到達」的類別（kind）：
  'line' 從上一點直線開過來（掃描線、cell 內換行、外圈的一段），執行端用自己的直線循跡控制
  'move' 需要導航（進入新的 cell、開到外圈起點，中間可能隔著障礙），執行端交給 move_base
"""
import numpy as np
from scipy.ndimage import (binary_dilation, binary_erosion, binary_fill_holes,
                           distance_transform_edt, label as nd_label)

SPACING = 0.14   # 掃描線間距（公尺）。Burger 車身寬 0.178 m，0.14 m 約重疊 20%：
                 # 原本 0.18 m 與車身同寬，走得再直也只是剛好接上，稍微歪一點就留縫（2026-11-11 實測）
MARGIN  = 0.13   # 障礙物安全邊距（公尺）＝ 官方車身半寬 0.105 ＋ 半格 0.025（地圖 5 cm 一格，障礙格的邊緣離格心 2.5 cm）。
                 # 2026-11-26 前為 0.10（以為車身半寬 0.089）：掃描線貼著障礙側邊走時車身會壓到障礙格（模擬與實車皆見）
                 # 注意實際效果：apply_safety_margin 換成格數會四捨五入（round(0.13 / 0.05) = 3 格），且用正方形膨脹，
                 # 所以障礙物實際往四周各擴 3 格＝0.15 m（舊值 0.10 為 2 格＝0.10 m）；單格雜點會變成 7×7 格＝35 cm 見方的禁區
END_TRIM = 0.09  # 掃描線兩端各內縮（公尺）。端點離障礙 ≈ 實際邊距 0.15 + END_TRIM ≈ 0.24 m（舊邊距 0.10 時約 0.19 m），
                 # 大於 Burger 外接圓半徑（0.11~0.15 m），車子在線尾才轉得了身；
                 # 只靠 MARGIN 時端點離牆僅 0.10~0.125 m，原地轉向會掃到牆而卡死。
                 # 與側向一致：第一條掃描線本來就離可走區邊界 SPACING / 2。
COVER_R  = 0.089 # 覆蓋半徑（公尺）＝ Burger 車身半寬：路線兩側各這麼寬的範圍算「掃過」。
                 # 原本 0.10 比車身還寬，覆蓋率會算得比實際好看
PERIM_INSET = 1  # 外圈離可走區邊緣再往內幾格（5 cm/格）：可走區邊緣距障礙 ≈ MARGIN，外圈中心 ≈ 0.15 m，
                 # 車身側邊離牆約 6 cm；再貼近的話，光達把牆畫厚 1 格就會擦到
PERIM_MIN_LEN = 0.6   # 外圈總長小於此（公尺）就不走（場地太小，掃描線已涵蓋）
RDP_EPS  = 0.02  # 外圈輪廓簡化的容許誤差（公尺）：把鋸齒狀的格子邊界拉成直線段
MIN_RUN  = 0.20  # 連續可走區間短於此（公尺）就丟掉不走。原本 1 格（5 cm）：房間斜放時，最外一條掃描帶沿著牆在格子上的
                 # 鋸齒邊緣走，被切成一串 5～12 cm 的碎片，每片變一個 cell（斜 15° 時 21 個 cell、19 段轉場穿牆）。
                 # 0.20 m（約車長 1.5 倍，比這短的區間也不值得跑一趟；牆邊由外圈補）：見 test/pca_vs_axis.py --sweep-min-run
VIA_STEP = 0.25  # 掃描線上中途點的最大間距（公尺）。只給頭尾兩點時 navfn 會依 costmap
                 # 成本自己找路，長線常被拉彎；每隔一小段給一個點，路線就被釘在掃描線上。


NOISE_MAX_CELLS = 3   # 障礙團塊（8 鄰接相連）不超過這麼多格就視為雜點，規劃時忽略。
                      # 5 cm 格 → 最多約 0.0075 m²；牆、箱子都遠大於此。極細的真實障礙（< 3 格）也會被忽略，
                      # 但執行時 move_base 仍會用光達即時避開，最多是該路點被跳過。


def remove_noise(data, max_cells=NOISE_MAX_CELLS):
    """
    去掉零星的假障礙（SLAM 偶發雜訊、反光留下的孤立點）。

    輸入  data : OccupancyGrid 陣列（0=自由, 100=障礙, -1=未知）
    輸出  (clean, noise)
          clean : 複本，雜點改為 0（自由）
          noise : bool 陣列，True = 被當成雜點移除的格子
    """
    obs = data == 100
    lab, n = nd_label(obs, structure=np.ones((3, 3), dtype=bool))
    if n == 0:
        return data.copy(), np.zeros_like(obs)
    sizes = np.bincount(lab.ravel())
    small = sizes <= max_cells
    small[0] = False                       # 0 是背景
    noise = small[lab]
    clean = data.copy()
    clean[noise] = 0
    return clean, noise


def keep_largest_region(free):
    """
    只保留最大的一塊（8 連通）可走區，回傳 (新 free, 丟掉的格數)。
    2026-12-01 實車：可走區旁有一塊 0.04 m² 的孤立小區（SLAM 雜訊或牆外），規劃把掃描線排進去，
    車子到不了，A* 回報 no_path、路點被跳過。孤立小區本來就走不到，規劃前先拿掉，覆蓋率也才不會虛高。
    """
    lab, n = nd_label(free, structure=np.ones((3, 3)))
    if n <= 1:
        return free, 0
    sizes = np.bincount(lab.ravel())
    sizes[0] = 0
    keep = lab == int(sizes.argmax())
    return keep, int(free.sum() - keep.sum())


def apply_safety_margin(data, margin, resolution):
    """
    對障礙物套用安全邊距膨脹，確保路徑遠離牆面。

    輸入
      data       : OccupancyGrid 陣列（0=自由, 100=障礙, -1=未知）
      margin     : 安全邊距（公尺）；換成格數時四捨五入、至少 1 格，實際擴張距離＝格數 × 解析度
      resolution : 地圖解析度（公尺/格）
    輸出
      bool 陣列，True = 膨脹後的障礙（含安全邊距）
    """
    obs = data == 100
    r = max(1, round(margin / resolution))
    kern = np.ones((2 * r + 1, 2 * r + 1), dtype=bool)
    return binary_dilation(obs, structure=kern)


def principal_axes(pts):
    """
    對點集做 PCA，回傳 (重心, 長軸, 短軸, 特徵值)。

    共變異數矩陣為實對稱半正定，由譜定理保證特徵向量正交，
    因此長軸（掃描方向）與短軸（換行方向）天生垂直，不必額外正交化。
    特徵向量的正負號不唯一（v 與 −v 等價），固定長軸 x 分量、短軸 y 分量為正，
    讓同一張地圖每次規劃都得到完全相同的結果。
    """
    center = pts.mean(axis=0)
    diffs  = pts - center
    eigvals, eigvecs = np.linalg.eigh(np.cov(diffs.T))
    axis_a = eigvecs[:, np.argmax(eigvals)]   # sweep 方向（長軸）
    axis_b = eigvecs[:, np.argmin(eigvals)]   # step  方向（短軸）
    if axis_a[0] < 0:
        axis_a = -axis_a
    if axis_b[1] < 0:
        axis_b = -axis_b
    return center, axis_a, axis_b, eigvals


def _true_runs(flags):
    """把布林序列切成連續 True 的區塊，回傳 [(起始索引, 結束索引), ...]（含端點）。"""
    out, s = [], None
    for i, v in enumerate(flags):
        if v and s is None:
            s = i
        elif not v and s is not None:
            out.append((s, i - 1))
            s = None
    if s is not None:
        out.append((s, len(flags) - 1))
    return out


def _slice_runs(free, res, ox, oy, center, axis_a, axis_b,
                a_range, b_centers, min_len, end_trim=0.0):
    """
    對每條掃描帶的中心線取樣，切出「連續可走區間」（run）。

    這是牛耕式分解的關鍵一步。舊版只取整條帶的投影極值當兩端，等於假設帶內永遠連通，
    房間有障礙物時就會畫出橫跨障礙的線段；改成沿中心線取樣後，
    區間端點必定落在可走格上，線段也必定整條位於可走區內。

    輸出 runs：[{'band': 帶序號, 'a0': 起點沿長軸座標, 'a1': 終點沿長軸座標,
                 'p0': 起點世界座標, 'p1': 終點世界座標}, ...]
    a0/a1 是區間的真實範圍，供 _link_runs 判斷連通；p0/p1 是實際要走的端點，
    兩端各內縮 end_trim（區間太短時縮成中點），讓車子在線尾有空間轉身。
    """
    H, W = free.shape
    # 取樣步長取 1/8 格（≈6 mm）。步長接近一格時，斜向掃描線會從障礙格的角落
    # 「跨」過去而沒被偵測到；實測 res/2 會漏掉約 11 mm 的切角，res/8 則不會。
    # （曾試過「四個包夾格全可走」的保守判定，雖然完全杜絕切角，但會把只有兩格寬
    #   的窄通道整條刪掉，平均覆蓋率從 99% 掉到 89%，代價過大，故不採用。）
    step = res / 8.0
    a_lo, a_hi = a_range
    n = int(np.ceil((a_hi - a_lo) / step)) + 1
    a_s = a_lo + step * np.arange(n)

    runs = []
    for k, b in enumerate(b_centers):
        # 中心線上每個取樣點的世界座標 → 最近的格
        pl = center + a_s[:, None] * axis_a + b * axis_b
        c = np.round((pl[:, 0] - ox) / res).astype(int)
        r = np.round((pl[:, 1] - oy) / res).astype(int)
        inb = (r >= 0) & (r < H) & (c >= 0) & (c < W)
        ok = np.zeros(n, dtype=bool)
        ok[inb] = free[r[inb], c[inb]]

        for i0, i1 in _true_runs(ok):
            a0, a1 = a_s[i0], a_s[i1]
            if a1 - a0 < min_len:                 # 太短的碎片不值得跑一趟
                continue
            t = min(end_trim, (a1 - a0) / 2)
            runs.append({'band': k, 'a0': a0, 'a1': a1,
                         'p0': center + (a0 + t) * axis_a + b * axis_b,
                         'p1': center + (a1 - t) * axis_a + b * axis_b})
    return runs


def _link_runs(runs):
    """
    相鄰兩條掃描帶之間，沿長軸投影範圍有重疊的區間視為相接。

    這是牛耕式分解的標準連通判準：掃描線掃過時，區間一分為二即為分裂臨界點，
    二合為一即為合併臨界點。
    """
    succ = [set() for _ in runs]
    pred = [set() for _ in runs]
    for i, ri in enumerate(runs):
        for j, rj in enumerate(runs):
            if rj['band'] != ri['band'] + 1:
                continue
            if ri['a0'] <= rj['a1'] and rj['a0'] <= ri['a1']:
                succ[i].add(j)
                pred[j].add(i)
    return succ, pred


def _build_cells(runs, succ, pred):
    """
    把區間串成 cell：只有「前後一對一」才繼續延伸，一分為多或多合為一即為臨界點。

    輸出
      cells    : [[run 序號, ...], ...]，每個 cell 內的區間依掃描帶順序排列
      critical : [(run 序號, 'split'/'merge'), ...]
    """
    critical = []
    for i in range(len(runs)):
        if len(succ[i]) > 1:
            critical.append((i, 'split'))
        if len(pred[i]) > 1:
            critical.append((i, 'merge'))

    cells, taken = [], [False] * len(runs)
    for i in range(len(runs)):                    # runs 已依帶序號遞增排列
        if taken[i]:
            continue
        # 若自己是某個前段的唯一後繼，代表會被那條鏈接走，不另起新 cell
        if len(pred[i]) == 1:
            p = next(iter(pred[i]))
            if len(succ[p]) == 1:
                continue

        chain, cur = [i], i
        taken[i] = True
        while len(succ[cur]) == 1:
            nxt = next(iter(succ[cur]))
            if len(pred[nxt]) != 1 or taken[nxt]:
                break
            chain.append(nxt)
            taken[nxt] = True
            cur = nxt
        cells.append(chain)

    return cells, critical


def _densify(p0, p1, step=VIA_STEP):
    """p0→p1 線段等分成每段不超過 step，回傳含頭尾的點列。"""
    p0, p1 = np.asarray(p0, dtype=float), np.asarray(p1, dtype=float)
    k = max(1, int(np.ceil(np.hypot(*(p1 - p0)) / step)))
    return [(float(x), float(y)) for x, y in p0 + np.outer(np.arange(k + 1) / k, p1 - p0)]


def _cell_waypoints(chain, runs, reverse, flip, via_step=VIA_STEP):
    """
    產生單一 cell 的蛇行路點，回傳 (路點, 中途旗標)。

    reverse : 帶的走訪方向反過來（從最後一條帶往回掃）
    flip    : 第一條掃描線從哪一側開始
    交替旗標每產生一條線就翻轉，確保是蛇行而不是每條都從同一側重新開始。
    每條掃描線依 VIA_STEP 補上中途點；中途旗標為 True 的點只是引導路線用，
    執行端經過即可、不必停下來對準方向（線頭、線尾為 False）。
    """
    order = chain[::-1] if reverse else chain
    wps, via, l2r = [], [], not flip
    for i in order:
        r = runs[i]
        p0, p1 = (r['p0'], r['p1']) if l2r else (r['p1'], r['p0'])
        line = _densify(p0, p1, via_step)
        wps += line
        via += [False] + [True] * (len(line) - 2) + [False]
        l2r = not l2r
    return wps, via


def _seg_free(free, res, ox, oy, p, q):
    """p→q 直線（以 1/4 格取樣）是否整段都在可走格上。"""
    H, W = free.shape
    p, q = np.asarray(p, dtype=float), np.asarray(q, dtype=float)
    n = int(np.ceil(np.hypot(*(q - p)) / (res / 4))) + 1
    xy = p + np.outer(np.linspace(0.0, 1.0, n), q - p)
    c = np.round((xy[:, 0] - ox) / res).astype(int)
    r = np.round((xy[:, 1] - oy) / res).astype(int)
    if r.min() < 0 or r.max() >= H or c.min() < 0 or c.max() >= W:
        return False
    return bool(free[r, c].all())


def _trace_outer(mask):
    """
    Moore 鄰域輪廓追蹤：回傳單一連通區塊外緣的格子序列 [(row, col), ...]（順時針、不重複起點）。
    起點取最上排最左的格子，此時它的西邊必為背景，從西方開始順時針找下一個前景格。
    """
    H, W = mask.shape
    D = [(0, -1), (-1, -1), (-1, 0), (-1, 1), (0, 1), (1, 1), (1, 0), (1, -1)]   # 西起順時針
    rs, cs = np.where(mask)
    start = (int(rs[0]), int(cs[0]))
    cur, b, out = start, 0, [start]
    for _ in range(4 * int(mask.sum()) + 8):
        nxt = None
        for k in range(1, 9):
            d = (b + k) % 8
            r, c = cur[0] + D[d][0], cur[1] + D[d][1]
            if 0 <= r < H and 0 <= c < W and mask[r, c]:
                pd = (b + k - 1) % 8                          # 前一個檢查過的（背景）鄰格
                pr, pc = cur[0] + D[pd][0], cur[1] + D[pd][1]
                nxt, b = (r, c), D.index((pr - r, pc - c))
                break
        if nxt is None or nxt == start:
            break
        cur = nxt
        out.append(cur)
    return out


def _rdp(pts, eps):
    """Ramer–Douglas–Peucker 折線簡化（pts: N×2）。"""
    if len(pts) < 3:
        return pts
    a, b = pts[0], pts[-1]
    ab = b - a
    L = np.hypot(*ab)
    v = pts - a
    d = (np.abs(ab[0] * v[:, 1] - ab[1] * v[:, 0]) / L) if L > 1e-9 else np.hypot(v[:, 0], v[:, 1])
    i = int(np.argmax(d))
    if d[i] <= eps:
        return np.array([a, b])
    return np.vstack([_rdp(pts[:i + 1], eps)[:-1], _rdp(pts[i:], eps)])


def _perimeter(free, res, ox, oy, inset=PERIM_INSET, eps=RDP_EPS):
    """
    沿最大一塊可走區的外緣（往內 inset 格）繞一圈，回傳簡化後的頂點 [(x, y), ...]（首尾不重複）。
    區塊內的洞（例如場地中間的箱子）先填平，只走外圈。
    """
    region = binary_erosion(free, iterations=inset) if inset > 0 else free.copy()
    lab, n = nd_label(region)
    if n == 0:
        return []
    sizes = np.bincount(lab.ravel())
    sizes[0] = 0
    region = binary_fill_holes(lab == int(np.argmax(sizes)))
    rc = _trace_outer(region)
    if len(rc) < 4:
        return []
    xy = np.array([(ox + c * res, oy + r * res) for r, c in rc], dtype=float)
    closed = np.vstack([xy, xy[:1]])
    simp = _rdp(closed, eps)[:-1]                          # 去掉重複的起點
    # 簡化後的每段都要在（未填洞前的）可走區內，否則退回原始輪廓點
    ring = np.vstack([simp, simp[:1]])
    if not all(_seg_free(free, res, ox, oy, ring[k], ring[k + 1]) for k in range(len(simp))):
        simp = xy
    return [(float(x), float(y)) for x, y in simp]


def _line_bounds(via):
    """由中途旗標還原每條掃描線在路點列中的 (頭, 尾) 索引；非中途點依序兩兩成對。"""
    ends = [i for i, v in enumerate(via) if not v]
    return list(zip(ends[0::2], ends[1::2]))


def coverage_mask(shape, res, ox, oy, segs, radius=COVER_R):
    """
    網格上離任一線段 <= radius 的格子（bool 陣列，形狀同 shape）。
    線段以半格間距取樣後標到網格上，再用距離轉換一次算出每格離最近取樣點的距離，
    格數再大也只跑一次，不必逐線段對全圖算距離。
    """
    H, W = shape
    hit = np.zeros(shape, bool)
    for p, q in segs:
        p, q = np.asarray(p, dtype=float), np.asarray(q, dtype=float)
        n = int(np.ceil(np.hypot(*(q - p)) / (res / 2))) + 1
        xy = p + np.outer(np.linspace(0.0, 1.0, n), q - p)
        c = np.round((xy[:, 0] - ox) / res).astype(int)
        r = np.round((xy[:, 1] - oy) / res).astype(int)
        ok = (r >= 0) & (r < H) & (c >= 0) & (c < W)
        hit[r[ok], c[ok]] = True
    if not hit.any():
        return hit
    return distance_transform_edt(~hit) * res <= radius


def coverage_ratio(free, res, ox, oy, segs, radius=COVER_R):
    """可走格（free=True）中被 segs 掃過的比例。"""
    total = int(free.sum())
    if not total:
        return 0.0
    return float((coverage_mask(free.shape, res, ox, oy, segs, radius) & free).sum()) / total


SCAN_AXES = ('pca', 'map_x')


def plan(free, res, ox, oy, spacing=SPACING, start=None, end_trim=END_TRIM,
         via_step=VIA_STEP, perimeter=True, scan_axis='pca', min_run=None):
    """
    完整的覆蓋路徑規劃，回傳含診斷資訊的 dict。

    輸入
      free    : 2-D bool 陣列，True = 可行走
      res     : 地圖解析度（公尺/格）
      ox, oy  : 地圖原點世界座標（公尺）
      spacing : 掃描線間距（公尺）
      start   : (x, y) 機器人起點世界座標；None 則從短軸投影最小的一端開始
      end_trim: 掃描線兩端各內縮的距離（公尺），見 END_TRIM
      via_step: 掃描線中途點最大間距（公尺），見 VIA_STEP；inf = 只給頭尾
      perimeter: 最後是否沿外緣補走一圈（見 _perimeter）
      scan_axis: 'pca'＝PCA 長軸當掃描方向（本專題方法）；'map_x'＝固定沿地圖 x 軸（對照組，傳統牛耕）
      min_run : 連續可走區間最短長度（公尺），短於此不走；None＝MIN_RUN
    輸出 dict
      waypoints : [(x, y), ...] 依序走訪的路點（掃描線已依 VIA_STEP 補上中途點）
      via       : [bool, ...] 與 waypoints 等長；True = 掃描線上的中途點
      kind      : ['line'/'move', ...] 與 waypoints 等長；到達該點的方式（見模組說明）
      sweeps    : [((x0, y0), (x1, y1)), ...] 依走訪順序的掃描線與外圈各段（不含換行銜接），算覆蓋率用
      perimeter : [(x, y), ...] 外圈頂點（未補中途點）；沒有外圈時為 []
      cells     : [[(x, y), ...], ...] 各 cell 的路點，已依走訪順序排列
      axes      : (重心, 掃描方向, 換行方向, 特徵值)；scan_axis='map_x' 時掃描方向固定為 (1, 0)
      pca_axis  : PCA 長軸（房間在地圖上的方向），與 scan_axis 無關
      n_runs    : 連續可走區間總數
      critical  : 臨界點清單 [(run 序號, 'split'/'merge'), ...]
    """
    empty = {'waypoints': [], 'via': [], 'kind': [], 'sweeps': [], 'perimeter': [],
             'cells': [], 'axes': None, 'n_runs': 0, 'critical': []}

    rows, cols = np.where(free)
    if len(rows) < 3:
        return empty

    pts = np.column_stack([ox + cols.astype(float) * res,
                           oy + rows.astype(float) * res])

    # ── 1. PCA：由環境自己決定掃描方向 ────────────────
    center, axis_a, axis_b, eigvals = principal_axes(pts)
    pca_axis = axis_a                              # 房間長軸在地圖上的方向（不論用哪種掃描方向都記）
    if scan_axis == 'map_x':                       # 對照組：不看環境，固定沿地圖座標軸掃
        axis_a, axis_b = np.array([1.0, 0.0]), np.array([0.0, 1.0])
    elif scan_axis != 'pca':
        raise ValueError(f'未知的 scan_axis：{scan_axis}')
    diffs  = pts - center
    proj_a = diffs @ axis_a
    proj_b = diffs @ axis_b

    # ── 2. 切帶並沿中心線取樣，得到連續可走區間 ───────
    b_min, b_max = proj_b.min(), proj_b.max()
    n_bands   = int(np.floor((b_max - b_min) / spacing)) + 1
    b_centers = b_min + spacing / 2 + spacing * np.arange(max(1, n_bands))

    runs = _slice_runs(free, res, ox, oy, center, axis_a, axis_b,
                       (proj_a.min(), proj_a.max()), b_centers,
                       min_len=max(res, MIN_RUN if min_run is None else min_run),
                       end_trim=end_trim)
    if not runs:
        return empty

    # ── 3. 區間數變化處即為臨界點，串成 cell ──────────
    succ, pred      = _link_runs(runs)
    cells, critical = _build_cells(runs, succ, pred)

    # ── 4. 貪婪最近鄰決定 cell 走訪順序與進入方向 ─────
    cur = (np.asarray(start, dtype=float) if start is not None
           else pts[np.lexsort((proj_a, proj_b))[0]])

    remaining, ordered, waypoints, via, kind = set(range(len(cells))), [], [], [], []
    ordered_via = []
    while remaining:
        best, best_d = None, None
        for ci in remaining:
            for reverse in (False, True):
                for flip in (False, True):
                    wps, vf = _cell_waypoints(cells[ci], runs, reverse, flip, via_step)
                    d = float(np.hypot(*(np.asarray(wps[0]) - cur)))
                    if best_d is None or d < best_d:
                        best, best_d = (ci, wps, vf), d
        ci, wps, vf = best
        remaining.discard(ci)
        ordered.append(wps)
        ordered_via.append(vf)
        waypoints += wps
        via       += vf
        # 進入 cell 的第一點要導航過去；之後掃描線與換行都是短直線，確認整段可走才直接開
        kind      += ['move'] + ['line' if _seg_free(free, res, ox, oy, wps[k - 1], wps[k]) else 'move'
                                 for k in range(1, len(wps))]
        cur = np.asarray(wps[-1], dtype=float)

    sweeps = [(wps[i], wps[j]) for wps, vf in zip(ordered, ordered_via)
              for i, j in _line_bounds(vf)]

    # ── 5. 外圈：從離目前位置最近的頂點起繞一圈回到原點 ─────
    ring = _perimeter(free, res, ox, oy) if perimeter else []
    if ring:
        ring_len = sum(np.hypot(*(np.subtract(ring[(k + 1) % len(ring)], ring[k])))
                       for k in range(len(ring)))
        if ring_len < PERIM_MIN_LEN:
            ring = []
    if ring:
        k0 = int(np.argmin([np.hypot(*(np.asarray(p) - cur)) for p in ring]))
        ring = ring[k0:] + ring[:k0]
        loop = ring + ring[:1]
        waypoints.append(loop[0]); via.append(False); kind.append('move')
        for k in range(1, len(loop)):
            seg = _densify(loop[k - 1], loop[k], via_step)[1:]
            waypoints += seg
            via       += [True] * (len(seg) - 1) + [False]
            kind      += ['line'] * len(seg)
            sweeps.append((loop[k - 1], loop[k]))

    return {'waypoints': waypoints,
            'via':       via,
            'kind':      kind,
            'sweeps':    sweeps,
            'perimeter': ring,
            'cells': ordered,
            'axes': (center, axis_a, axis_b, eigvals),
            'pca_axis': pca_axis,
            'n_runs': len(runs),
            'critical': critical}


def boustrophedon(free, res, ox, oy, spacing=SPACING, start=None):
    """
    在可走格（free=True）上計算牛耕路點，以 PCA 自動對齊空間主軸，
    並依掃描帶連通性把空間分解成數個 cell 後逐一覆蓋。

    輸出
      [(world_x, world_y), ...] 依序走訪的路點列表
    """
    return plan(free, res, ox, oy, spacing=spacing, start=start)['waypoints']
