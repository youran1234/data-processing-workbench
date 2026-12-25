"""把数据库里的数据整理成「AI 能直接读」的分析包，并可调用兼容 OpenAI 的接口。

设计原则：
1) 不把几万行原始数据直接丢给模型，先做统计 + 降采样，控制上下文长度；
2) 摘要里把单位、量化步长、已知固件缺陷都写清楚，避免模型误判；
3) API Key 只存在本机配置文件里，绝不写日志。
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np
import pandas as pd

import 振弦数据库 as db

FREQ_COLS = ["频率CH1", "频率CH2", "频率CH3", "频率CH4"]
TEMP_COLS = ["温度CH1", "温度CH2", "温度CH3", "温度CH4"]
ALL_COLS = FREQ_COLS + TEMP_COLS

# 频率单位：0.1 Hz/计数；温度量化 0.25 ℃
FREQ_UNIT = "计数（1 计数 = 0.1 Hz）"
TEMP_UNIT = "℃（量化步长 0.25 ℃）"


def _series_stats(s: pd.Series) -> dict:
    s = pd.to_numeric(s, errors="coerce")
    v = s.dropna()
    if len(v) == 0:
        return {"n": 0}
    diff = v.diff().dropna()
    # 线性趋势（每天变化多少计数）
    x = np.arange(len(v), dtype=float)
    slope = float(np.polyfit(x, v.to_numpy(dtype=float), 1)[0]) if len(v) > 2 else 0.0
    span_s = 0.0
    return {
        "n": int(len(v)),
        "first": float(v.iloc[0]),
        "last": float(v.iloc[-1]),
        "min": float(v.min()),
        "max": float(v.max()),
        "mean": float(v.mean()),
        "std": float(v.std(ddof=1)) if len(v) > 1 else 0.0,
        "noise": float(diff.std(ddof=1)) if len(diff) > 1 else 0.0,
        "slope_per_sample": slope,
        "span_s": span_s,
    }


def _outliers(s: pd.Series, threshold: float) -> int:
    """滚动中位 ±threshold 之外的条数（单点毛刺）。"""
    v = pd.to_numeric(s, errors="coerce")
    med = v.rolling(11, center=True, min_periods=5).median()
    return int(((v - med).abs() > threshold).sum())


def _clean(df: pd.DataFrame, chs: list[str]) -> pd.DataFrame:
    """把明显无效的读数置空：频率 < 100 计数视为失振/未接，温度 ≤ 0 视为未接。"""
    out = df.copy()
    for col in chs:
        v = pd.to_numeric(out[col], errors="coerce")
        if col in FREQ_COLS:
            v = v.where(v >= 100)
        else:
            v = v.where(v > 0)
        out[col] = v
    return out


def build_bundle(conn, board: str | None, t0: str | None, t1: str | None,
                 minutes: int = 10, chs: list[str] | None = None) -> dict:
    """生成分析包：{summary(文字), csv(降采样数据), meta}。"""
    chs = chs or ALL_COLS
    df = db.query(conn, board, t0, t1)
    if df.empty:
        raise ValueError("这个范围里没有数据，先把时间范围或板号放宽一点。")
    df["时间"] = pd.to_datetime(df["时间"])
    df = df.sort_values("时间")
    df = _clean(df, chs)

    span_h = (df["时间"].iloc[-1] - df["时间"].iloc[0]).total_seconds() / 3600
    gaps = df["时间"].diff().dt.total_seconds().dropna()
    med_gap = float(gaps.median()) if len(gaps) else 0.0
    p95_gap = float(gaps.quantile(0.95)) if len(gaps) else 0.0
    max_gap = float(gaps.max()) if len(gaps) else 0.0
    long_gaps = int((gaps > 300).sum()) if len(gaps) else 0

    boards = sorted(df["主板号"].dropna().unique().tolist())
    lines: list[str] = []
    lines.append("# 振弦式应变传感器数据摘要")
    lines.append("")
    lines.append(f"- 数据来源：本机「数据处理工作台」数据库")
    lines.append(f"- 主板号：{'、'.join(boards) if boards else '—'}")
    lines.append(f"- 时间范围：{df['时间'].iloc[0]:%Y-%m-%d %H:%M:%S} ~ {df['时间'].iloc[-1]:%Y-%m-%d %H:%M:%S}"
                 f"（{span_h:.2f} 小时）")
    lines.append(f"- 记录条数：{len(df):,}；采样间隔 中位 {med_gap:.2f} 秒 / "
                 f"95 分位 {p95_gap:.1f} 秒 / 最大 {max_gap / 60:.1f} 分钟；"
                 f"超过 5 分钟的断档 {long_gaps} 处")
    lines.append("- 采集节律：设备通常每 2~10 分钟集中上传一小批（批内约 10 秒一条），"
                 "所以几秒到几十秒的短间隔属正常，不要当成丢数。")
    lines.append(f"- 频率单位：{FREQ_UNIT}；温度单位：{TEMP_UNIT}")
    lines.append("- 已知情况：设备固件偶尔会发出 0x45 填充帧（读数无效，已在库里标备注）；"
                 "不同设备的 RTC 可能相差几分钟到十几小时，跨设备比较前要先对时。")
    lines.append("")

    # 每通道统计
    lines.append("## 各通道统计")
    lines.append("")
    lines.append("| 通道 | 有效数 | 首值 | 末值 | 变化 | 最小 | 最大 | 均值 | 标准差 | 逐点噪声σ | 趋势(计数/天) | 离群点 |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
    per_day = 86400.0 / med_gap if med_gap else 0.0
    stats = {}
    for col in chs:
        st = _series_stats(df[col])
        stats[col] = st
        if not st.get("n"):
            lines.append(f"| {col} | 0 | — | — | — | — | — | — | — | — | — | — |")
            continue
        thr = 150 if col in FREQ_COLS else 1.5
        out = _outliers(df[col], thr)
        slope_day = st["slope_per_sample"] * per_day
        lines.append(
            f"| {col} | {st['n']:,} | {st['first']:.2f} | {st['last']:.2f} | "
            f"{st['last'] - st['first']:+.2f} | {st['min']:.2f} | {st['max']:.2f} | "
            f"{st['mean']:.2f} | {st['std']:.2f} | {st['noise']:.2f} | "
            f"{slope_day:+.1f} | {out} |")
    lines.append("")

    # 温度与频率的关系
    lines.append("## 频率-温度关系（同通道线性拟合）")
    lines.append("")
    lines.append("| 通道 | 温度范围 | 频率变化/℃ | 相关系数 r |")
    lines.append("|---|---|---|---|")
    for i, fcol in enumerate(FREQ_COLS):
        tcol = TEMP_COLS[i]
        if fcol not in chs or tcol not in df:
            continue
        sub = df[[fcol, tcol]].apply(pd.to_numeric, errors="coerce").dropna()
        if len(sub) < 10:
            lines.append(f"| {fcol} | 数据不足 | — | — |")
            continue
        k, b = np.polyfit(sub[tcol], sub[fcol], 1)
        r = float(np.corrcoef(sub[tcol], sub[fcol])[0, 1])
        lines.append(f"| {fcol} | {sub[tcol].min():.2f} ~ {sub[tcol].max():.2f} ℃ | "
                     f"{k:+.1f} 计数/℃ | {r:+.3f} |")
    lines.append("")

    # 降采样序列
    step = max(1, int(minutes))
    ts = df.set_index("时间")[chs].apply(pd.to_numeric, errors="coerce")
    rs = ts.resample(f"{step}min").mean().dropna(how="all")
    rs = rs.round(3)
    rs.index = rs.index.strftime("%Y-%m-%d %H:%M")
    csv_text = rs.reset_index().rename(columns={"index": "时间", "时间": "时间"}).to_csv(index=False)

    meta = {
        "board": board, "boards": boards, "rows": int(len(df)),
        "from": df["时间"].iloc[0].strftime("%Y-%m-%d %H:%M:%S"),
        "to": df["时间"].iloc[-1].strftime("%Y-%m-%d %H:%M:%S"),
        "hours": round(span_h, 2), "median_gap": round(med_gap, 2),
        "p95_gap": round(p95_gap, 1), "max_gap_min": round(max_gap / 60, 1),
        "long_gaps": long_gaps, "minutes": step, "resampled": int(len(rs)),
        "channels": chs,
    }
    return {"summary": "\n".join(lines), "csv": csv_text, "meta": meta}


PROMPT_TEMPLATE = """你是结构健康监测方向的数据分析工程师。下面是我用振弦式应变传感器采集的数据摘要，
以及按 {minutes} 分钟降采样后的序列（CSV）。请只依据这些数据做分析，不确定就说不确定。

