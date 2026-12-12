"""Windows desktop interface for local DSC processing jobs."""

import json
import os
import queue
import sqlite3
import threading
import tkinter as tk
from concurrent.futures import Future, TimeoutError
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from . import VERSION
from .bridge import Bridge, Rejected
from .engine import Engine, EngineBusy
from .quick_check import MODULE_ID, write_report

STATUSES = {"queued": "In attesa", "running": "In elaborazione", "completed": "Completata",
            "cancelled": "Annullata", "interrupted": "Interrotta", "failed": "Errore"}
FLAGS = {"exact_duplicate": "Duplicato esatto", "near_duplicate": "Immagine molto simile",
         "dark_clipping": "Ombre sature", "bright_clipping": "Alte luci sature",
         "limited_texture": "Poco dettaglio o contrasto", "low_relative_sharpness": "Nitidezza inferiore al gruppo",
         "directional_detail_loss": "Perdita direzionale di dettaglio",
         "invalid_jpeg": "JPEG danneggiato o non valido", "unreadable_file": "File non leggibile",
         "image_too_large": "JPEG oltre il limite di analisi", "file_changed": "File modificato durante la lettura"}
OUTCOMES = {"incomplete": "Analisi incompleta", "review_for_reacquisition": "Acquisizione da integrare",
            "warnings": "Acquisizione con avvisi", "no_issues_detected": "Nessuna criticità rilevata nei controlli eseguiti"}
PAGE_SIZE = 100


