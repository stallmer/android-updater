"""Tkinter front end: watchlist table, check, and update."""
import json
import queue
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import font as tkfont, messagebox, simpledialog, ttk

from . import repo, updater, watchlist
from .cli import _installed_after, _plan
from .paths import GUI_FILE
from .state import State

MAC = sys.platform == "darwin"
# Screen space the OS reserves (menu bar + Dock on macOS), so a saved size never opens off-screen.
SCREEN_MARGIN = (0, 120) if MAC else (0, 0)

ABIS = ["arm64-v8a", "armeabi-v7a", "x86_64", "x86"]

# Adwaita-flavoured palettes
LIGHT = dict(bg="#f6f5f4", fg="#2e3436", card="#ffffff", alt="#f6f5f4", line="#d5d0cc", muted="#77767b",
             accent="#3584e4", accent_hover="#1c71d8", on_accent="#ffffff", select="#d3e3f8",
             ok="#26a269", warn="#c64600", bad="#c01c28")
DARK = dict(bg="#242424", fg="#ebebeb", card="#303030", alt="#383838", line="#4a4a4a", muted="#9a9996",
            accent="#3584e4", accent_hover="#4a95ee", on_accent="#ffffff", select="#1c4a80",
            ok="#57e389", warn="#ffa348", bad="#ff7b63")


def _prefers_dark() -> bool:
    if MAC:  # the key only exists in dark mode, so a failing command means light
        cmd, key = ["defaults", "read", "-g", "AppleInterfaceStyle"], "Dark"
    else:
        cmd, key = ["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"], "dark"
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return key in out


def _saved_size(default: tuple[int, int] = (900, 560)) -> tuple[int, int]:
    try:
        w, h = json.loads(GUI_FILE.read_text())["size"]
        return int(w), int(h)
    except (OSError, ValueError, KeyError, TypeError):
        return default


def _source(cfg: watchlist.Config, package: str) -> str:
    if package in cfg.packages:
        return "F-Droid"
    return "direct" if any(a.package == package for a in cfg.direct) else "GitHub"


