"""Interface tkinter : cases à cocher, un panneau par élément, progression, journal."""

import queue
import subprocess
import tempfile
import threading
import tkinter as tk
from pathlib import Path
from tkinter import ttk

from . import sources as sources_mod
from .detect import detect_state, local_programs
from .download import Cancelled, Downloader, Progress, format_eta, format_size
from .hardware import detect as detect_hw
from .install import install_item
from .plan import Item, build_plan, total_size_mb


class Panel:
    def __init__(self, parent, item: Item):
        self.item = item
        self.frame = ttk.Frame(parent, padding=(8, 6))
        self.frame.pack(fill="x")
        self.title = ttk.Label(self.frame, text=item.label, font=("Segoe UI", 10, "bold"))
        self.title.pack(anchor="w")
        self.bar = ttk.Progressbar(self.frame, maximum=100, length=520)
        self.bar.pack(fill="x", pady=2)
        self.info = ttk.Label(self.frame, text="En attente")
        self.info.pack(anchor="w")

    def set_progress(self, p: Progress) -> None:
        if p.total:
            self.bar.configure(mode="determinate", value=100 * p.done / p.total)
            self.info.configure(text=f"{100 * p.done / p.total:.0f} %  ·  {format_size(p.done)} sur "
                                f"{format_size(p.total)}  ·  {p.speed / 1024**2:.1f} Mo/s  ·  "
                                f"reste {format_eta(p.eta)}")
        else:
            self.info.configure(text=f"{format_size(p.done)} reçus")

    def set_text(self, text: str) -> None:
        self.info.configure(text=text)


