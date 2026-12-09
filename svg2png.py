# 原始版本感謝資工四張睿恩提供；本版改成直接讀取 InkTrace-Web 存在 GitHub 的手寫字
r"""
InkTrace-Web 手寫字（SVG）→ PNG（本機 Windows 版）

InkTrace 寫好的字存在：https://github.com/{帳號}/{倉庫}/tree/main/font_dataset/{稿紙}/工整
本程式會：
  1. 只取 font_dataset/{稿紙}/工整（硬筆）的 SVG，「潦草」（毛筆）不使用
  2. 只下載「千字文」稿紙；同一個字寫了好幾次（天.svg、天-2.svg）只取第一個
  3. 先把下載的 SVG 存到硬碟保留下來（預設在本檔旁邊的 svg\{學號}），
     檔名改成 Unicode 編碼：天.svg → U+5929.svg（InkTrace 原檔名像 ".svg 在 Windows 上存不了）
  4. 再從存好的 SVG 鋪上白底、轉成灰階 PNG（SVG 是透明背景，直接讀會變黑塊）
       訓練用 96×96（預設）；打包字型用 300×300（packing\pack_font.py 會自動呼叫本程式）
     PNG 檔名跟 SVG 對應：U+5929.svg → U+5929.png

環境：FontDiffuser-Finetune（需要 pymupdf，安裝方式見 README_本機流程.md）

用法（PowerShell）：
  # 公開倉庫，直接從 GitHub 下載
  python svg2png.py --user lctung --repo test --style 112598018

  # 私人倉庫：加 --private，執行後貼上 token（輸入時畫面不會顯示）
  python svg2png.py --user 帳號 --repo 倉庫 --style 學號 --private

  也可以直接改下面「設定」區的值，之後只要執行 python svg2png.py

轉好之後（預設 SVG 在本檔旁邊的 svg\{學號}，PNG 在 png\{學號}）：
  把 png\{學號} 整個資料夾複製到 fontdiffuser-finetune\split_train_test\ 底下，再
  cd split_train_test
  python local_split_data.py --folder_param {學號}
"""

import argparse
import base64
import io
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from getpass import getpass
from pathlib import Path

from PIL import Image

# ===== 設定（命令列參數會覆蓋這裡的值）=====
GITHUB_USERNAME = ""   # GitHub 帳號，例：lctung
REPO_NAME = ""         # 倉庫名稱，例：test
PAPER_NAME = "千字文"   # 固定下載「千字文」稿紙
STYLE_NAME = ""        # 輸出資料夾名稱，請填學號；空白就用 GitHub 帳號
OUTPUT_SIZE = 96       # FontDiffuser 訓練用 96×96
# ==========================================

HANDWRITING = "工整"   # 只用「工整」（硬筆），「潦草」（毛筆）不使用
TRAIN_SIZE = 96

SUFFIX_RE = re.compile(r"^(.+)-(\d+)$")              # 天-2 → 第 2 次出現的「天」
UNICODE_RE = re.compile(r"^U\+([0-9A-Fa-f]{1,6})$")  # U+2E → 「.」（InkTrace 對 / \ % ? # . 的寫法）
BAD_STYLE_RE = re.compile(r'[+./\\\s<>:"|?*]')       # FontDiffuser 用 + 分隔風格與字，Windows 資料夾也不能有 <>:"|?*


# ---------- 檔名 → 字 ----------

def decode_base(base):
    m = UNICODE_RE.match(base)
    if m:
        return chr(int(m.group(1), 16))
    if len(base) == 1:
        return base
    return None


def decode_stem(stem):
    """InkTrace 檔名（不含 .svg）→ (字, 第幾次出現)；無法辨識時回傳 (None, None)"""
    char = decode_base(stem)
    if char is not None:
        return char, 1
    m = SUFFIX_RE.match(stem)
    if m:
        char = decode_base(m.group(1))
        if char is not None:
            return char, int(m.group(2))
    return None, None