【我最关心】
1. 各通道的总体趋势：是否在漂移/加载/卸载，幅度和速率是多少；
2. 有没有异常：台阶、突跳、单点毛刺、长时间断档、某个通道明显不跟随其他通道；
3. 温度的影响有多大：扣除温度后的"真实"变化大概多少；
4. 数据质量结论：这套数据能不能用于定量分析，需要注意什么；
5. 下一步建议（要不要补测、怎么布置、看哪几段）。

【输出要求】
- 先给 5 行以内的结论，再分点给依据（引用具体数值/时间点）；
- 数值保留合适有效位，频率按 0.1 Hz/计数换算成 Hz 时请说明；
- 中文回答，不要客套。

=== 数据摘要 ===
{summary}

=== 降采样序列（每 {minutes} 分钟均值，共 {rows} 行） ===
{csv}
"""


def build_prompt(bundle: dict, max_rows: int = 400) -> str:
    """拼出可直接粘给任意 AI 的提示词（行数太多时只带前 max_rows 行并注明）。"""
    meta = bundle["meta"]
    csv_text = bundle["csv"]
    lines = csv_text.splitlines()
    note = ""
    if len(lines) - 1 > max_rows:
        lines = lines[:max_rows + 1]
        note = (f"\n（为控制篇幅，这里只给前 {max_rows} 行，共 {meta['resampled']} 行；"
                f"完整序列见导出的 CSV）")
    return PROMPT_TEMPLATE.format(
        minutes=meta["minutes"], summary=bundle["summary"],
        rows=meta["resampled"], csv="\n".join(lines) + note)


def export_bundle(bundle: dict, out_dir: Path, prompt: str | None = None) -> tuple[Path, Path]:
    """把摘要 + 提示词写成 .md，把降采样序列写成 .csv。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    meta = bundle["meta"]
    stamp = pd.Timestamp.now().strftime("%Y%m%d_%H%M%S")
    name = f"AI分析_{meta['board'] or '全部'}_{stamp}"
    md = out_dir / f"{name}.md"
    csv_path = out_dir / f"{name}.csv"
    md.write_text((prompt or bundle["summary"]) + "\n", encoding="utf-8")
    csv_path.write_text(bundle["csv"], encoding="utf-8-sig")
    return md, csv_path


