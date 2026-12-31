#!/usr/bin/env python3
"""Dungeon Slasher Skin Tool. Unofficial; changes only your local game files."""
import gc, hashlib, json, os, queue, re, shutil, struct, subprocess, sys, threading, zipfile, zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKINS = HERE / "skins"
INDEX = SKINS / ".index.json"
GROUPS = ["characters", "monsters", "pets", "lobbyskins", "skills", "objectpools",
          "sprite", "ui", "popups", "other"]
LABELS = {"objectpools": "effects / objects", "sprite": "sprites / icons", "other": "other (slow)"}


def data_dir(game):
    return Path(game) / "dungeonslasher_Data"


def sha(path):
    return hashlib.sha1(Path(path).read_bytes()).hexdigest()


def read_json(path):
    return json.loads(path.read_text()) if path.exists() else {}


def bundles(game):
    d = data_dir(game)
    yield "other", d / "data.unity3d"
    for p in sorted((d / "StreamingAssets/aa/StandaloneWindows64").glob("*.bundle")):
        group = p.name.split("_")[0]
        yield group if group in GROUPS else "other", p


def pixel_hash(img):
    return hashlib.sha1(str(img.size).encode() + img.tobytes()).hexdigest()


def changed_pngs(index):
    from PIL import Image
    for rel, info in index.items():
        f = SKINS / rel
        if f.exists():
            img = Image.open(f).convert("RGBA")
            if pixel_hash(img) != info["hash"]:
                yield rel, info, img


# ---------- jobs (run in a separate process) ----------
def export(game, groups):
    import UnityPy
    index = read_json(INDEX)
    state = read_json(Path(game) / "_skin_backup/state.json")
    files = [(g, p) for g, p in bundles(game) if g in groups]
    for n, (group, path) in enumerate(files, 1):
        print(f"[{n}/{len(files)}] {path.name[:50]}", flush=True)
        rel_game = path.relative_to(game).as_posix()
        backup = Path(game) / "_skin_backup" / rel_game
        source = backup if rel_game in state and sha(path) == state[rel_game] else path
        stem = re.sub(r"_[0-9a-f]{32}\.bundle$|\.unity3d$", "", path.name)
        for obj in UnityPy.load(str(source)).objects:
            if obj.type.name != "Texture2D":
                continue
            try:
                tex = obj.read()
                img = tex.image.convert("RGBA")
            except Exception:
                continue  # empty runtime textures
            name = re.sub(r"[^\w\-]", "_", tex.m_Name)[:60]
            rel = f"{group}/{stem[:60]}/{name}__{obj.path_id}.png"
            out = SKINS / rel
            if not out.exists():  # never overwrite edits
                out.parent.mkdir(parents=True, exist_ok=True)
                img.save(out)
                index[rel] = {"file": rel_game, "id": obj.path_id, "hash": pixel_hash(img)}
        INDEX.parent.mkdir(exist_ok=True)
        INDEX.write_text(json.dumps(index))


def restore(game):
    root = Path(game) / "_skin_backup"
    state = read_json(root / "state.json")
    for rel, written in state.items():
        target = Path(game) / rel
        # if the game was updated since, leave the new file alone
        if target.exists() and sha(target) == written:
            shutil.copy2(root / rel, target)
    shutil.rmtree(root, ignore_errors=True)
    print(f"Restored {len(state)} file(s).")


def write_modded(game, rel, data):
    root = Path(game) / "_skin_backup"
    state = read_json(root / "state.json")
    target, backup = Path(game) / rel, root / rel
    backup.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(target, backup)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_bytes(data)
    state[rel] = hashlib.sha1(data).hexdigest()
    (root / "state.json").write_text(json.dumps(state))
    os.replace(tmp, target)


def bundle_crc(env):
    crc = 0
    for f in env.file.files.values():
        crc = zlib.crc32(bytes(getattr(f, "reader", f).bytes), crc)
    return struct.pack("<I", crc)