def pick_first(svgs):
    """svgs: [(稿紙, 檔名, SVG 內容)]，稿紙照填寫的順序；每個字只留第一次出現的那張
    回傳 ({字: (標籤, SVG 內容)}, 捨棄的標籤, 無法辨識的標籤)，標籤 = 稿紙/檔名"""
    order = {}
    for paper, _, _ in svgs:
        order.setdefault(paper, len(order))
    chosen, dropped, unknown = {}, [], []
    for paper, name, data in sorted(svgs, key=lambda s: (order[s[0]], s[1])):
        label = f"{paper}/{name}"
        char, occurrence = decode_stem(Path(name).stem)
        if char is None:
            unknown.append(label)
        elif char not in chosen or (order[paper], occurrence) < chosen[char][0]:
            if char in chosen:
                dropped.append(chosen[char][1])
            chosen[char] = ((order[paper], occurrence), label, data)
        else:
            dropped.append(label)
    return {c: (label, data) for c, (_, label, data) in chosen.items()}, sorted(dropped), unknown


# ---------- 來源一：GitHub ----------

def git_env(token):
    # 不跳出帳號密碼視窗；token 用環境變數帶給 git，不會出現在命令列，也不會存進任何設定檔
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update(GIT_CONFIG_COUNT="1",
                   GIT_CONFIG_KEY_0="http.extraHeader",
                   GIT_CONFIG_VALUE_0=f"Authorization: Basic {basic}")
    return env


def run_git(args, env, cwd=None, stdin=None, check=True):
    try:
        result = subprocess.run(["git", "-c", "core.quotepath=false"] + args, cwd=cwd, env=env,
                                input=stdin, capture_output=True)
    except FileNotFoundError:
        raise SystemExit("找不到 git：請先安裝 Git for Windows（https://git-scm.com/download/win），\n"
                         "本程式只支援從 GitHub 下載")
    if check and result.returncode != 0:
        message = result.stderr.decode("utf-8", "replace").strip()
        raise SystemExit(f"git {args[0]} 失敗：\n{message}\n"
                         "請確認帳號、倉庫名稱是否正確；私人倉庫請加 --private 並輸入 token")
    return result.stdout


def remove_tree(path):
    def force(func, p, _):  # git 的 pack 檔是唯讀，Windows 上要先取消唯讀才能刪
        os.chmod(p, stat.S_IWRITE)
        func(p)
    shutil.rmtree(path, onerror=force)


def choose_papers(papers, existing, with_handwriting):
    """只選取千字文稿紙，並檢查其「工整」資料夾是否存在。"""
    missing = [p for p in papers if p not in existing]
    if missing:
        raise SystemExit(f"找不到稿紙：{'、'.join(missing)}\n"
                         f"這個倉庫裡的稿紙有：{'、'.join(existing) or '（沒有任何稿紙）'}")
    for p in papers:
        if p not in with_handwriting:
            print(f"稿紙「{p}」沒有「{HANDWRITING}」資料夾，略過")
    papers = [p for p in papers if p in with_handwriting]
    if not papers:
        raise SystemExit(f"沒有任何稿紙有「{HANDWRITING}」資料夾")
    return papers


