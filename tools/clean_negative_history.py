"""清洗历史雨量存档中的负值（统一改为 0）。

背景：Open-Meteo 上游偶发 -0.1 等负降水量，2026-11 的少量历史预报记录/CSV 中留有 -0.1。
新版本已在抓取解析/计算/接口输出多层按 0 处理；本脚本用于**一次性清理旧存档**。

用法：
  python tools/clean_negative_history.py --local          # 清理本地 data/history + data/csv
  python tools/clean_negative_history.py                  # 清理 GitHub 仓库 main（需有效 GITHUB_TOKEN）

云端清理通过 GitHub Git Data API 原子提交（blob → tree → commit → 更新 ref），
只改含负值的文件；并发导致 ref 冲突时自动重试。
"""

from __future__ import annotations

import argparse
import base64
import csv
import io
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OWNER, REPO = "vivihine", "yagang-rainwatch"


def _load_token() -> str:
    env_file = ROOT / ".env.local"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("GITHUB_TOKEN="):
                return line.split("=", 1)[1].strip()
    return os.environ.get("GITHUB_TOKEN", "").strip()


def clamp_record(obj) -> tuple[object, int]:
    """递归把记录中的负数（雨量）改为 0.0。返回 (新对象, 替换个数)。"""
    count = 0

    def walk(v):
        nonlocal count
        if isinstance(v, dict):
            return {k: walk(val) for k, val in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)) and v < 0:
            count += 1
            return 0.0
        return v

    return walk(obj), count


def clean_jsonl_text(text: str) -> tuple[str, int]:
    out_lines = []
    total = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        rec2, n = clamp_record(rec)
        total += n
        out_lines.append(json.dumps(rec2, ensure_ascii=False))
    return "\n".join(out_lines) + ("\n" if out_lines else ""), total


def clean_csv_text(text: str) -> tuple[str, int]:
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        return text, 0
    header = rows[0]
    try:
        mm_idx = header.index("mm")
    except ValueError:
        return text, 0
    clamp_cols = {mm_idx}
    for name in ("spread_mm", "qweather_mm"):
        if name in header:
            clamp_cols.add(header.index(name))
    total = 0
    for row in rows[1:]:
        for idx in clamp_cols:
            if idx < len(row):
                try:
                    fv = float(row[idx])
                except ValueError:
                    continue
                if fv < 0:
                    row[idx] = "0.0"
                    total += 1
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerows(rows)
    return "\ufeff" + buf.getvalue(), total


def do_local() -> None:
    data = ROOT / "data"
    for path in sorted((data / "history").glob("*.jsonl")):
        text, n = clean_jsonl_text(path.read_text(encoding="utf-8"))
        if n:
            path.write_text(text, encoding="utf-8")
        print(f"{path.name}: 替换负值 {n} 处")
    csv_path = data / "csv" / "yagang_rain_forecast.csv"
    if csv_path.exists():
        raw = csv_path.read_text(encoding="utf-8-sig")
        text, n = clean_csv_text(raw)
        if n:
            csv_path.write_text(text, encoding="utf-8")
        print(f"{csv_path.name}: 替换负值 {n} 处")


def _api(token: str, method: str, path: str, payload=None):
    import urllib.request

    body = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        "https://api.github.com" + path, data=body, method=method,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28",
                 "Content-Type": "application/json", "User-Agent": "yagang-clean/1.0"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


def do_cloud() -> None:
    token = _load_token()
    if not token:
        raise SystemExit("未找到 GITHUB_TOKEN（.env.local 或环境变量）")
    for attempt in range(1, 4):
        ref = _api(token, "GET", f"/repos/{OWNER}/{REPO}/git/ref/heads/main")
        head_sha = ref["object"]["sha"]
        commit = _api(token, "GET", f"/repos/{OWNER}/{REPO}/git/commits/{head_sha}")
        tree_sha = commit["tree"]["sha"]
        tree = _api(token, "GET", f"/repos/{OWNER}/{REPO}/git/trees/{tree_sha}?recursive=1")
        targets = []
        for item in tree.get("tree", []):
            p = item["path"]
            if (p.startswith("data/history/") and p.endswith(".jsonl")) or p == "data/csv/yagang_rain_forecast.csv":
                targets.append((p, item["sha"], item.get("size", 0)))
        print(f"[尝试 {attempt}] HEAD {head_sha[:10]} · 待检查 {len(targets)} 个文件")
        entries = []
        total = 0
        for path, sha, size in targets:
            blob = _api(token, "GET", f"/repos/{OWNER}/{REPO}/git/blobs/{sha}")
            raw = base64.b64decode(blob["content"])
            old_text = raw.decode("utf-8-sig" if path.endswith(".csv") else "utf-8")
            if path.endswith(".jsonl"):
                new_text, n = clean_jsonl_text(old_text)
            else:
                new_text, n = clean_csv_text(old_text.lstrip("\ufeff"))
            if n:
                new_blob = _api(token, "POST", f"/repos/{OWNER}/{REPO}/git/blobs", {
                    "content": base64.b64encode(new_text.encode("utf-8")).decode("ascii"),
                    "encoding": "base64",
                })
                entries.append({"path": path, "mode": "100644", "type": "blob",
                                "sha": new_blob["sha"]})
                total += n
                print(f"  {path}: 替换负值 {n} 处（{size} bytes → {len(new_text.encode('utf-8'))} bytes）")
            else:
                print(f"  {path}: 无负值")
        if not entries:
            print("历史存档中没有负值，无需提交。")
            return
        new_tree = _api(token, "POST", f"/repos/{OWNER}/{REPO}/git/trees", {
            "base_tree": tree_sha, "tree": entries})
        new_commit = _api(token, "POST", f"/repos/{OWNER}/{REPO}/git/commits", {
            "message": "data: 清洗历史雨量负值（-0.x → 0）", "tree": new_tree["sha"],
            "parents": [head_sha]})
        try:
            _api(token, "PATCH", f"/repos/{OWNER}/{REPO}/git/refs/heads/main", {
                "sha": new_commit["sha"], "force": False})
            print(f"✓ 已清洗并提交：替换负值共 {total} 处 · commit {new_commit['sha'][:12]}")
            return
        except Exception as exc:  # noqa: BLE001 - 并发提交冲突时重试
            print("  ref 更新失败（可能并发提交），重试：", str(exc)[:120])
    print("清洗提交未成功（3 次尝试后放弃）；可在 Actions 空闲时段重跑本脚本。")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--local", action="store_true", help="只清理本地 data/")
    args = parser.parse_args()
    if args.local:
        do_local()
    else:
        do_cloud()


if __name__ == "__main__":
    main()