def _status(rel: repo.Release | None, code: int | None, pending: bool, checked: bool) -> tuple[str, str]:
    """Return (status text, row tag) for one watchlist entry.

    `rel` is the latest release (None if not found), `code` the last-known installed versionCode,
    `pending` whether the last phone check wants to install/update it, and `checked` whether a
    phone check has run at all.
    """
    if pending:
        return ("update available" if code else "not installed"), "update"
    if rel and code is not None and rel.version_code > code:
        return "newer than last seen", "update"
    if not rel:
        return "not found", "bad"
    if checked:
        return "up to date", "ok"
    return "", ""


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Android Updater")
        w, h = _saved_size()
        mw, mh = SCREEN_MARGIN
        self.geometry(f"{min(w, self.winfo_screenwidth() - mw)}x{min(h, self.winfo_screenheight() - mh)}")
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.events: queue.Queue = queue.Queue()
        self.busy = False
        self.checked = False  # a phone check has run, so statuses can say "up to date"
        self.pending: set[str] = set()  # packages the last phone check wants to install/update
        self.cands: list[updater.Candidate] = []
        self.colors = DARK if _prefers_dark() else LIGHT
        self._style()

        root = ttk.Frame(self, padding=(16, 12, 16, 12))
        root.pack(fill="both", expand=True)

        bar = ttk.Frame(root)
        bar.pack(fill="x", pady=(0, 10))
        self.toolbar = bar
        self.buttons = []
        for text, cmd, style in [("Refresh", self.refresh, "TButton"), ("Check phone", self.check_phone, "TButton"),
                                 ("Update", self.update_phone, "Accent.TButton"),
                                 ("Add app…", self.add_app, "TButton"), ("Remove", self.remove, "TButton")]:
            b = ttk.Button(bar, text=text, command=cmd, style=style)
            b.pack(side="left", padx=(0, 6))
            self.buttons.append(b)
        slot = ttk.Frame(bar, width=130, height=10)  # always reserves room, so the bar never gets squeezed out
        slot.pack(side="right")
        slot.pack_propagate(False)
        self.progress = ttk.Progressbar(slot, mode="indeterminate")  # shown only while busy

        table = ttk.Frame(root, style="Card.TFrame")
        table.pack(fill="both", expand=True)
        cols = ("package", "source", "latest", "phone", "status")
        self.tree = ttk.Treeview(table, columns=cols, show="headings", selectmode="extended", height=6)
        for col, text, width, stretch in zip(cols, ("Package", "Source", "Latest", "On phone", "Status"),
                                             (300, 80, 120, 100, 160), (True, False, False, False, False)):
            self.tree.heading(col, text=text, anchor="w")
            self.tree.column(col, width=width, anchor="w", stretch=stretch)
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        c = self.colors
        self.tree.tag_configure("odd", background=c["alt"])
        self.tree.tag_configure("update", foreground=c["warn"])
        self.tree.tag_configure("ok", foreground=c["ok"])
        self.tree.tag_configure("bad", foreground=c["bad"])

        self._fit_columns()
        self.log = tk.Text(root, height=8, state="disabled", wrap="word", relief="flat", borderwidth=0,
                           padx=10, pady=8, background=c["card"], foreground=c["fg"],
                           insertbackground=c["fg"], highlightthickness=1, highlightbackground=c["line"],
                           font=tkfont.nametofont("TkFixedFont"))
        self.log.pack(side="bottom", fill="x", pady=(10, 0), before=table)  # keep it visible when the table is tall
        self.after(100, self._poll)
        self.refresh()

    def _style(self):
        c = self.colors
        style = ttk.Style(self)
        base = tkfont.nametofont("TkDefaultFont")
        if not MAC:  # macOS keeps its system font sizes
            base.configure(size=max(base.cget("size"), 10) + 1)
            tkfont.nametofont("TkTextFont").configure(size=base.cget("size"))
            tkfont.nametofont("TkFixedFont").configure(size=base.cget("size") - 1)
        bold = self.bold = base.copy()
        bold.configure(weight="bold")
        if MAC:
            # Native aqua theme: it draws buttons, scrollbars and headings itself and follows light/dark mode,
            # so only the table's row height is customised.
            style.theme_use("aqua")
            style.configure("Treeview", rowheight=int(base.metrics("linespace") * 1.9))
            return
        self.configure(background=c["bg"])
        style.theme_use("clam")
        style.configure(".", background=c["bg"], foreground=c["fg"], bordercolor=c["line"],
                        lightcolor=c["bg"], darkcolor=c["bg"], troughcolor=c["bg"], focuscolor=c["bg"])
        style.configure("TFrame", background=c["bg"])
        style.configure("Card.TFrame", background=c["card"], borderwidth=1, relief="solid", bordercolor=c["line"])
        style.configure("TButton", padding=(14, 6), background=c["card"], bordercolor=c["line"], relief="flat")
        style.map("TButton", background=[("disabled", c["bg"]), ("active", c["alt"])],
                  foreground=[("disabled", c["muted"])])
        style.configure("Accent.TButton", background=c["accent"], foreground=c["on_accent"],
                        bordercolor=c["accent"], font=bold)
        style.map("Accent.TButton", background=[("disabled", c["line"]), ("active", c["accent_hover"])],
                  foreground=[("disabled", c["muted"])], bordercolor=[("disabled", c["line"])])
        style.configure("Treeview", background=c["card"], fieldbackground=c["card"], foreground=c["fg"],
                        rowheight=int(base.metrics("linespace") * 1.9), borderwidth=0)
        style.map("Treeview", background=[("selected", c["select"])], foreground=[("selected", c["fg"])])
        style.configure("Treeview.Heading", background=c["bg"], foreground=c["muted"], font=bold,
                        padding=(8, 6), relief="flat", borderwidth=0)
        style.map("Treeview.Heading", background=[("active", c["bg"])])
        style.configure("Vertical.TScrollbar", background=c["line"], arrowcolor=c["muted"], bordercolor=c["card"])
        style.configure("Horizontal.TProgressbar", background=c["accent"], troughcolor=c["line"],
                        bordercolor=c["line"], thickness=6)

    def _close(self):
        """Remember the window size for next time (not when maximized)."""
        if self.state() != "zoomed":
            try:
                GUI_FILE.parent.mkdir(parents=True, exist_ok=True)
                GUI_FILE.write_text(json.dumps({"size": [self.winfo_width(), self.winfo_height()]}))
            except OSError:
                pass
        self.destroy()

    def _fit_columns(self):
        """Size each column to its widest header/cell and grow the window so nothing is clipped."""
        body, head = tkfont.nametofont("TkDefaultFont"), self.bold
        total = 0
        for col in self.tree["columns"]:
            cells = (self.tree.set(i, col) for i in self.tree.get_children())
            width = max([head.measure(self.tree.heading(col, "text"))] + [body.measure(c) for c in cells]) + 32
            self.tree.column(col, width=width, minwidth=width)
            total += width
        total += 20 + 32 + 8  # scrollbar, window padding, borders
        total = max(total, self.toolbar.winfo_reqwidth() + 32 + 8)
        total = min(total, self.winfo_screenwidth() - 80)
        self.minsize(total, 360)
        self.update_idletasks()
        if total > self.winfo_width():
            self.geometry(f"{total}x{self.winfo_height()}")

    def say(self, msg: str, transient: bool = False):
        """Append a log line. A transient line (e.g. download progress) is replaced by the next one."""
        self.log.configure(state="normal")
        if "transient" in self.log.mark_names():
            self.log.delete("transient", "end-1c")
            self.log.mark_unset("transient")
        if transient:
            self.log.mark_set("transient", "end-1c")
            self.log.mark_gravity("transient", "left")
        self.log.insert("end", msg + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def run(self, work, done=None, partial=None):
        """Run `work` off the UI thread; `done(result)` runs back on it.

        `work` may take one argument, an `emit` function that delivers interim results to `partial`
        on the UI thread before `work` returns.
        """
        if self.busy:
            return
        self.busy = True
        self.progress.pack(fill="both", expand=True)
        self.progress.start(12)
        for b in self.buttons:
            b.state(["disabled"])

        def target():
            try:
                emit = lambda r: self.events.put((partial, r, None, False))
                self.events.put((done, work(emit) if partial else work(), None, True))
            except Exception as e:  # thread boundary: always report back, or the UI stays busy forever
                self.events.put((done, None, e, True))
        threading.Thread(target=target, daemon=True).start()

    def _poll(self):
        try:
            while True:
                done, result, err, final = self.events.get_nowait()
                if not final:  # interim result: show it, stay busy
                    try:
                        done(result)
                    except Exception as e:
                        self.say(f"error: {e}")
                    continue
                self.busy = False
                self.progress.stop()
                self.progress.pack_forget()
                for b in self.buttons:
                    b.state(["!disabled"])
                if err:
                    self.say(f"error: {err}")
                elif done:
                    try:
                        done(result)
                    except Exception as e:  # don't let a bad callback stop the polling loop
                        self.say(f"error: {e}")
        except queue.Empty:
            pass
        self.after(100, self._poll)

    def refresh(self):
        def releases(index, cfg):
            return {r.package: r for r in updater.latest_releases(index, cfg, 99, ABIS)}

        def work(emit):
            cfg, state = watchlist.load(), State.load()
            cached = repo.load_cached_index()
            # Show what we already know right away (F-Droid versions from the cached index, phone
            # versions from state) while the network fetch runs.
            if cached:
                emit((cfg, releases(cached, watchlist.Config(cfg.packages)), state))
            else:
                emit((cfg, {}, state))
            return cfg, releases(repo.load_index(), cfg), state

        def render(res, final):
            cfg, found, state = res
            self.tree.delete(*self.tree.get_children())
            for n, p in enumerate(cfg.all_packages()):
                rel, code = found.get(p), state.installed.get(p)
                if rel or final:
                    status, tag = _status(rel, code, p in self.pending, self.checked)
                else:
                    status, tag = "checking…", ""
                self.tree.insert("", "end", iid=p, tags=(tag, "odd" if n % 2 else ""), values=(
                    p, _source(cfg, p), rel.version_name if rel else "", code if code is not None else "", status))
            self._fit_columns()
            if final:
                self.say(f"refreshed {len(cfg.all_packages())} app(s)")

        self.say("fetching latest versions…")
        self.run(work, lambda res: render(res, True), partial=lambda res: render(res, False))

    def check_phone(self):
        def done(res):
            _serial, self.cands, _state = res
            self.checked = True
            self.pending = {c.release.package for c in self.cands}
            self.say(f"{len(self.cands)} install(s)/update(s) available" if self.cands else "everything is up to date")
            self.refresh()
        self.say("checking phone…")
        self.run(_plan, done)

    def update_phone(self):
        def work(emit):
            serial, cands, state = _plan()
            emit((f"{len(cands)} app(s) to install/update", False))
            results = updater.apply(serial, cands, lambda msg, transient: emit((msg, transient)))
            updater.record(state, cands, results, _installed_after(serial))
            return results

        def done(results):  # per-app ok/FAIL lines were already logged as they happened
            if not results:
                self.say("everything is up to date")
            else:
                failed = sum(err is not None for err in results.values())
                self.say(f"done: {len(results) - failed} ok, {failed} failed")
            self.checked = True
            self.pending = {p for p, err in results.items() if err}
            self.refresh()
        self.say("downloading and installing…")
        self.run(work, done, partial=lambda m: self.say(*m))

    def add_app(self):
        package = simpledialog.askstring("Add app", "F-Droid package ID:", parent=self)
        if not package or not package.strip():
            return
        package = package.strip()

        def work():
            cfg = watchlist.load()
            if package not in repo.load_index()["packages"]:
                return f"{package} not found in F-Droid index"
            if package not in cfg.packages:
                cfg.packages.append(package)
                watchlist.save(cfg)
            return f"added {package}"

        def done(msg):
            self.say(msg)
            self.refresh()
        self.run(work, done)

    def remove(self):
        sel = set(self.tree.selection())
        if not sel or not messagebox.askyesno("Remove", f"Remove {len(sel)} app(s) from the watchlist?", parent=self):
            return
        cfg = watchlist.load()
        cfg.remove(sel)
        watchlist.save(cfg)
        self.say(f"removed {', '.join(sorted(sel))}")
        self.refresh()


def main():
    App().mainloop()