class Desktop:
    def __init__(self, root, data):
        self.root, self.data, self.engine = root, data, Engine(data)
        self.messages = queue.Queue()
        self.selection_lock = threading.Lock()
        self.bridge = None
        self.stop = None
        self.closing = False
        self.current_id = None
        self.report = None
        self.report_request = 0
        self.page = 0
        root.title("DSC Processing Engine")
        root.geometry("1040x690")
        root.minsize(720, 510)
        root.protocol("WM_DELETE_WINDOW", self.close)
        panel = ttk.Frame(root, padding=16)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text="DSC Processing Engine", font=("Segoe UI", 18, "bold")).pack(anchor="w")
        module = next(item for item in self.engine.capabilities() if item["id"] == MODULE_ID)
        backend = "OpenCV" if module["backend"] == "opencv" else "NumPy/Pillow, modalità compatibile"
        ttk.Label(panel, text=f"Motore {VERSION} · Field Check / Quick Check {module['version']} · {backend} {module['backendVersion']}").pack(anchor="w", pady=(0, 12))

        toolbar = ttk.Frame(panel)
        toolbar.pack(fill="x")
        self.new = ttk.Button(toolbar, text="Seleziona cartella…", command=self.select_folder)
        self.resume = ttk.Button(toolbar, text="Riprendi", command=self.resume_job)
        self.cancel = ttk.Button(toolbar, text="Annulla elaborazione", command=self.cancel_job)
        self.save_json = ttk.Button(toolbar, text="Esporta JSON…", command=lambda: self.export("json"))
        self.save_csv = ttk.Button(toolbar, text="Esporta CSV…", command=lambda: self.export("csv"))
        for button in (self.new, self.resume, self.cancel, self.save_json, self.save_csv):
            button.pack(side="left", padx=(0, 6))
        ttk.Button(toolbar, text="Pulisci cache Advanced…", command=self.clean_advanced_cache).pack(side="left", padx=(0, 6))

        connection = ttk.Frame(panel)
        connection.pack(fill="x", pady=(6, 0))
        try:
            self.bridge = Bridge(self.engine, self.request_web_folder)
        except OSError:
            ttk.Label(connection, text="Collegamento Web non disponibile. Controlla se il motore è già aperto.").pack(side="left")
        else:
            ttk.Button(connection, text="Collega DSC+…", command=self.show_pairing).pack(side="left", padx=(0, 6))
            ttk.Button(connection, text="Scollega tutte le schede", command=self.disconnect_web).pack(side="left", padx=(0, 6))
            ttk.Button(connection, text="Associa lavoro locale a DSC+…", command=self.adopt_job).pack(side="left")

        self.history = ttk.Combobox(panel, state="readonly")
        self.history.pack(fill="x", pady=(12, 4))
        self.history.bind("<<ComboboxSelected>>", lambda _: self.select_job())
        ttk.Button(panel, text="Rinomina acquisizione…", command=self.rename_job).pack(anchor="w", pady=(0, 4))
        self.status = tk.StringVar(value="Seleziona la cartella locale che contiene gli scatti JPEG.")
        ttk.Label(panel, textvariable=self.status, wraplength=680).pack(anchor="w")
        self.progress = ttk.Progressbar(panel, mode="determinate", maximum=1)
        self.progress.pack(fill="x", pady=8)

        table_panel = ttk.Frame(panel)
        table_panel.pack(fill="both", expand=True)
        columns = (("name", "Fotografia", 220), ("gps", "GPS", 130),
                   ("sharpness", "Nitidezza¹", 120), ("flags", "Anomalie", 350))
        self.table = ttk.Treeview(table_panel, columns=[key for key, *_ in columns], show="headings", selectmode="browse")
        self.table.pack(side="left", fill="both", expand=True)
        for key, title, width in columns:
            self.table.heading(key, text=title)
            self.table.column(key, width=width, minwidth=55)
        scroll = ttk.Scrollbar(table_panel, orient="vertical", command=self.table.yview)
        scroll.pack(side="right", fill="y")
        self.table.configure(yscrollcommand=scroll.set)
        self.table.bind("<<TreeviewSelect>>", self.show_photo)

        paging = ttk.Frame(panel)
        paging.pack(fill="x", pady=5)
        ttk.Button(paging, text="Precedente", command=lambda: self.show_page(self.page - 1)).pack(side="left")
        ttk.Button(paging, text="Successiva", command=lambda: self.show_page(self.page + 1)).pack(side="left", padx=5)
        self.page_text = tk.StringVar()
        ttk.Label(paging, textvariable=self.page_text).pack(side="left")
        ttk.Label(panel, text="¹ Varianza del Laplaciano, confrontabile nel gruppo. Le anomalie richiedono un riscontro sulle immagini.").pack(anchor="w")
        self.details = tk.StringVar()
        ttk.Label(panel, textvariable=self.details, wraplength=685, justify="left").pack(anchor="w", pady=5)
        self.refresh_history()
        self.select_job()
        root.after(100, self.poll)

    def clean_advanced_cache(self):
        acknowledged = messagebox.askyesno(
            "Pulisci cache Advanced Check",
            "Eliminare descrittori e dettagli delle corrispondenze? Rapporti, statistiche e JPEG originali vengono conservati.",
            parent=self.root,
        )
        if not acknowledged:
            return
        try:
            self.engine.advanced.clean()
            self.status.set("Cache Advanced Check svuotata.")
        except EngineBusy:
            messagebox.showinfo("Cache Advanced Check", "Attendi la conclusione dell'elaborazione in corso.", parent=self.root)
        except (OSError, sqlite3.Error) as error:
            messagebox.showerror("Cache Advanced Check", str(error), parent=self.root)

    def show_pairing(self):
        popup = tk.Toplevel(self.root)
        popup.title("Collega DSC+")
        popup.transient(self.root)
        panel = ttk.Frame(popup, padding=16)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text="Incolla il codice in DSC+ → Field Check. Scade dopo 5 minuti e vale per una scheda.", wraplength=420).pack(anchor="w")
        code = self.bridge.pair_code()
        entry = ttk.Entry(panel, width=37)
        entry.insert(0, code)
        entry.configure(state="readonly")
        entry.pack(anchor="w", pady=12)

        def copy():
            popup.clipboard_clear()
            popup.clipboard_append(code)
            popup.destroy()

        ttk.Button(panel, text="Copia codice", command=copy).pack(anchor="w")

    def disconnect_web(self):
        self.bridge.disconnect()
        self.status.set("Sessioni Web scollegate.")

    def rename_job(self):
        index = self.history.current()
        if index < 0:
            return
        job = self.jobs[index]
        title = simpledialog.askstring("Rinomina acquisizione", "Nome dell'acquisizione", parent=self.root,
                                       initialvalue=job["title"] or Path(job["folder"]).name)
        if title is None:
            return
        try:
            self.engine.rename(job["id"], title)
            self.refresh_history()
        except ValueError as error:
            messagebox.showwarning("Nome non valido", str(error), parent=self.root)

    def adopt_job(self):
        index = self.history.current()
        if index < 0:
            return
        job = self.jobs[index]
        if job["owner"] is not None or job["status"] == "running":
            messagebox.showinfo("Acquisizione", "Seleziona un lavoro locale fermo e privo di associazione.", parent=self.root)
            return
        accounts = self.bridge.linked_accounts()
        if not accounts:
            messagebox.showinfo("Collegamento", "Collega Field Check a DSC+ prima di associare il lavoro.", parent=self.root)
            return
        popup = tk.Toplevel(self.root)
        popup.title("Associa lavoro locale")
        popup.transient(self.root)
        popup.grab_set()
        panel = ttk.Frame(popup, padding=16)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text=f"Acquisizione {job['title'] or Path(job['folder']).name}").pack(anchor="w")
        ttk.Label(panel, text="Scegli l'account DSC+ collegato a cui assegnare il lavoro.").pack(anchor="w")
        account = ttk.Combobox(panel, values=accounts, state="readonly", width=42)
        account.pack(fill="x", pady=8)
        confirm = ttk.Button(panel, text="Associa", state="disabled")
        confirm.pack(side="left")
        ttk.Button(panel, text="Annulla", command=popup.destroy).pack(side="right")
        account.bind("<<ComboboxSelected>>", lambda _: confirm.configure(state="normal"))

        def adopt():
            saved = self.bridge.adopt_local(job["id"], account.get())
            popup.destroy()
            self.refresh_history()
            self.status.set("Acquisizione disponibile in Field Check." if saved else
                            "Associazione non disponibile. Controlla il lavoro e l'account collegato.")

        confirm.configure(command=adopt)

    def request_web_folder(self, account):
        if not self.selection_lock.acquire(blocking=False):
            raise Rejected(409, "È già in corso una selezione sul desktop.")
        try:
            request = Future()
            self.messages.put(("select_web_folder", (account, request)))
            return request.result(timeout=120)
        except TimeoutError:
            request.cancel()
            raise Rejected(408, "La selezione sul desktop è scaduta.") from None
        finally:
            self.selection_lock.release()

    def refresh_history(self):
        self.jobs = self.engine.history()
        self.history.configure(values=[f"{STATUSES[job['status']]} · {job['title'] or Path(job['folder']).name} · {job['created_at'][:16].replace('T', ' ')} UTC"
                                       for job in self.jobs])
        for index, job in enumerate(self.jobs):
            if self.current_id == job["id"] or self.current_id is None:
                self.history.current(index)
                break

    def select_job(self):
        index = self.history.current()
        self.report = None
        self.report_request += 1
        if index >= 0:
            job = self.jobs[index]
            self.current_id = job["id"]
            self.status.set(f"{STATUSES[job['status']]} · {job['processed']} JPEG elaborati")
            self.progress.configure(value=job["processed"], maximum=max(job["total"] or 0, 1))
            if job["status"] in {"completed", "cancelled", "failed", "interrupted"}:
                self.status.set(f"{STATUSES[job['status']]} · Preparazione del rapporto…")
                threading.Thread(target=self.load_report, args=(self.current_id, self.report_request), daemon=True).start()
        self.show_page(0)
        self.buttons()

    def buttons(self):
        running = self.stop is not None
        index = self.history.current()
        resumable = index >= 0 and self.jobs[index]["status"] in {"queued", "cancelled", "interrupted", "failed"}
        self.new.configure(state="disabled" if running else "normal")
        self.history.configure(state="disabled" if running else "readonly")
        self.resume.configure(state="normal" if resumable and not running else "disabled")
        self.cancel.configure(state="normal" if running and not self.stop.is_set() else "disabled")
        for button in (self.save_json, self.save_csv):
            button.configure(state="normal" if self.report is not None and not running else "disabled")

    def select_folder(self):
        selected = filedialog.askdirectory(title="Cartella con gli scatti JPEG", mustexist=True)
        if not selected:
            return
        try:
            path = self.data / "quality-settings.json"
            settings = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else None
            self.current_id = self.engine.create(selected, settings)
            self.refresh_history()
            self.resume_job()
        except (OSError, ValueError, TypeError) as error:
            messagebox.showerror("Impossibile avviare", str(error), parent=self.root)

    def resume_job(self):
        self.stop = threading.Event()
        self.report_request += 1
        self.report = None
        self.show_page(0)
        self.buttons()
        self.progress.configure(value=0, maximum=1)
        threading.Thread(target=self.process, args=(self.current_id, self.stop)).start()

    def process(self, job_id, stop):
        error = None
        try:
            self.engine.run(job_id, stop, lambda *value: self.messages.put(("progress", value)))
        except Exception as failure:
            error = str(failure)
        self.messages.put(("finished", error))

    def load_report(self, job_id, request):
        try:
            report = self.engine.report(job_id)
        except Exception as error:
            self.messages.put(("report", (request, None, str(error))))
        else:
            self.messages.put(("report", (request, report, None)))

    def cancel_job(self):
        self.stop.set()
        self.status.set("Annullamento in corso…")
        self.buttons()

    def poll(self):
        for _ in range(150):
            try:
                event, value = self.messages.get_nowait()
            except queue.Empty:
                break
            if event == "progress" and not self.stop.is_set():
                current, total, name = value
                self.progress.configure(value=current, maximum=max(total or 0, 1))
                self.status.set(f"JPEG {current}/{total} · {name}" if total else name)
            elif event == "finished":
                self.stop = None
                if self.closing:
                    if self.bridge:
                        self.bridge.close()
                    self.root.destroy()
                    return
                self.refresh_history()
                self.select_job()
                if value:
                    messagebox.showerror("Errore di elaborazione", value, parent=self.root)
            elif event == "report":
                request, report, error = value
                if request != self.report_request:
                    continue
                if error:
                    self.status.set(f"Rapporto non disponibile · {error}")
                    continue
                self.report = report
                summary = report["summary"]
                phase = STATUSES[report["acquisition"]["status"]]
                self.status.set(f"{phase} · {OUTCOMES[summary['outcome']]} · {summary['photos']} JPEG · "
                                f"{summary['photosWithWarnings']} con avvisi · {summary['photosWithCriticalIssues']} con criticità")
                self.show_page(0)
                self.buttons()
            elif event == "select_web_folder":
                account, request = value
                if not request.set_running_or_notify_cancel():
                    continue
                previous = self.root.attributes("-topmost")
                try:
                    self.root.deiconify()
                    self.root.attributes("-topmost", True)
                    self.root.lift()
                    self.root.update_idletasks()
                    selected = filedialog.askdirectory(
                        title=f"DSC+ ({account}) · Autorizza una cartella di JPEG", mustexist=True, parent=self.root)
                finally:
                    self.root.attributes("-topmost", previous)
                request.set_result(selected)
        self.root.after(100, self.poll)

    def show_page(self, page):
        photos = self.report["photos"] if self.report else []
        last_page = max(0, (len(photos) - 1) // PAGE_SIZE)
        self.page = max(0, min(page, last_page))
        self.table.delete(*self.table.get_children())
        self.details.set("")
        first = self.page * PAGE_SIZE
        self.visible = {photo["id"]: photo for photo in photos[first:first + PAGE_SIZE]}
        self.page_text.set(f"{first + 1}–{first + len(self.visible)} di {len(photos)}" if photos else "Nessuna fotografia visualizzata")
        for photo_id, photo in self.visible.items():
            metadata, metrics = photo["metadata"], photo["metrics"] or {}
            lat, lon = (metadata.get(key, {}).get("value") for key in ("latitude", "longitude"))
            position = f"{lat:.5f}, {lon:.5f}" if lat is not None and lon is not None else "—"
            flags = [FLAGS.get(flag["code"], flag["code"]) for flag in photo["flags"]]
            if photo["metadataWarnings"]:
                flags.append("Metadati da verificare")
            self.table.insert("", "end", iid=photo_id,
                              values=(photo["name"], position, metrics.get("sharpness", "—"), ", ".join(flags) or "—"))

    def show_photo(self, _):
        selected = self.table.selection()
        if not selected:
            return
        photo = self.visible[selected[0]]
        meta = photo["metadata"]
        values = [str(meta.get(key, {}).get("value") or "—") for key in ("cameraModel", "capturedAt")]
        self.details.set(f"{photo['name']} · {' · '.join(values)} · {photo['bytes'] if photo['bytes'] is not None else '—'} byte\n"
                         f"{', '.join(FLAGS.get(flag['code'], flag['code']) for flag in photo['flags'])}")

    def export(self, extension):
        path = filedialog.asksaveasfilename(title=f"Esporta rapporto {extension.upper()}", defaultextension=f".{extension}",
                                           initialfile=f"field-check-{self.current_id[:8]}.{extension}",
                                           filetypes=[(extension.upper(), f"*.{extension}")])
        if path:
            try:
                write_report(self.report, path)
                messagebox.showinfo("Rapporto salvato", Path(path).name, parent=self.root)
            except (OSError, ValueError) as error:
                messagebox.showerror("Rapporto non salvato", str(error), parent=self.root)

    def close(self):
        if self.stop is None:
            if self.bridge:
                self.bridge.close()
            self.root.destroy()
        else:
            self.closing = True
            self.cancel_job()


def main():
    data = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local" / "share")) / "DroneSkyCheck" / "ProcessingEngine"
    root = tk.Tk()
    try:
        Desktop(root, data)
    except Exception as error:
        messagebox.showerror("DSC Processing Engine", str(error), parent=root)
        root.destroy()
        return
    root.mainloop()


if __name__ == "__main__":
    main()
