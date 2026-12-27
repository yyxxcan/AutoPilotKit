# -*- coding: utf-8 -*-
"""
UI 多特征投票判定模块 —— 识别原神 PC 端"已进入游戏世界"

设计要点（v4）：
1. 特征分两级：
   - core（静态图标类，场景无关）：右上角活动栏、右下角技能/战技图标
   - aux（动态内容类，会随场景变化）：左上角小地图、左下角聊天框
   小地图内含地形、聊天框含消息，内容每帧都在变，用它们做强判据极易漏判，
   因此只作加分，不再参与"必须 ≥3 票"的硬门槛。
2. 匹配用 cv2.matchTemplate(TM_CCOEFF_NORMED)，支持多尺度（兼容 UI 缩放差异）
   和更大的搜索窗（兼容窗口化/DPI 造成的像素偏移）。
3. 决策规则见 decide_world()：core 命中 >=2 → 进入；core>=1 且 aux>=1 → 进入。
4. 模板目录优先 templates_v4（重裁的新模板），没有则回退 templates_v3。
   重裁：python ui_world_judge.py --rebuild <已确认的游戏世界截图>

用法：
    from ui_world_judge import judge_world
    ok, vote, hits, meta, reason = judge_world(img_path_or_ndarray)
"""
import os
import sys
import numpy as np
from PIL import Image

try:
    import cv2
    HAS_CV2 = True
except Exception:                                    # 无 cv2 时退回 numpy 实现
    cv2 = None
    HAS_CV2 = False

_HERE = os.path.dirname(os.path.abspath(__file__))
_BASE_V3 = os.path.join(_HERE, "templates_v3")
_BASE_V4 = os.path.join(_HERE, "templates_v4")

# 相对 ROI（1920x1080 基准，按截图尺寸等比缩放）+ 阈值 + 匹配模式
#   core=True 静态图标（场景无关）；core=False 动态内容（只作加分）
#   pad: 搜索窗外扩像素（容忍位置偏移）；scales: 多尺度模板（容忍 UI 缩放）
FEATURES = [
    # 整块特征（v3 原样）：只作加分，不再单独作为进入硬判据
    # —— ui_topbar2 混入"新内容感叹号"角标、ui_keye 混入 UID 数字（跨账号必失效），
    #    整块相关系数被这些动态像素拉低，实测只能到 0.4~0.9。
    {"name": "ui_topbar2", "rel": (0.779, 0.012, 0.938, 0.072), "thr": 0.70,
     "edge": False, "pad": 24, "core": False, "scales": (0.94, 1.00, 1.06)},
    {"name": "ui_keye",    "rel": (0.909, 0.949, 0.969, 0.994), "thr": 0.72,
     "edge": True,  "pad": 20, "core": False, "scales": (0.94, 1.00, 1.06)},
    {"name": "ui_keyz",    "rel": (0.871, 0.890, 0.902, 0.945), "thr": 0.70,
     "edge": False, "pad": 20, "core": False, "scales": (0.94, 1.00, 1.06)},
    {"name": "ui_map",     "rel": (0.011, 0.019, 0.092, 0.197), "thr": 0.52,
     "edge": False, "pad": 24, "core": False, "scales": (1.00,)},
    {"name": "ui_chat",    "rel": (0.006, 0.856, 0.069, 0.955), "thr": 0.70,
     "edge": False, "pad": 20, "core": False, "scales": (1.00,)},
]

