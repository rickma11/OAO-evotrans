#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sync_futgg_evolutions.py —— 从 fut.gg 抓取进化词条，增量录入 OAO 进化词典。

用途
    把 fut.gg 的进化英文名 / 中文名 / 进化 id 自动补进 evolutions1.json，
    免去手工逐条录入。已录入的条目一律不动，只补新增。

数据源（均为 fut.gg 公开资源，无需登录）
    1. 进化清单（静态 CDN）
       https://r2.fut.gg/{ver}/manifest.json
           → 取 active-evolutions / all-evolutions 的内容哈希
       https://r2.fut.gg/{ver}/{key}.v1.{hash}.json
           → 进化全量数据，每条含 id / eaId / name(英文名)
    2. 官方中文标签
       https://www.fut.gg/api/localization/{ver}/labels/zh-cn/
           → labels["evolution.{eaId}"] = [英文名, 中文名]

网络
    fut.gg 按出口 IP 拦截机房，直连常返回 403。本机走 Clash 代理 127.0.0.1:7890。
    脚本自动探测：先直连，遇 403 再走代理，成功后记住该通道。
    也可用环境变量 FUTGG_PROXY 强制指定。

用法
    python scripts/sync_futgg_evolutions.py --dry-run     # 只算增量，不写文件
    python scripts/sync_futgg_evolutions.py --apply       # 写入本地词典文件
    python scripts/sync_futgg_evolutions.py --apply --out D:\\path\\evolutions1.json
    python scripts/sync_futgg_evolutions.py --apply --dict D:\\path\\evolutions1.json

写入口径（重要）
    · 已录入的条目（英文名命中，或 futgg_id 命中）—— 一律不动。
      不改 CN、不补 futgg_id、不碰 source / timestamp。
    · 未录入的条目 —— 追加新条目：
        name     = fut.gg 英文名
        CN       = fut.gg 官方中文；无中文则留空（插件端自动回退显示英文名）
        futgg_id = fut.gg 进化 id
        source   = "fut.gg"
    · 已有条目绝不覆盖已有译文。

退出码
    0 = 成功（含「无需新增」的情况）
    1 = 抓取失败或参数错误（词典文件保持原样，不会有半写入）
