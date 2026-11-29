"""clipboard-history: история буфера обмена с поиском.

Запуск окна:            python clipboard_history.py
Запись без окна:        python clipboard_history.py watch
Список записей:         python clipboard_history.py list -n 20
Поиск:                  python clipboard_history.py search слово другое
Показать запись целиком: python clipboard_history.py show 12
Очистить историю:       python clipboard_history.py clear
"""
import argparse
import socket
import sqlite3
import sys
import time
from pathlib import Path

DATA_DIR = Path.home() / ".clipboard_history"
DB_FILE = DATA_DIR / "history.db"

MAX_ITEMS = 1000      # сколько записей хранить (закреплённые не считаются)
KEEP_DAYS = 30        # через сколько дней удалять старые записи (закреплённые остаются)
MAX_LEN = 100_000     # слишком длинные тексты не сохраняем
POLL_MS = 500         # как часто проверять буфер обмена, в миллисекундах
LOCK_PORT = 47321     # нужен, чтобы нельзя было запустить две копии


def now_ms():
    return int(time.time() * 1000)


class Store:
    def __init__(self, path=DB_FILE):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                text TEXT UNIQUE NOT NULL,
                created_ts INTEGER NOT NULL,
                pinned INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        self.conn.commit()
        self.cleanup()

    def add(self, text):
        """Добавляет запись. Если такой текст уже есть, просто поднимает его наверх."""
        self.conn.execute(
            "INSERT INTO items (text, created_ts) VALUES (?, ?) "
            "ON CONFLICT(text) DO UPDATE SET created_ts=excluded.created_ts",
            (text, now_ms()),
        )
        self.conn.commit()
        self.cleanup()

    def all(self):
        return self.conn.execute(
            "SELECT * FROM items ORDER BY pinned DESC, created_ts DESC, id DESC"
        ).fetchall()

    def search(self, query):
        """Ищет без учёта регистра. Несколько слов: должны встретиться все."""
        words = query.lower().split()
        rows = self.all()
        if not words:
            return rows
        return [r for r in rows if all(w in r["text"].lower() for w in words)]

    def get(self, item_id):
        return self.conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()

    def toggle_pin(self, item_id):
        self.conn.execute("UPDATE items SET pinned = 1 - pinned WHERE id=?", (item_id,))
        self.conn.commit()

    def delete(self, item_id):
        self.conn.execute("DELETE FROM items WHERE id=?", (item_id,))
        self.conn.commit()

    def clear_unpinned(self):
        self.conn.execute("DELETE FROM items WHERE pinned=0")
        self.conn.commit()

    def cleanup(self):
        old = now_ms() - KEEP_DAYS * 86400 * 1000
        self.conn.execute("DELETE FROM items WHERE pinned=0 AND created_ts < ?", (old,))
        self.conn.execute(
            "DELETE FROM items WHERE pinned=0 AND id NOT IN ("
            "SELECT id FROM items WHERE pinned=0 ORDER BY created_ts DESC, id DESC LIMIT ?)",
            (MAX_ITEMS,),
        )
        self.conn.commit()


def preview(text, limit=120):
    one_line = " ".join(text.split())
    return one_line if len(one_line) <= limit else one_line[: limit - 1] + "…"


def fmt_time(ts):
    return time.strftime("%d.%m %H:%M", time.localtime(ts / 1000))


def single_instance():
    """Возвращает сокет-замок или None, если программа уже запущена."""
    lock = socket.socket()
    try:
        lock.bind(("127.0.0.1", LOCK_PORT))
    except OSError:
        return None
    return lock


def import_tk():
    try:
        import tkinter as tk
        from tkinter import messagebox, ttk

        return tk, ttk, messagebox
    except ImportError:
        sys.exit(
            "Не найден tkinter. На Linux поставь его командой: sudo apt install python3-tk\n"
            "На Windows и macOS он входит в обычную установку Python с python.org."
        )