class App:
    def __init__(self) -> None:
        self.root = tk.Tk()
        self.root.title("Installeur Traduction Webtoon")
        self.root.geometry("620x640")
        self.src = sources_mod.load()
        self.q: queue.Queue = queue.Queue()
        self.dl = Downloader()
        self.vars: dict[str, tk.BooleanVar] = {}
        self.items: list[Item] = []
        self.main = ttk.Frame(self.root, padding=12)
        self.main.pack(fill="both", expand=True)
        ttk.Label(self.main, text="Analyse de votre PC...").pack()
        self.root.after(100, self.poll)
        threading.Thread(target=self.analyse, daemon=True).start()

    # --- étape 1 : analyse ---
    def analyse(self) -> None:
        st = detect_state(self.src)
        hw = detect_hw()
        items, tier = build_plan(st, hw, self.src)
        self.q.put(("plan", st, hw, items, tier))

    def show_plan(self, st, hw, items, tier) -> None:
        for w in self.main.winfo_children():
            w.destroy()
        self.items = items
        ttk.Label(self.main, text="Traduction Webtoon", font=("Segoe UI", 16, "bold")).pack(anchor="w")
        ttk.Label(self.main, text=f"Votre PC : {hw.describe()}", wraplength=580).pack(anchor="w", pady=(4, 0))
        etat = [f"application {st.app_version or 'absente'}", f"Ollama {'présent' if st.ollama else 'absent'}",
                f"Tesseract {'présent' if st.tesseract else 'absent'}", f"Chrome {'présent' if st.chrome else 'absent'}"]
        ttk.Label(self.main, text="Déjà là : " + ", ".join(etat), wraplength=580).pack(anchor="w", pady=(0, 8))
        if not items:
            ttk.Label(self.main, text="Tout est déjà installé.").pack(anchor="w")
            ttk.Button(self.main, text="Lancer", command=self.launch).pack(anchor="e", pady=10)
            return
        box = ttk.LabelFrame(self.main, text="À installer", padding=8)
        box.pack(fill="x")
        for it in items:
            v = tk.BooleanVar(value=it.checked)
            v.trace_add("write", lambda *_: self.update_total())
            self.vars[it.id] = v
            ttk.Checkbutton(box, text=f"{it.label}  ({it.size_text})", variable=v).pack(anchor="w")
            if it.note:
                ttk.Label(box, text=it.note, foreground="#666", wraplength=540).pack(anchor="w", padx=22)
        self.total = ttk.Label(self.main)
        self.total.pack(anchor="w", pady=6)
        self.update_total()
        self.go = ttk.Button(self.main, text="Installer", command=self.start)
        self.go.pack(anchor="e")

    def selected(self) -> set[str]:
        return {i for i, v in self.vars.items() if v.get()}

    def update_total(self) -> None:
        mb = total_size_mb(self.items, self.selected())
        self.total.configure(text=f"Total à télécharger : {format_size(mb * 1024**2)}")

    # --- étape 2 : installation ---
    def start(self) -> None:
        chosen = [i for i in self.items if i.id in self.selected()]
        for w in self.main.winfo_children():
            w.destroy()
        self.panels = {i.id: Panel(self.main, i) for i in chosen}
        row = ttk.Frame(self.main)
        row.pack(fill="x", pady=6)
        self.pause_btn = ttk.Button(row, text="Pause", command=self.toggle_pause)
        self.pause_btn.pack(side="left")
        ttk.Button(row, text="Annuler", command=self.cancel).pack(side="left", padx=6)
        self.log_box = tk.Text(self.main, height=10, state="disabled", wrap="word")
        self.log_box.pack(fill="both", expand=True)
        threading.Thread(target=self.work, args=(chosen,), daemon=True).start()

    def toggle_pause(self) -> None:
        if self.dl.paused:
            self.dl.resume()
            self.pause_btn.configure(text="Pause")
        else:
            self.dl.pause()
            self.pause_btn.configure(text="Reprendre")

    def cancel(self) -> None:
        self.dl.stop()

    def work(self, chosen: list[Item]) -> None:
        # Dossier neuf à chaque exécution : aucun reste d'un essai précédent n'est réutilisé.
        work_dir = Path(tempfile.mkdtemp(prefix="traduction-webtoon-installeur-"))
        results: list[tuple[str, str]] = []
        for it in chosen:
            self.q.put(("text", it.id, "Téléchargement..."))
            try:
                install_item(it, self.src, self.dl, work_dir,
                             lambda p, i=it.id: self.q.put(("prog", i, p)),
                             lambda m: self.q.put(("log", m)), None)
                self.q.put(("text", it.id, "Terminé"))
                results.append((it.label, "installé"))
            except Cancelled:
                results.append((it.label, "annulé"))
                self.q.put(("text", it.id, "Annulé"))
                break
            except Exception as e:  # noqa: BLE001 : on affiche l'erreur et on continue
                self.q.put(("log", f"Erreur : {e}"))
                self.q.put(("text", it.id, f"Échec : {e}"))
                results.append((it.label, f"échec : {e}"))
        self.q.put(("done", results))

    def poll(self) -> None:
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "plan":
                    self.show_plan(*msg[1:])
                elif kind == "prog":
                    self.panels[msg[1]].set_progress(msg[2])
                elif kind == "text":
                    self.panels[msg[1]].set_text(msg[2])
                elif kind == "log":
                    self.log(msg[1])
                elif kind == "done":
                    self.finish(msg[1])
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def log(self, text: str) -> None:
        self.log_box.configure(state="normal")
        self.log_box.insert("end", text + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def finish(self, results) -> None:
        for w in self.main.winfo_children():
            w.destroy()
        ttk.Label(self.main, text="Résumé", font=("Segoe UI", 14, "bold")).pack(anchor="w")
        for label, res in results:
            ttk.Label(self.main, text=f"{label} : {res}", wraplength=580).pack(anchor="w")
        ttk.Button(self.main, text="Lancer", command=self.launch).pack(anchor="e", pady=12)

    def launch(self) -> None:
        exe = local_programs() / self.src["install"]["app_dir"] / self.src["app"]["exe"]
        if exe.exists():
            subprocess.Popen([str(exe)], cwd=exe.parent)
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def main() -> int:
    App().run()
    return 0