# 子块派生特征：从整块模板内部再切出"结构稳定、不含动态像素"的小块，作为进入硬判据。
#   src   —— 源模板名
#   frac  —— 在源模板内的相对裁剪范围 (x1,y1,x2,y2)，0~1
# 这样做的收益：
#   1. ui_topbar2 切成 4 个图标，某 1 个图标多出"新内容感叹号"只影响它自己，
#      不再把整块相关系数拖到 0.7 以下（实测整块最高 0.94，其余常 0.2~0.5）；
#   2. ui_keye 只取左侧 Q 键，右边那串 UID 数字被彻底排除 ——
#      多账号工具切账号后 UID 必变，含 UID 的整块模板在别的账号上必然失配。
SUBSPECS = [
    {"name": "ui_topbar_i0", "src": "ui_topbar2", "frac": (0.00, 0.00, 0.25, 1.00),
     "thr": 0.74, "edge": False, "pad": 18, "core": True, "scales": (0.96, 1.00, 1.04)},
    {"name": "ui_topbar_i1", "src": "ui_topbar2", "frac": (0.25, 0.00, 0.50, 1.00),
     "thr": 0.74, "edge": False, "pad": 18, "core": True, "scales": (0.96, 1.00, 1.04)},
    {"name": "ui_topbar_i2", "src": "ui_topbar2", "frac": (0.50, 0.00, 0.75, 1.00),
     "thr": 0.74, "edge": False, "pad": 18, "core": True, "scales": (0.96, 1.00, 1.04)},
    {"name": "ui_topbar_i3", "src": "ui_topbar2", "frac": (0.75, 0.00, 1.00, 1.00),
     "thr": 0.74, "edge": False, "pad": 18, "core": True, "scales": (0.96, 1.00, 1.04)},
    {"name": "ui_qkey",     "src": "ui_keye",    "frac": (0.00, 0.00, 0.36, 1.00),
     "thr": 0.72, "edge": True,  "pad": 16, "core": True, "scales": (0.96, 1.00, 1.04)},
]

VOTE_MIN = 3                     # 旧接口兼容（vote >= VOTE_MIN）
CORE_MIN = 2                     # core 特征命中 >= 2 直接判定进入游戏世界

_templates = None
_template_dir = None


def _template_base():
    """优先 templates_v4（重裁），没有则回退 templates_v3。"""
    for d in (_BASE_V4, _BASE_V3):
        if os.path.isdir(d) and os.path.isfile(os.path.join(d, "ui_topbar2.png")):
            return d
    return _BASE_V3


def _sub_rel(src_rel, frac):
    """把源模板的相对 ROI 与块内相对范围合成子块的相对 ROI。"""
    x1, y1, x2, y2 = src_rel
    w, h = x2 - x1, y2 - y1
    fx1, fy1, fx2, fy2 = frac
    return (x1 + w * fx1, y1 + h * fy1, x1 + w * fx2, y1 + h * fy2)


def _load_templates():
    """加载模板：整块 + 子块派生，统一存进 self._templates[name] = 灰度数组。"""
    global _templates, _template_dir, FEATURES_ALL
    if _templates is None:
        base = _template_base()
        _template_dir = base
        _templates = {}
        raw = {}
        for f in FEATURES:
            p = os.path.join(base, f["name"] + ".png")
            if not os.path.isfile(p):
                continue
            arr = np.asarray(Image.open(p).convert("L"), dtype=np.float32)
            raw[f["name"]] = arr
            _templates[f["name"]] = arr
        # 生成子块派生特征（源模板缺失则跳过）
        derived = []
        for sub in SUBSPECS:
            src = raw.get(sub["src"])
            if src is None:
                continue
            h, w = src.shape
            fx1, fy1, fx2, fy2 = sub["frac"]
            x1, x2 = int(round(fx1 * w)), int(round(fx2 * w))
            y1, y2 = int(round(fy1 * h)), int(round(fy2 * h))
            if x2 - x1 < 8 or y2 - y1 < 6:
                continue
            _templates[sub["name"]] = src[y1:y2, x1:x2].copy()
            src_feat = next((f for f in FEATURES if f["name"] == sub["src"]), None)
            if src_feat is None:
                continue
            derived.append({
                "name": sub["name"],
                "rel": _sub_rel(src_feat["rel"], sub["frac"]),
                "thr": sub["thr"], "edge": sub["edge"], "pad": sub["pad"],
                "core": sub["core"], "scales": sub["scales"],
            })
        FEATURES_ALL = list(FEATURES) + derived
    return _templates


FEATURES_ALL = []


def features_all():
    """返回实际参与投票的全部特征（整块 + 子块派生）。"""
    _load_templates()
    return FEATURES_ALL