def download_from_github(user, repo, papers, token):
    """只下載 font_dataset/{稿紙}/工整 的 SVG，回傳 [(稿紙, 檔名, SVG 內容)]

    不把倉庫 checkout 到硬碟：InkTrace 會存 ".svg、*.svg 這類 Windows 不允許的檔名，
    只要倉庫裡有一個，git 在 Windows 上就整個 checkout 失敗；所以直接從 git 讀出檔案內容。
    """
    env = git_env(token)
    tmp = tempfile.mkdtemp(prefix="inktrace_")
    work = os.path.join(tmp, "repo")
    try:
        print(f"下載中：https://github.com/{user}/{repo}（只抓 font_dataset/{{稿紙}}/{HANDWRITING}）")
        run_git(["clone", "--quiet", "--depth", "1", "--filter=blob:none", "--no-checkout",
                 f"https://github.com/{user}/{repo}.git", work], env)

        listing = run_git(["ls-tree", "-r", "-z", "HEAD", "--", "font_dataset/"], env, cwd=work)
        files = []  # [(路徑的各段, blob id)]
        for record in listing.split(b"\0"):
            if record:
                meta, path = record.split(b"\t", 1)
                if meta.split()[1] == b"blob":
                    files.append((path.decode("utf-8", "replace").split("/"), meta.split()[2].decode()))

        existing = sorted({parts[1] for parts, _ in files if len(parts) >= 3})
        with_handwriting = {parts[1] for parts, _ in files if len(parts) == 4 and parts[2] == HANDWRITING}
        papers = choose_papers(papers, existing, with_handwriting)

        wanted = [(paper, parts[3], oid) for paper in papers for parts, oid in files
                  if len(parts) == 4 and parts[1] == paper and parts[2] == HANDWRITING
                  and parts[3].lower().endswith(".svg")]
        oids = "".join(f"{oid}\n" for _, _, oid in wanted).encode()
        # 一次把需要的檔案抓下來（不然下一步會一個檔案連一次 GitHub）；失敗也沒關係，下一步會自己補抓
        run_git(["-c", "fetch.negotiationAlgorithm=noop", "fetch", "--quiet", "--no-tags",
                 "--no-write-fetch-head", "--recurse-submodules=no", "--filter=blob:none",
                 "--stdin", "origin"], env, cwd=work, stdin=oids, check=False)
        output = run_git(["cat-file", "--batch"], env, cwd=work, stdin=oids)
    finally:
        remove_tree(tmp)

    svgs, pos = [], 0
    for paper, name, oid in wanted:  # 格式：<oid> blob <大小>\n<內容>\n
        end = output.index(b"\n", pos)
        header = output[pos:end].split()
        pos = end + 1
        if len(header) < 3:
            raise SystemExit(f"讀取 {paper}/{name} 失敗：{header}")
        size = int(header[2])
        svgs.append((paper, name, output[pos:pos + size]))
        pos += size + 1
    for paper in papers:
        print(f"  {paper}/{HANDWRITING}：{sum(1 for s in svgs if s[0] == paper)} 個 SVG")
    return svgs


# ---------- SVG → PNG ----------

def load_renderer():
    """使用 PyMuPDF，回傳 (套件名稱, render(SVG 內容, 大小) → PIL 圖片)"""
    try:
        try:
            import pymupdf
        except ImportError:
            import fitz as pymupdf  # PyMuPDF 1.24.3 以前的名稱
        pymupdf.open  # 確認不是同名的其他套件
    except (ImportError, AttributeError):
        raise SystemExit("沒有安裝 PyMuPDF，請先執行：pip install pymupdf")

    def render(data, size):
        with pymupdf.open(stream=data, filetype="svg") as doc:
            page = doc[0]
            matrix = pymupdf.Matrix(size / page.rect.width, size / page.rect.height)
            pix = page.get_pixmap(matrix=matrix, colorspace=pymupdf.csGRAY, alpha=False)
            return Image.open(io.BytesIO(pix.tobytes("png")))
    return "PyMuPDF", render


def to_white_gray(img, size):
    """白底灰階、size×size（透明的地方鋪白，不會變黑塊）"""
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        background = Image.new("RGBA", img.size, "white")
        background.alpha_composite(img)
        img = background
    img = img.convert("L")
    if img.size != (size, size):
        img = img.resize((size, size), Image.LANCZOS)
    return img


# ---------- 主程式 ----------