# ------------------------------------------------------------------ 接口调用
def load_config(path: Path) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_config(path: Path, cfg: dict) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def ask_ai(base_url: str, api_key: str, model: str, system: str, user: str,
           on_chunk=None, timeout: int = 300) -> str:
    """调用兼容 OpenAI 的 /chat/completions，边收边回调（on_chunk(text)）。"""
    url = base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"
    body = json.dumps({
        "model": model,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "stream": True,
        "temperature": 0.3,
    }).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    if api_key:
        req.add_header("Authorization", f"Bearer {api_key}")
    out: list[str] = []
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line or not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            try:
                obj = json.loads(payload)
            except json.JSONDecodeError:
                continue
            choices = obj.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            piece = delta.get("content") or ""
            if piece:
                out.append(piece)
                if on_chunk:
                    on_chunk(piece)
    return "".join(out)


SYSTEM_PROMPT = ("你是经验丰富的结构监测数据分析师，擅长振弦式传感器（频率式）数据处理。"
                 "回答要具体、可执行，引用数据中的数值和时间点，不要编造数据里没有的信息。")

# ------------------------------------------------------------------ 预设
PRESETS = [
    {"name": "DeepSeek", "base_url": "https://api.deepseek.com/v1",
     "models": ["deepseek-chat", "deepseek-reasoner"]},
    {"name": "Kimi（月之暗面）", "base_url": "https://api.moonshot.cn/v1",
     "models": ["moonshot-v1-8k", "moonshot-v1-32k"]},
    {"name": "通义千问（阿里云）", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
     "models": ["qwen-plus", "qwen-max"]},
    {"name": "智谱 GLM", "base_url": "https://open.bigmodel.cn/api/paas/v4",
     "models": ["glm-4-flash", "glm-4-plus"]},
    {"name": "本地 Ollama", "base_url": "http://localhost:11434/v1",
     "models": ["qwen2.5:7b", "llama3.1:8b"]},
    {"name": "自定义", "base_url": "", "models": []},
]


