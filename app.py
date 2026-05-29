import os
import sqlite3
from flask import Flask, request, jsonify, send_from_directory

app = Flask(__name__, static_folder="static", template_folder="templates")

DB_PATH = os.path.join(os.path.dirname(__file__), "freezer.db")


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    # Always ensure categories exists
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS categories (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT NOT NULL UNIQUE COLLATE NOCASE,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );
    """)

    # Detect whether items table needs migration (old schema had 'packages')
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}

    needs_migration = False
    if "items" in tables:
        item_cols = {r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()}
        needs_migration = "packages" in item_cols

    if needs_migration:
        # Save package counts before schema change
        rows_to_migrate = conn.execute(
            "SELECT id, packages FROM items WHERE packages > 0"
        ).fetchall()

        # Create entries table first
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS entries (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id    INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                quantity   INTEGER NOT NULL,
                note       TEXT,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );
        """)

        # Recreate items without packages column
        conn.executescript("""
            PRAGMA foreign_keys = OFF;
            CREATE TABLE items_new (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                category_id     INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
                name            TEXT NOT NULL,
                qty_per_package TEXT,
                notes           TEXT,
                created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at      DATETIME DEFAULT CURRENT_TIMESTAMP
            );
            INSERT INTO items_new (id, category_id, name, qty_per_package, notes, created_at, updated_at)
                SELECT id, category_id, name, qty_per_package, notes, created_at, updated_at FROM items;
            DROP TABLE items;
            ALTER TABLE items_new RENAME TO items;
            PRAGMA foreign_keys = ON;
        """)

        # Seed entries from old package counts
        for row in rows_to_migrate:
            conn.execute(
                "INSERT INTO entries (item_id, quantity, note) VALUES (?, ?, ?)",
                (row[0], row[1], "Initial stock")
            )
        conn.commit()

    # Create tables if fresh DB
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS items (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            category_id     INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
            name            TEXT NOT NULL,
            qty_per_package TEXT,
            notes           TEXT,
            created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at      DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS entries (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id    INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
            quantity   INTEGER NOT NULL,
            note       TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TRIGGER IF NOT EXISTS items_updated_at
        AFTER UPDATE ON items
        BEGIN
            UPDATE items SET updated_at = CURRENT_TIMESTAMP WHERE id = NEW.id;
        END;
    """)

    conn.close()


init_db()


# ---------------------------------------------------------------------------
# Serve the SPA
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return send_from_directory("templates", "index.html")


# ---------------------------------------------------------------------------
# Categories API
# ---------------------------------------------------------------------------

@app.route("/api/categories", methods=["GET"])
def list_categories():
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, name FROM categories ORDER BY name COLLATE NOCASE"
        ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/categories", methods=["POST"])
def create_category():
    data = request.get_json()
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name is required"}), 400
    try:
        with get_db() as conn:
            cur = conn.execute("INSERT INTO categories (name) VALUES (?)", (name,))
            row = conn.execute("SELECT id, name FROM categories WHERE id=?", (cur.lastrowid,)).fetchone()
        return jsonify(dict(row)), 201
    except sqlite3.IntegrityError:
        return jsonify({"error": "Category already exists"}), 409


@app.route("/api/categories/<int:cat_id>", methods=["PUT"])
def update_category(cat_id):
    data = request.get_json()
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name is required"}), 400
    try:
        with get_db() as conn:
            conn.execute("UPDATE categories SET name=? WHERE id=?", (name, cat_id))
            row = conn.execute("SELECT id, name FROM categories WHERE id=?", (cat_id,)).fetchone()
        if row is None:
            return jsonify({"error": "Not found"}), 404
        return jsonify(dict(row))
    except sqlite3.IntegrityError:
        return jsonify({"error": "Category name already exists"}), 409


@app.route("/api/categories/<int:cat_id>", methods=["DELETE"])
def delete_category(cat_id):
    with get_db() as conn:
        conn.execute("DELETE FROM categories WHERE id=?", (cat_id,))
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Items API
# ---------------------------------------------------------------------------

@app.route("/api/items", methods=["GET"])
def list_items():
    cat_id = request.args.get("category_id")
    with get_db() as conn:
        if cat_id:
            rows = conn.execute("""
                SELECT i.id, i.category_id, i.name, i.qty_per_package, i.notes,
                       i.created_at, i.updated_at,
                       COALESCE(SUM(e.quantity), 0) AS stock
                FROM items i
                LEFT JOIN entries e ON e.item_id = i.id
                WHERE i.category_id = ?
                GROUP BY i.id
                ORDER BY i.name COLLATE NOCASE
            """, (cat_id,)).fetchall()
        else:
            rows = conn.execute("""
                SELECT i.id, i.category_id, i.name, i.qty_per_package, i.notes,
                       i.created_at, i.updated_at,
                       COALESCE(SUM(e.quantity), 0) AS stock
                FROM items i
                LEFT JOIN entries e ON e.item_id = i.id
                GROUP BY i.id
                ORDER BY i.name COLLATE NOCASE
            """).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/items", methods=["POST"])
def create_item():
    data = request.get_json()
    name = (data.get("name") or "").strip()
    cat_id = data.get("category_id")
    if not name or not cat_id:
        return jsonify({"error": "name and category_id are required"}), 400
    qty_per_package = (data.get("qty_per_package") or "").strip() or None
    notes = (data.get("notes") or "").strip() or None
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO items (category_id, name, qty_per_package, notes) VALUES (?,?,?,?)",
            (cat_id, name, qty_per_package, notes)
        )
        row = conn.execute("SELECT * FROM items WHERE id=?", (cur.lastrowid,)).fetchone()
    return jsonify(dict(row)), 201


@app.route("/api/items/<int:item_id>", methods=["PUT"])
def update_item(item_id):
    data = request.get_json()
    with get_db() as conn:
        existing = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
        if existing is None:
            return jsonify({"error": "Not found"}), 404
        name            = (data.get("name") or existing["name"]).strip()
        cat_id          = data.get("category_id", existing["category_id"])
        qty_per_package = data.get("qty_per_package", existing["qty_per_package"])
        notes           = data.get("notes", existing["notes"])
        if qty_per_package is not None:
            qty_per_package = qty_per_package.strip() or None
        if notes is not None:
            notes = notes.strip() or None
        conn.execute(
            "UPDATE items SET category_id=?, name=?, qty_per_package=?, notes=? WHERE id=?",
            (cat_id, name, qty_per_package, notes, item_id)
        )
        row = conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    return jsonify(dict(row))


@app.route("/api/items/<int:item_id>", methods=["DELETE"])
def delete_item(item_id):
    with get_db() as conn:
        conn.execute("DELETE FROM items WHERE id=?", (item_id,))
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Entries API  (each add/remove is a logged entry)
# ---------------------------------------------------------------------------

@app.route("/api/items/<int:item_id>/entries", methods=["POST"])
def add_entry(item_id):
    data = request.get_json()
    quantity = int(data.get("quantity", 0))
    note = (data.get("note") or "").strip() or None
    if quantity == 0:
        return jsonify({"error": "quantity cannot be zero"}), 400
    with get_db() as conn:
        item = conn.execute("SELECT id FROM items WHERE id=?", (item_id,)).fetchone()
        if item is None:
            return jsonify({"error": "Not found"}), 404
        conn.execute(
            "INSERT INTO entries (item_id, quantity, note) VALUES (?, ?, ?)",
            (item_id, quantity, note)
        )
        stock = conn.execute(
            "SELECT COALESCE(SUM(quantity), 0) FROM entries WHERE item_id=?",
            (item_id,)
        ).fetchone()[0]
    return jsonify({"item_id": item_id, "stock": stock}), 201


@app.route("/api/items/<int:item_id>/entries", methods=["GET"])
def list_entries(item_id):
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM entries WHERE item_id=? ORDER BY created_at DESC LIMIT 10",
            (item_id,)
        ).fetchall()
    return jsonify([dict(r) for r in rows])


# ---------------------------------------------------------------------------
# Full inventory snapshot
# ---------------------------------------------------------------------------

@app.route("/api/inventory", methods=["GET"])
def inventory():
    with get_db() as conn:
        cats = conn.execute(
            "SELECT id, name FROM categories ORDER BY name COLLATE NOCASE"
        ).fetchall()
        items = conn.execute("""
            SELECT i.id, i.category_id, i.name, i.qty_per_package, i.notes,
                   i.created_at, i.updated_at,
                   COALESCE(SUM(e.quantity), 0) AS stock
            FROM items i
            LEFT JOIN entries e ON e.item_id = i.id
            GROUP BY i.id
            ORDER BY i.name COLLATE NOCASE
        """).fetchall()

    items_by_cat = {}
    for item in items:
        d = dict(item)
        items_by_cat.setdefault(d["category_id"], []).append(d)

    result = []
    for cat in cats:
        c = dict(cat)
        c["items"] = items_by_cat.get(c["id"], [])
        result.append(c)

    return jsonify(result)


@app.route("/print")
def print_view():
    return send_from_directory("templates", "print.html")


if __name__ == "__main__":
    app.run(debug=True, port=5000)