"""

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

VER_DEFAULT = 27
DEFAULT_PROXY = "http://127.0.0.1:7890"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

GITEE_DICT_URL = ("https://gitee.com/rickma11/OAO-evotrans/raw/master/"
                   "evolutions1.json")


# ---------------------------------------------------------------- 网络

class Fetcher:
    """带代理自动探测 + 退避重试的 HTTP 抓取器。"""

    def __init__(self, ver=VER_DEFAULT, proxy=None, verbose=True):
        self.ver = ver
        self.verbose = verbose
        # 代理优先级：显式 --proxy > FUTGG_PROXY > 环境自动判断。
        #
        # 关键约束：
        #  · 不读 HTTP_PROXY / HTTPS_PROXY —— WorkBuddy 会注入失效端口(3871)，
        #    走它必然失败；fut.gg 本机固定走 Clash 127.0.0.1:7890。
        #  · CI（GitHub runner）是 AWS 机房 IP，fut.gg 对其放行，走代理反而失败，
        #    故检测到 CI=true 时默认直连（与 fetch-fc27 的每日抓取同口径）。
        if proxy is not None:
            self.proxy = proxy
        else:
            env_proxy = os.environ.get("FUTGG_PROXY", "").strip()
            if env_proxy:
                self.proxy = env_proxy
            elif os.environ.get("CI", "").lower() in ("1", "true", "yes"):
                self.proxy = None          # CI 直连
            else:
                self.proxy = DEFAULT_PROXY  # 本机走 Clash
        self._tried_proxy = False
        self._direct_ok = False

    def _log(self, msg):
        if self.verbose:
            print(msg, flush=True)

    def _opener(self, use_proxy):
        if use_proxy and self.proxy:
            handler = urllib.request.ProxyHandler({"http": self.proxy,
                                                   "https": self.proxy})
        else:
            handler = urllib.request.ProxyHandler({})  # 明确不走环境代理
        return urllib.request.build_opener(handler)

    def get_bytes(self, url, tries=3):
        """抓取 URL，403 时自动切换代理通道并重试。"""
        last_err = None
        # 通道顺序：已验证的通道优先
        order = []
        if self._direct_ok:
            order.append(False)
        if self.proxy and not self._tried_proxy:
            order.append(True)
        if not order:
            order = [False]
            if self.proxy:
                order.append(True)

        for use_proxy in order:
            for attempt in range(tries):
                try:
                    req = urllib.request.Request(url, headers={
                        "User-Agent": UA,
                        "Accept": "application/json",
                        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                    })
                    with self._opener(use_proxy).open(req, timeout=60) as resp:
                        data = resp.read()
                    if not use_proxy:
                        self._direct_ok = True
                    else:
                        self._tried_proxy = True
                    return data
                except urllib.error.HTTPError as e:
                    last_err = "HTTP %s" % e.code
                    if e.code == 403:
                        # 换通道，不再在同通道重试
                        break
                    time.sleep(1.5 * (attempt + 1))
                except Exception as e:  # 网络抖动、超时
                    last_err = str(e)
                    time.sleep(1.5 * (attempt + 1))
        raise RuntimeError("抓取失败 %s: %s" % (url, last_err))

    def get_json(self, url):
        raw = self.get_bytes(url)
        try:
            return json.loads(raw.decode("utf-8-sig"))
        except Exception as e:
            raise RuntimeError("JSON 解析失败 %s: %s" % (url, e))

    # -- 具体数据源 ------------------------------------------------

    def fetch_manifest(self):
        url = "https://r2.fut.gg/%d/manifest.json" % self.ver
        self._log("  · 拉取 manifest ...")
        return self.get_json(url)

    def fetch_evolution_set(self, manifest, key):
        """按 manifest 里的哈希取进化数据集。"""
        h = manifest.get(key) or ""
        if not h:
            return []
        url = "https://r2.fut.gg/%d/%s.v1.%s.json" % (self.ver, key, h)
        self._log("  · 拉取 %s ..." % key)
        data = self.get_json(url)
        return data if isinstance(data, list) else []

    def fetch_labels(self):
        url = ("https://www.fut.gg/api/localization/%d/labels/zh-cn/"
               % self.ver)
        self._log("  · 拉取官方中文标签 ...")
        data = self.get_json(url)
        labels = data.get("labels", {}) if isinstance(data, dict) else {}
        return labels


# ---------------------------------------------------------------- 词典处理

def norm_name(s):
    """英文名归一化：压空白 + 小写，用于跨源匹配。"""
    return " ".join(str(s).split()).lower()


def load_dict(path):
    with open(path, "rb") as f:
        raw = f.read().decode("utf-8-sig")
    return json.loads(raw)


def dump_dict(path, data):
    """写回词典：保持 UTF-8 无 BOM、2 空格缩进、末尾换行。"""
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    with open(path, "wb") as f:
        f.write(text.encode("utf-8"))


def build_entries(fetcher):
    """抓取并组装 (新增条目列表, 统计信息)。"""
    print("[1/3] 抓取 fut.gg 数据")
    manifest = fetcher.fetch_manifest()
    evolutions = fetcher.fetch_evolution_set(manifest, "all-evolutions")
    if not evolutions:
        raise RuntimeError("all-evolutions 数据为空，终止（不写词典）")
    labels = fetcher.fetch_labels()
    print("      进化 %d 条 / 标签 %d 条" % (len(evolutions), len(labels)))

    # evolution.{eaId} -> [英文名, 中文名]
    zh_map = {}
    for k, v in labels.items():
        if not k.startswith("evolution."):
            continue
        if isinstance(v, (list, tuple)) and len(v) >= 2:
            zh_map[k.split(".", 1)[1]] = str(v[1]).strip()

    # 英文名 -> 进化 id（用于反查）
    name_to_id = {}
    for e in evolutions:
        if e.get("name"):
            name_to_id.setdefault(norm_name(e["name"]), e.get("id"))

    return evolutions, zh_map, name_to_id


def diff_dict(dict_data, evolutions, zh_map, name_to_id):
    """算出增量：已录入的跳过，未录入的生成新条目。"""
    have_names = set()
    have_ids = set()
    for it in dict_data:
        nm = it.get("name")
        if nm:
            have_names.add(norm_name(nm))
        fid = it.get("futgg_id")
        if fid not in (None, ""):
            have_ids.add(str(fid))

    new_entries = []
    skipped = 0
    for e in evolutions:
        eid = e.get("id")
        ename = (e.get("name") or "").strip()
        if not ename or eid is None:
            continue
        # 已录入判定：英文名命中 或 futgg_id 命中 → 一律不动
        if norm_name(ename) in have_names or str(eid) in have_ids:
            skipped += 1
            continue
        eaid = str(e.get("eaId") or "")
        zh = zh_map.get(eaid, "")
        new_entries.append({
            "name": ename,
            "CN": zh,
            "timestamp": int(time.time() * 1000),
            "source": "fut.gg",
            "futgg_id": str(eid),
        })
        have_names.add(norm_name(ename))
        have_ids.add(str(eid))

    # 按 id 排序，追加在尾部时顺序稳定
    new_entries.sort(key=lambda x: int(x["futgg_id"]))
    stats = {
        "total_online": len(evolutions),
        "dict_before": len(dict_data),
        "skipped": skipped,
        "added": len(new_entries),
        "added_with_zh": sum(1 for x in new_entries if x["CN"]),
        "added_blank_cn": sum(1 for x in new_entries if not x["CN"]),
    }
    return new_entries, stats


def apply_to_file(dict_path, new_entries):
    """把新增条目写入词典文件（先写临时文件再替换，避免半写入）。"""
    data = load_dict(dict_path)
    before = len(data)
    data.extend(new_entries)
    tmp = dict_path + ".tmp"
    dump_dict(tmp, data)
    os.replace(tmp, dict_path)
    return before, len(data)


# ---------------------------------------------------------------- 主流程

def main():
    ap = argparse.ArgumentParser(
        description="从 fut.gg 抓取进化词条，增量录入 OAO 进化词典")
    ap.add_argument("--ver", type=int, default=VER_DEFAULT, help="游戏版本，默认 27")
    ap.add_argument("--dict", dest="dict_path",
                    help="词典文件路径（默认从 Gitee 线上拉取）")
    ap.add_argument("--out", help="写入目标路径（默认与 --dict 相同）")
    ap.add_argument("--apply", action="store_true",
                    help="真正写入；不加则只做演算（等价 --dry-run）")
    ap.add_argument("--dry-run", action="store_true",
                    help="只演算不写入（默认行为，保留此参数仅为兼容习惯写法）")
    ap.add_argument("--proxy", help="强制指定代理，如 http://127.0.0.1:7890")
    ap.add_argument("--no-proxy", action="store_true", help="强制直连")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    proxy = None if args.no_proxy else args.proxy
    fetcher = Fetcher(ver=args.ver, proxy=proxy, verbose=not args.quiet)

    try:
        evolutions, zh_map, name_to_id = build_entries(fetcher)
    except Exception as e:
        print("[错误] %s" % e, file=sys.stderr)
        print("[错误] 抓取失败，词典文件未被改动。", file=sys.stderr)
        return 1

    # 取词典基准
    if args.dict_path:
        dict_path = args.dict_path
        if not os.path.isfile(dict_path):
            print("[错误] 词典文件不存在: %s" % dict_path, file=sys.stderr)
            return 1
        print("[2/3] 读取词典 %s" % dict_path)
        dict_data = load_dict(dict_path)
    else:
        print("[2/3] 从 Gitee 拉取线上词典")
        try:
            raw = fetcher.get_bytes(GITEE_DICT_URL)
            dict_data = json.loads(raw.decode("utf-8-sig"))
        except Exception as e:
            print("[错误] 拉取线上词典失败: %s" % e, file=sys.stderr)
            return 1
        dict_path = args.out or "evolutions1.json"

    new_entries, stats = diff_dict(dict_data, evolutions, zh_map, name_to_id)

    print()
    print("=" * 62)
    print("增量统计")
    print("=" * 62)
    print("  fut.gg 进化总数     : %d" % stats["total_online"])
    print("  词典原有条数       : %d" % stats["dict_before"])
    print("  已录入（跳过）     : %d" % stats["skipped"])
    print("  新增               : %d" % stats["added"])
    print("    ├ 有官方中文     : %d" % stats["added_with_zh"])
    print("    └ 无中文（留空） : %d" % stats["added_blank_cn"])
    print("=" * 62)

    if not new_entries:
        print("无需新增，词典保持不变。")
        return 0

    print()
    print("新增条目：")
    for x in new_entries:
        print("  [%s] %s" % (x["futgg_id"], x["name"]))
        print("        CN = %s" % (x["CN"] if x["CN"] else "(空，插件端显示英文名)"))

    if not args.apply:
        print()
        print("（dry-run，未写入任何文件。确认无误后加 --apply 执行）")
        return 0

    out_path = args.out or dict_path
    print()
    print("[3/3] 写入 %s" % out_path)
    try:
        before, after = apply_to_file(out_path, new_entries)
    except Exception as e:
        print("[错误] 写入失败: %s" % e, file=sys.stderr)
        return 1
    print("      条数 %d → %d" % (before, after))
    print("完成。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