def _chat_url(base_url: str) -> str:
    url = base_url.rstrip("/")
    if url.endswith("/chat/completions"):
        url = url[: -len("/chat/completions")]
    return url


def list_models(base_url: str, api_key: str = "", timeout: int = 15) -> list[str]:
    """GET {base}/models —— 大部分兼容 OpenAI 的服务都实现了；失败返回空列表。"""
    url = _chat_url(base_url) + "/models"
    req = urllib.request.Request(url, method="GET")
    if api_key:
        req.add_header("Authorization", f"Bearer {api_key}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        obj = json.loads(resp.read().decode("utf-8", "replace"))
    items = obj.get("data") or obj.get("models") or []
    out = []
    for it in items:
        if isinstance(it, dict):
            mid = it.get("id") or it.get("name")
            if mid:
                out.append(str(mid))
        elif isinstance(it, str):
            out.append(it)
    return sorted(set(out))


def test_connection(base_url: str, api_key: str = "", model: str = "",
                    timeout: int = 20) -> dict:
    """验证连接：先列模型，再发一条 1 token 的最小请求，返回可用性与延迟。"""
    import time
    t0 = time.time()
    models: list[str] = []
    note = ""
    try:
        models = list_models(base_url, api_key, timeout=timeout)
    except urllib.error.HTTPError as exc:
        note = f"列模型失败 HTTP {exc.code}" + ("（该服务没实现 /models，继续试对话接口）"
                                                 if exc.code in (401, 403, 404) else "")
    except Exception as exc:                      # noqa: BLE001
        note = f"列模型失败：{type(exc).__name__}: {exc}"

    if not model:
        model = models[0] if models else ""
    if not model:
        return {"ok": False, "latency_ms": int((time.time() - t0) * 1000),
                "models": models, "error": note or "没有填模型，也列不出模型"}

    url = _chat_url(base_url) + "/chat/completions"
    body = json.dumps({"model": model,
                       "messages": [{"role": "user", "content": "ping"}],
                       "max_tokens": 1, "stream": False}).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    if api_key:
        req.add_header("Authorization", f"Bearer {api_key}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            obj = json.loads(resp.read().decode("utf-8", "replace"))
        used = (obj.get("model") or model)
        return {"ok": True, "latency_ms": int((time.time() - t0) * 1000),
                "models": models, "model": used,
                "error": "" if not note else note}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        return {"ok": False, "latency_ms": int((time.time() - t0) * 1000),
                "models": models, "error": f"HTTP {exc.code}：{detail}"}
    except Exception as exc:                      # noqa: BLE001
        return {"ok": False, "latency_ms": int((time.time() - t0) * 1000),
                "models": models, "error": f"{type(exc).__name__}: {exc}"}