def main():
    for stream in (sys.stdout, sys.stderr):  # Windows 終端機是 cp950，印不出「髪」這類字時不要整個當掉
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace", line_buffering=True)

    parser = argparse.ArgumentParser(description="從 GitHub 下載千字文稿紙並轉成 PNG")
    parser.add_argument("--user", default=GITHUB_USERNAME, help="GitHub 帳號，例：lctung")
    parser.add_argument("--repo", default=REPO_NAME, help="倉庫名稱，例：test")
    parser.add_argument("--style", default=STYLE_NAME, help="輸出資料夾名稱，請填學號（空白就用 GitHub 帳號）")
    parser.add_argument("--private", action="store_true",
                        help="私人倉庫：執行後輸入 GitHub token（也可以先設定環境變數 GITHUB_TOKEN）")
    parser.add_argument("--svg_dir", default="", help="下載的 SVG 存放資料夾（預設：本檔旁邊的 svg\\{style}）")
    parser.add_argument("--out_dir", default="", help="PNG 輸出資料夾（預設：本檔旁邊的 png\\{style}）")
    parser.add_argument("--size", type=int, default=OUTPUT_SIZE, help="輸出大小（預設 96 訓練用；打包字型用 300）")
    args = parser.parse_args()

    user, repo = args.user.strip(), args.repo.strip()
    papers = [PAPER_NAME]
    style = args.style.strip() or user
    if not (user and repo):
        parser.error("請填 --user 和 --repo（從 GitHub 下載）")
    if not style:
        parser.error("請用 --style 填學號（輸出資料夾名稱）")
    if BAD_STYLE_RE.search(style):
        parser.error('--style 不能包含 + . / \\ 空白 或 <>:"|?*，建議直接填學號')
    renderer_name, render = load_renderer()  # 先確認能轉檔，再花時間下載

    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if args.private and not token:
        token = getpass("請貼上 GitHub token（需要該倉庫 Contents 讀取權限，輸入時不會顯示）：").strip()
    svgs = download_from_github(user, repo, papers, token or None)
    print(f"共 {len(svgs)} 個 SVG")

    chosen, dropped, unknown = pick_first(svgs)
    if dropped:
        print(f"重複的字只取第一個，捨棄 {len(dropped)} 個：{'、'.join(dropped)}")
    if unknown:
        print(f"無法辨識檔名，略過 {len(unknown)} 個：{'、'.join(unknown)}")

    here = Path(__file__).resolve().parent
    svg_dir = Path(args.svg_dir) if args.svg_dir else here / "svg" / style
    out_dir = Path(args.out_dir) if args.out_dir else here / "png" / style
    if svg_dir.resolve() == out_dir.resolve():
        parser.error("--svg_dir 和 --out_dir 不能是同一個資料夾")

    # 把 SVG 存起來保留
    svg_dir.mkdir(parents=True, exist_ok=True)
    old = list(svg_dir.glob("U+*.svg"))
    for f in old:
        f.unlink()
    if old:
        print(f"已清除 SVG 資料夾裡上一次的 {len(old)} 個 SVG")
    saved = []  # [(原本的 稿紙/檔名, 存好的 SVG 路徑)]
    for char, (label, data) in sorted(chosen.items()):
        path = svg_dir / f"U+{ord(char):04X}.svg"
        path.write_bytes(data)
        saved.append((label, path))
    print(f"已保留 {len(saved)} 個 SVG：{svg_dir}")

    # 從存好的 SVG 轉成 PNG
    out_dir.mkdir(parents=True, exist_ok=True)
    old = list(out_dir.glob("U+*.png"))
    for f in old:  # 只清掉上一次轉出來的 U+XXXX.png，資料夾裡其他檔案不動
        f.unlink()
    if old:
        print(f"已清除輸出資料夾裡上一次的 {len(old)} 張 PNG")

    print(f"轉檔中（{renderer_name}，{args.size}×{args.size} 白底）")
    failed = []
    for i, (label, svg_path) in enumerate(saved, 1):
        try:
            png = to_white_gray(render(svg_path.read_bytes(), args.size), args.size)
            png.save(out_dir / f"{svg_path.stem}.png")
        except Exception as e:  # 單一檔案壞掉不影響其他字
            failed.append(f"{svg_path.name}（原檔 {label}；{e}）")
        if i % 200 == 0 or i == len(saved):
            print(f"  已轉檔 {i}/{len(saved)}")

    print("\n轉檔結果")
    print(f"  SVG 檔案：{len(svgs)}")
    print(f"  不重複的字：{len(chosen)}")
    print(f"  成功轉成 {args.size}x{args.size} PNG：{len(chosen) - len(failed)}")
    print(f"  失敗：{len(failed)}")
    for item in failed:
        print("   -", item)
    print(f"  SVG 保留在：{svg_dir}")
    print(f"  PNG 輸出資料夾：{out_dir}")
    if args.size == TRAIN_SIZE:
        print("\n下一步：把這個資料夾整個複製到 fontdiffuser-finetune\\split_train_test\\ 底下，再執行")
        print("  cd split_train_test")
        print(f"  python local_split_data.py --folder_param {out_dir.name}")


if __name__ == "__main__":
    main()