def templates_dir():
    _load_templates()
    return _template_dir


def _sobel_mag(a):
    a = a.astype(np.float32)
    if HAS_CV2:
        gx = cv2.Sobel(a, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(a, cv2.CV_32F, 0, 1, ksize=3)
        return cv2.magnitude(gx, gy)
    gy, gx = np.gradient(a.astype(np.float64))
    return np.hypot(gx, gy).astype(np.float32)


def _corr(t, p):
    """零均值归一化相关系数（无 cv2 时的兜底实现）"""
    t = t - t.mean()
    p = p - p.mean()
    d = np.sqrt((t ** 2).sum() * (p ** 2).sum())
    return float((t * p).sum() / d) if d > 1e-6 else 0.0


def _search_window(f, W, H, tw, th):
    """按 ROI + pad 算出搜索窗，并保证窗口不小于模板。"""
    x1, y1, x2, y2 = f["rel"]
    pad = f["pad"]
    rx1, rx2 = int(round(x1 * W)), int(round(x2 * W))
    ry1, ry2 = int(round(y1 * H)), int(round(y2 * H))
    sx1 = max(0, min(rx1 - pad, W - tw))
    sy1 = max(0, min(ry1 - pad, H - th))
    sx2 = min(W, max(rx2 + pad, sx1 + tw))
    sy2 = min(H, max(ry2 + pad, sy1 + th))
    return sx1, sy1, sx2, sy2


def _match_feature(f, img, tpl):
    """多尺度滑窗匹配，返回最高得分（0~1）。"""
    H, W = img.shape
    best = -1.0
    for s in f.get("scales", (1.0,)):
        tw = max(8, int(round(tpl.shape[1] * s)))
        th = max(8, int(round(tpl.shape[0] * s)))
        if tw >= W - 2 or th >= H - 2:
            continue
        t = cv2.resize(tpl, (tw, th), interpolation=cv2.INTER_AREA) if HAS_CV2 else \
            np.asarray(Image.fromarray(tpl.astype(np.uint8)).resize((tw, th), Image.LANCZOS),
                       dtype=np.float32)
        sx1, sy1, sx2, sy2 = _search_window(f, W, H, tw, th)
        roi = img[sy1:sy2, sx1:sx2]
        if roi.shape[0] < th or roi.shape[1] < tw:
            continue
        if f["edge"]:
            t = _sobel_mag(t)
            roi = _sobel_mag(roi)
        if HAS_CV2:
            res = cv2.matchTemplate(roi.astype(np.float32), t.astype(np.float32),
                                    cv2.TM_CCOEFF_NORMED)
            if res.size:
                sc = float(np.nanmax(res))
                if sc > best:
                    best = sc
        else:
            for y in range(0, roi.shape[0] - th + 1):
                for x in range(0, roi.shape[1] - tw + 1):
                    sc = _corr(t.astype(np.float64), roi[y:y + th, x:x + tw].astype(np.float64))
                    if sc > best:
                        best = sc
    return max(best, -1.0)


def decide_world(hits):
    """分层投票决策。返回 (is_world, reason)

    核心（core）特征 = 顶部四个图标栏子块 + 右下 Q 键子块，全部是结构稳定的静态图标，
    与账号/场景/地形无关；命中 >= CORE_MIN(2) 即判定进入游戏世界。
    小地图/聊天框/整块活动栏属动态内容，只作加分。
    """
    core = [h for h in hits if h.get("core")]
    aux = [h for h in hits if not h.get("core")]
    ch = sum(1 for h in core if h["hit"])
    ah = sum(1 for h in aux if h["hit"])
    if ch >= CORE_MIN:
        return True, f"核心静态特征 {ch}/{len(core)} 命中"
    if ch >= 1 and ah >= 2:
        return True, f"核心 {ch}/{len(core)} + 辅助 {ah}/{len(aux)} 命中"
    # 兜底：某一块整块特征相关度 >= 0.90 已是"同一画面"级别的强证据
    #（大门/加载画面实测最高只有 0.43，不可能是偶然命中）
    strong = [h for h in hits if h["score"] >= 0.90]
    if strong:
        best = max(strong, key=lambda h: h["score"])
        return True, f"整块特征强命中 {best['name']}={best['score']:.2f}"
    return False, f"核心 {ch}/{len(core)}、辅助 {ah}/{len(aux)} 均未达标"


def judge_screenshot(img_src):
    """输入：图片路径或 PIL/numpy 图像。返回 (vote, hits)"""
    if isinstance(img_src, str):
        img = np.asarray(Image.open(img_src).convert("L"), dtype=np.float32)
    elif isinstance(img_src, Image.Image):
        img = np.asarray(img_src.convert("L"), dtype=np.float32)
    else:
        img = np.asarray(img_src, dtype=np.float32)
        if img.ndim == 3:
            img = img.mean(axis=2)
    tmpl = _load_templates()
    hits = []
    for f in features_all():
        tpl = tmpl.get(f["name"])
        if tpl is None:
            continue
        score = _match_feature(f, img, tpl)
        hits.append({"name": f["name"], "score": round(float(score), 4),
                     "thr": f["thr"], "hit": score >= f["thr"],
                     "core": f.get("core", False)})
    vote = sum(1 for h in hits if h["hit"])
    return vote, hits


# ---------- 高分辨率兼容包装（模仿 BetterGI DeriveTo1080P + ScaleConverter） ----------

def normalize_screenshot(img_src):
    """截图归一化：任意分辨率 -> 1920x1080 基准画布。

    - >1080P（W>1920 或 H>1080）：按 scale = min(W/1920, H/1080) 整帧等比缩小，
      保证不变形；非 16:9 取较小比例，大的一边溢出画布（同 BetterGI DeriveTo1080P）。
    - 小于 1080P：整帧等比放大到 1080P 基准（等效 BetterGI 低分辨率模板缩放）。
    - 返回 (pil_img, scale, orig_w, orig_h)；scale = 原尺寸 / 归一化尺寸，
      识别后坐标乘回 scale 即还原到原始分辨率。
    """
    if isinstance(img_src, str):
        pil = Image.open(img_src).convert("RGB")
    elif isinstance(img_src, Image.Image):
        pil = img_src.convert("RGB")
    else:
        arr = np.asarray(img_src)
        pil = Image.fromarray(arr).convert("RGB")
    w, h = pil.size
    if w > 1920 or h > 1080:
        scale = min(w / 1920.0, h / 1080.0)
        nw = max(1, int(round(w / scale)))
        nh = max(1, int(round(h / scale)))
    else:
        scale = max(w / 1920.0, h / 1080.0)
        nw = max(1, int(round(w / scale)))
        nh = max(1, int(round(h / scale)))
    pil = pil.resize((nw, nh), Image.LANCZOS)
    return pil, scale, w, h


def restore_rect(norm_rect, scale):
    """坐标还原（模仿 BetterGI ScaleConverter）：把归一化画布上的 (x1,y1,x2,y2)
    按 scale 还原到原始分辨率。"""
    x1, y1, x2, y2 = norm_rect
    return (int(round(x1 * scale)), int(round(y1 * scale)),
            int(round(x2 * scale)), int(round(y2 * scale)))


def _vote_on(gray, scale):
    """在归一化灰度图上跑特征投票（特征/阈值/投票规则与 judge_screenshot 完全一致）。"""
    H, W = gray.shape
    tmpl = _load_templates()
    hits = []
    for f in features_all():
        tpl = tmpl.get(f["name"])
        if tpl is None:
            continue
        score = _match_feature(f, gray, tpl)
        hit = score >= f["thr"]
        x1, y1, x2, y2 = f["rel"]
        roi_norm = (int(round(x1 * W)), int(round(y1 * H)),
                    int(round(x2 * W)), int(round(y2 * H)))
        hits.append({"name": f["name"], "score": round(float(score), 4),
                     "thr": f["thr"], "hit": hit, "core": f.get("core", False),
                     "roi_norm": roi_norm, "roi_orig": restore_rect(roi_norm, scale)})
    return sum(1 for h in hits if h["hit"]), hits


def judge_screenshot_adaptive(img_src):
    """自适应入口：任意分辨率截图 -> 截图归一化 -> 1080P 基准特征投票
    -> 坐标还原回原始分辨率。

    返回 (vote, hits, meta)：
      vote         命中的特征数
      hits         [{name, score, thr, hit, core, roi_norm, roi_orig}, ...]
      meta         {scale, orig_size, norm_size}
    """
    pil, scale, ow, oh = normalize_screenshot(img_src)
    gray = np.asarray(pil.convert("L"), dtype=np.float32)
    vote, hits = _vote_on(gray, scale)
    meta = {"scale": scale, "orig_size": (ow, oh), "norm_size": pil.size}
    return vote, hits, meta


def judge_world(img_src):
    """主入口：返回 (is_world, vote, hits, meta, reason)"""
    vote, hits, meta = judge_screenshot_adaptive(img_src)
    ok, reason = decide_world(hits)
    return ok, vote, hits, meta, reason


def is_game_world(img_src):
    vote, hits = judge_screenshot(img_src)
    return decide_world(hits)[0]


def is_game_world_adaptive(img_src):
    return judge_world(img_src)[0]


# ---------- 模板重裁（拿到确认的游戏世界截图后用它更新模板） ----------

def rebuild_templates(img_src, out_dir=_BASE_V4, log=print, force=False):
    """从一张【已确认是游戏世界】的截图按相对坐标重裁模板，写入 templates_v4。

    安全阀：先用当前模板判定这张图，判为"非游戏世界"则拒绝重裁（防止拿大门/加载画面
    当样本把模板彻底弄坏）；确认无误后确实要用，可加 force=True。

    用法：python ui_world_judge.py --rebuild D:\\shot_world.png
    """
    if not force:
        try:
            ok, vote, hits, meta, reason = judge_world(img_src)
        except Exception as e:
            ok, reason = False, f"预校验异常: {e}"
        if not ok:
            log(f"拒绝重裁：该截图当前判定为【非游戏世界】（{reason}）。"
                f"请提供明确已进入游戏世界的截图；确需强制使用请加 --force")
            return []
        log(f"预校验通过：{reason}，开始重裁")
    pil, scale, ow, oh = normalize_screenshot(img_src)
    gray = pil.convert("L")
    W, H = gray.size
    os.makedirs(out_dir, exist_ok=True)
    saved = []
    for f in FEATURES:
        x1, y1, x2, y2 = f["rel"]
        box = (int(round(x1 * W)), int(round(y1 * H)),
               int(round(x2 * W)), int(round(y2 * H)))
        crop = gray.crop(box)
        if crop.size[0] < 8 or crop.size[1] < 8:
            log(f"跳过 {f['name']}：裁剪区域过小 {crop.size}")
            continue
        p = os.path.join(out_dir, f["name"] + ".png")
        crop.save(p)
        saved.append(p)
        log(f"已重裁 {f['name']} -> {p} size={crop.size}")
    global _templates, _template_dir
    _templates = None
    _template_dir = None
    return saved


if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0] == "--rebuild":
        force = "--force" in args
        paths = [a for a in args[1:] if not a.startswith("--")]
        for p in paths:
            rebuild_templates(p, force=force)
        sys.exit(0)
    log = print
    log(f"templates: {templates_dir()}  cv2={'yes' if HAS_CV2 else 'no'}")
    for p in args:
        ok, vote, hits, meta, reason = judge_world(p)
        log(f"== {p} 原始={meta['orig_size']} 归一化={meta['norm_size']} "
            f"scale={meta['scale']:.4f} 投票={vote}/{len(hits)} "
            f"判定={'游戏世界' if ok else '非游戏世界'}（{reason}）")
        for h in hits:
            tag = "CORE" if h["core"] else "aux "
            log(f"   [{tag}] {h['name']}: score={h['score']} thr={h['thr']} "
                f"{'HIT' if h['hit'] else 'miss'} roi_orig={h['roi_orig']}")