class App:
    def __init__(self, root, store, tk, ttk, messagebox):
        self.root, self.store = root, store
        self.tk, self.ttk, self.messagebox = tk, ttk, messagebox
        self.last = None

        root.title("Clipboard History")
        root.geometry("860x580")
        root.minsize(560, 380)

        self.paused = tk.BooleanVar(value=False)
        self.query = tk.StringVar()
        self.status_var = tk.StringVar(value="Записываю всё, что ты копируешь")

        top = ttk.Frame(root, padding=8)
        top.pack(fill="x")
        ttk.Label(top, text="Поиск:").pack(side="left")
        self.entry = ttk.Entry(top, textvariable=self.query)
        self.entry.pack(side="left", fill="x", expand=True, padx=6)
        ttk.Checkbutton(top, text="Пауза записи", variable=self.paused, command=self.on_pause).pack(side="left")

        mid = ttk.Frame(root, padding=(8, 0))
        mid.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(mid, columns=("time", "text"), show="headings", selectmode="browse")
        self.tree.heading("time", text="Когда")
        self.tree.heading("text", text="Текст")
        self.tree.column("time", width=110, stretch=False)
        self.tree.column("text", width=700)
        scroll = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        self.view = tk.Text(root, height=8, wrap="word", state="disabled")
        self.view.pack(fill="x", padx=8, pady=6)

        bar = ttk.Frame(root, padding=(8, 0, 8, 8))
        bar.pack(fill="x")
        ttk.Button(bar, text="Скопировать (Enter)", command=self.copy_selected).pack(side="left")
        ttk.Button(bar, text="Закрепить / открепить", command=self.pin_selected).pack(side="left", padx=6)
        ttk.Button(bar, text="Удалить (Delete)", command=self.delete_selected).pack(side="left")
        ttk.Button(bar, text="Очистить всё, кроме закреплённых", command=self.clear_all).pack(side="right")
        ttk.Label(root, textvariable=self.status_var, padding=(10, 0, 10, 6)).pack(fill="x")

        self.query.trace_add("write", lambda *_: self.refresh())
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.show_selected())
        self.tree.bind("<Double-1>", lambda e: self.copy_selected())
        self.tree.bind("<Return>", lambda e: self.copy_selected())
        self.tree.bind("<Delete>", lambda e: self.delete_selected())
        self.entry.bind("<Down>", lambda e: self.focus_list())
        self.entry.bind("<Return>", lambda e: self.copy_first())
        root.bind("<Escape>", lambda e: self.query.set(""))

        self.entry.focus_set()
        self.refresh()
        self.poll()

    # ----- работа со списком -----

    def selected_id(self):
        sel = self.tree.selection()
        return int(sel[0]) if sel else None

    def refresh(self):
        keep = self.selected_id()
        self.tree.delete(*self.tree.get_children())
        for r in self.store.search(self.query.get()):
            mark = "★ " if r["pinned"] else ""
            self.tree.insert("", "end", iid=str(r["id"]), values=(fmt_time(r["created_ts"]), mark + preview(r["text"])))
        if keep is not None and self.tree.exists(str(keep)):
            self.tree.selection_set(str(keep))
        else:
            self.show_text("")

    def show_text(self, text):
        self.view.configure(state="normal")
        self.view.delete("1.0", "end")
        self.view.insert("1.0", text)
        self.view.configure(state="disabled")

    def show_selected(self):
        item_id = self.selected_id()
        row = self.store.get(item_id) if item_id is not None else None
        self.show_text(row["text"] if row else "")

    def focus_list(self):
        children = self.tree.get_children()
        if children:
            self.tree.focus_set()
            self.tree.selection_set(children[0])
            self.tree.focus(children[0])
        return "break"

    # ----- действия -----

    def copy_text(self, text):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update()
        self.last = text
        self.store.add(text)
        self.refresh()
        self.status_var.set("Скопировано в буфер обмена ✅")

    def copy_selected(self):
        item_id = self.selected_id()
        row = self.store.get(item_id) if item_id is not None else None
        if row:
            self.copy_text(row["text"])

    def copy_first(self):
        children = self.tree.get_children()
        if children:
            row = self.store.get(int(children[0]))
            if row:
                self.copy_text(row["text"])
        return "break"

    def pin_selected(self):
        item_id = self.selected_id()
        if item_id is not None:
            self.store.toggle_pin(item_id)
            self.refresh()

    def delete_selected(self):
        item_id = self.selected_id()
        if item_id is not None:
            self.store.delete(item_id)
            self.refresh()
            self.status_var.set("Запись удалена")

    def clear_all(self):
        if self.messagebox.askyesno("Очистить историю", "Удалить все записи, кроме закреплённых?"):
            self.store.clear_unpinned()
            self.refresh()
            self.status_var.set("История очищена")

    def on_pause(self):
        if self.paused.get():
            self.status_var.set("Запись на паузе: новое не сохраняется")
        else:
            self.status_var.set("Записываю всё, что ты копируешь")

    # ----- слежение за буфером обмена -----

    def poll(self):
        try:
            try:
                text = self.root.clipboard_get()
            except self.tk.TclError:
                text = None  # буфер пуст или там не текст
            if text is not None and text != self.last:
                self.last = text  # на паузе тоже запоминаем, чтобы не записать после снятия паузы
                if not self.paused.get() and text.strip() and len(text) <= MAX_LEN:
                    self.store.add(text)
                    self.refresh()
        finally:
            self.root.after(POLL_MS, self.poll)