def apply(game):
    import UnityPy
    restore(game)  # always start from clean files
    todo = {}
    for rel, info, img in changed_pngs(read_json(INDEX)):
        todo.setdefault(info["file"], {})[info["id"]] = (rel, img)
    if not todo:
        return print("No edited PNGs found.")
    cat_rel = (data_dir(game) / "StreamingAssets/aa/catalog.bin").relative_to(game).as_posix()
    catalog = bytearray((Path(game) / cat_rel).read_bytes())
    patched = False
    for rel_game, edits in todo.items():
        path = Path(game) / rel_game
        if not path.exists():
            print(f"SKIPPED, game was updated (export again): {path.name}")
            continue
        env = UnityPy.load(str(path))
        crc = bundle_crc(env) if path.suffix == ".bundle" else None
        done = 0
        for obj in env.objects:
            if obj.path_id in edits and obj.type.name == "Texture2D":
                rel, img = edits[obj.path_id]
                tex = obj.read()
                if img.size != (tex.m_Width, tex.m_Height):
                    print(f"SKIPPED, size changed: {rel}")
                    continue
                tex.set_image(img, target_format=4)  # RGBA32, lossless pixels
                tex.save()
                done += 1
        if not done:
            continue
        if crc:
            if catalog.count(crc) == 1:
                i = catalog.find(crc)
                catalog[i:i + 4] = bytes(4)  # 0 = skip checksum for this bundle
                patched = True
            else:
                print(f"WARNING: checksum not found for {path.name}")
        write_modded(game, rel_game, env.file.save(packer="lz4"))
        print(f"{done} texture(s) -> {path.name[:50]}", flush=True)
    if patched:
        write_modded(game, cat_rel, bytes(catalog))
    print("Done. Start the game.")


def save_pack(dest):
    index = read_json(INDEX)
    chosen = {rel: info for rel, info, _ in changed_pngs(index)}
    with zipfile.ZipFile(dest, "w") as z:
        for rel in chosen:
            z.write(SKINS / rel, rel)
        z.writestr("pack.json", json.dumps(chosen))
    print(f"Saved {len(chosen)} edited PNG(s) to {dest}")


def load_pack(src):
    index = read_json(INDEX)
    with zipfile.ZipFile(src) as z:
        for rel, info in json.loads(z.read("pack.json")).items():
            out = (SKINS / rel).resolve()
            if out.suffix != ".png" or SKINS.resolve() not in out.parents:
                continue  # block unsafe paths
            if not re.fullmatch(r"dungeonslasher_Data/(data\.unity3d|StreamingAssets/aa/\w+/[^/\\]+\.bundle)",
                                str(info["file"])):
                continue
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(z.read(rel))
            index[rel] = info
    INDEX.parent.mkdir(exist_ok=True)
    INDEX.write_text(json.dumps(index))
    print("Pack loaded. Press Apply.")


JOBS = {"export": export, "apply": apply, "restore": restore, "save": save_pack, "load": load_pack}


NOTICE = """PLEASE READ BEFORE USING THIS TOOL

NO PIRACY, NO STEALING
- Never emulate, copy or recreate PAID SKINS or other paid content. Do not move paid artwork onto free characters, pets or items, and do not share packs that do. Paid skins are how the developer earns money from the game.
- Do not share the game's files or exported art. They belong to 96Percent and their rights holders.
- Do not use other people's artwork or skin packs without their permission.
- Do not sell skin packs made from the game's art.

OTHER IMPORTANT NOTICES
- Unofficial tool, not made or endorsed by 96Percent or the publisher.
- Modding may break the game's terms of use. You use this at your own risk, including any account or save problems.
- Skins are visual only and only you see them. Do not use this to cheat.
- Close the game before Apply or Restore.
- Only load skin packs from people you trust.
"""

HELP = """QUICK TUTORIAL
1. Check the game folder, or press Browse.
2. Tick the categories you want and press Export.
3. Press Open skins folder and edit the PNGs in an image editor such as GIMP, LibreSprite or Aseprite. Keep the same image size.
4. Press Apply my skins, then start the game.

FEATURES
Export: copies game images to the skins folder. Never overwrites PNGs you already have.
Apply my skins: writes only edited PNGs into the game.
Restore original game: puts the backed up files back.
Save / Load skin pack: share or import your edited PNGs as a ZIP.

GOOD TO KNOW
- Characters, skins, weapons and their animation sheets are not sorted into separate folders. Browse by file name and thumbnail.
- One animation can use several images or regions. Edit every one you want changed.
- Keep frames in their original position.
- After a game update, rename the old skins folder and export again.
- To undo one image, delete its PNG, export that category again, then Apply.
"""


# ---------- window ----------
def find_game():
    home = Path.home()
    roots = [home / ".local/share/Steam", home / ".steam/steam",
             home / ".var/app/com.valvesoftware.Steam/.local/share/Steam",
             Path("C:/Program Files (x86)/Steam")]
    for root in list(roots):
        vdf = root / "steamapps/libraryfolders.vdf"
        if vdf.exists():
            text = vdf.read_text(errors="ignore")
            roots += [Path(p.replace("\\\\", "/")) for p in re.findall(r'"path"\s+"([^"]+)"', text)]
    for root in roots:
        game = root / "steamapps/common/DUNGEON SLASHER"
        if data_dir(game).is_dir():
            return str(game)
    return ""


def gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
    win = tk.Tk()
    win.title("Dungeon Slasher Skin Tool")
    game = tk.StringVar(value=find_game())
    lines, buttons = queue.Queue(), []
    def page(title, text, must_agree=False):
        top = tk.Toplevel(win)
        top.title(title)

        def agree():
            (HERE / ".agreed").touch()
            top.destroy()
            win.deiconify()

        bar = ttk.Frame(top, padding=8)
        bar.pack(side="bottom", fill="x")
        if must_agree:
            ttk.Button(bar, text="I understand and agree", command=agree).pack(side="right")
            ttk.Button(bar, text="Quit", command=win.destroy).pack(side="left")
            top.protocol("WM_DELETE_WINDOW", win.destroy)
        else:
            ttk.Button(bar, text="Close", command=top.destroy).pack(side="right")
        body = tk.Text(top, width=72, height=26, wrap="word", padx=10, pady=10)
        body.insert("1.0", text)
        body.config(state="disabled")
        body.pack(fill="both", expand=True)

    frame = ttk.Frame(win, padding=12)
    frame.pack(fill="both", expand=True)

    def row(title):
        box = ttk.LabelFrame(frame, text=title, padding=8)
        box.pack(fill="x", pady=4)
        return box

    def button(box, text, command):
        b = ttk.Button(box, text=text, command=command)
        b.pack(side="left", padx=4)
        buttons.append(b)

    def run(job, *args):
        if job in ("export", "apply", "restore") and not data_dir(game.get()).is_dir():
            return messagebox.showerror("Game not found", "Choose the DUNGEON SLASHER folder first.")
        for b in buttons:
            b.state(["disabled"])

        def work():
            p = subprocess.Popen([sys.executable, "-u", __file__, "--job", job, json.dumps(args)],
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            for line in p.stdout:
                lines.put(line)
            lines.put("Finished.\n" if p.wait() == 0 else "FAILED, see messages above.\n")
            lines.put(None)
        threading.Thread(target=work, daemon=True).start()

    def browse():
        d = filedialog.askdirectory(title="DUNGEON SLASHER folder")
        if d:
            game.set(d)

    def open_skins():
        SKINS.mkdir(exist_ok=True)
        if os.name == "nt":
            os.startfile(SKINS)
        else:
            subprocess.Popen(["xdg-open", str(SKINS)])

    def pack(job):
        ask = filedialog.asksaveasfilename if job == "save" else filedialog.askopenfilename
        f = ask(defaultextension=".zip", filetypes=[("Skin pack", "*.zip")])
        if f:
            run(job, f)

    box = row("1. Game folder")
    ttk.Entry(box, textvariable=game, width=60).pack(side="left", fill="x", expand=True)
    button(box, "Browse…", browse)

    box = row("2. Get the images (close the game first)")
    picks = {g: tk.BooleanVar(value=g == "characters") for g in GROUPS}
    grid = ttk.Frame(box)
    grid.pack(fill="x")
    for i, g in enumerate(GROUPS):
        ttk.Checkbutton(grid, text=LABELS.get(g, g), variable=picks[g]).grid(
            row=i // 5, column=i % 5, sticky="w", padx=6)
    button(box, "Export", lambda: run("export", game.get(), [g for g in GROUPS if picks[g].get()]))

    box = row("3. Edit the PNGs in your own image editor (keep the same size)")
    button(box, "Open skins folder", open_skins)

    box = row("4. Play")
    button(box, "Apply my skins", lambda: run("apply", game.get()))
    button(box, "Restore original game", lambda: run("restore", game.get()))

    box = row("Share")
    button(box, "Save skin pack…", lambda: pack("save"))
    button(box, "Load skin pack…", lambda: pack("load"))

    box = row("Info")
    button(box, "Tutorial / features", lambda: page("Tutorial and features", HELP))
    button(box, "Notices", lambda: page("Notices", NOTICE))

    log = tk.Text(frame, height=10, state="disabled", wrap="word")
    log.pack(fill="both", expand=True, pady=(6, 0))

    def poll():
        while not lines.empty():
            line = lines.get()
            if line is None:
                for b in buttons:
                    b.state(["!disabled"])
                continue
            log.config(state="normal")
            log.insert("end", line)
            log.see("end")
            log.config(state="disabled")
        win.after(100, poll)
    poll()
    if not (HERE / ".agreed").exists():
        win.withdraw()
        page("Before you start", NOTICE, must_agree=True)
    win.mainloop()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--job"]:
        gc.disable()  # UnityPy 1.26 can segfault during garbage collection
        JOBS[sys.argv[2]](*json.loads(sys.argv[3]))
        sys.stdout.flush()
        os._exit(0)
    gui()