def run_gui():
    lock = single_instance()
    if lock is None:
        sys.exit("Clipboard History уже запущен. Ищи его окно на панели задач.")
    tk, ttk, messagebox = import_tk()
    root = tk.Tk()
    App(root, Store(), tk, ttk, messagebox)
    root.mainloop()


def run_watch():
    lock = single_instance()
    if lock is None:
        sys.exit("Clipboard History уже запущен.")
    tk, _, _ = import_tk()
    store = Store()
    root = tk.Tk()
    root.withdraw()
    state = {"last": None}

    def poll():
        try:
            try:
                text = root.clipboard_get()
            except tk.TclError:
                text = None
            if text is not None and text != state["last"]:
                state["last"] = text
                if text.strip() and len(text) <= MAX_LEN:
                    store.add(text)
        finally:
            root.after(POLL_MS, poll)

    print("Записываю буфер обмена. Остановить: Ctrl+C")
    poll()
    try:
        root.mainloop()
    except KeyboardInterrupt:
        pass


def print_rows(rows):
    if not rows:
        print("Ничего нет")
        return
    for r in rows:
        mark = "*" if r["pinned"] else " "
        print(f"{r['id']:>5} {mark} {fmt_time(r['created_ts'])}  {preview(r['text'], 90)}")


def main():
    parser = argparse.ArgumentParser(description="История буфера обмена с поиском")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("gui", help="открыть окно (по умолчанию)")
    sub.add_parser("watch", help="записывать буфер обмена без окна")
    p_list = sub.add_parser("list", help="показать последние записи")
    p_list.add_argument("-n", type=int, default=20, help="сколько записей показать")
    p_search = sub.add_parser("search", help="найти записи")
    p_search.add_argument("words", nargs="+")
    p_show = sub.add_parser("show", help="показать запись целиком")
    p_show.add_argument("id", type=int)
    sub.add_parser("clear", help="удалить всё, кроме закреплённых")
    args = parser.parse_args()

    if args.command in (None, "gui"):
        run_gui()
    elif args.command == "watch":
        run_watch()
    elif args.command == "list":
        print_rows(Store().all()[: args.n])
    elif args.command == "search":
        print_rows(Store().search(" ".join(args.words)))
    elif args.command == "show":
        row = Store().get(args.id)
        print(row["text"] if row else "Такой записи нет")
    elif args.command == "clear":
        Store().clear_unpinned()
        print("Готово, закреплённые записи остались")


if __name__ == "__main__":
    main()
