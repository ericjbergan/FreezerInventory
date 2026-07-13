import os
import datetime
import sqlite3
from flask import Flask, request, jsonify, send_from_directory

app = Flask(__name__, static_folder="static", template_folder="templates")

DB_PATH = os.path.join(os.path.dirname(__file__), "freezer.db")


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    with get_db() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS categories (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                name       TEXT NOT NULL UNIQUE COLLATE NOCASE,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS items (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                category_id     INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
                name            TEXT NOT NULL,
                qty_per_package TEXT,
                notes           TEXT,
                created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at      DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TRIGGER IF NOT EXISTS items_updated_at
            AFTER UPDATE ON items
            BEGIN
                UPDATE items SET updated_at = CURRENT_TIMESTAMP WHERE id = NEW.id;
            END;

            CREATE TABLE IF NOT EXISTS packages (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id    INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                date       TEXT NOT NULL DEFAULT (date('now')),
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS brick_categories (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                name       TEXT NOT NULL UNIQUE COLLATE NOCASE,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS bricks (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                category_id INTEGER REFERENCES brick_categories(id) ON DELETE CASCADE,
                name        TEXT NOT NULL COLLATE NOCASE,
                notes       TEXT,
                created_at  DATETIME DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS brick_units (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                brick_id   INTEGER NOT NULL REFERENCES bricks(id) ON DELETE CASCADE,
                date       TEXT NOT NULL DEFAULT (strftime('%Y-%m','now')),
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            );
        """)
    _migrate()


def _migrate():
    """
    Handle two generations of old schema:
      1. items.packages (INTEGER count)  → seed entries table
      2. entries table (cumulative +/-)  → seed packages table (one row per physical pkg)
      3. packages.date as YYYY-MM-DD     → truncate to YYYY-MM
    After all migrations the packages table is the source of truth.
    """
    today = datetime.date.today().strftime("%Y-%m")

    with get_db() as conn:
        tables   = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        pkg_cols = {r[1] for r in conn.execute("PRAGMA table_info(packages)").fetchall()}

        # ── Generation 1 → 2: old INTEGER packages column on items ──
        if "items" in tables:
            item_cols = {r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()}
            if "packages" in item_cols:
                # Migrate counts to entries, then drop column via table-rebuild
                conn.executescript("""
                    CREATE TABLE IF NOT EXISTS entries (
                        id         INTEGER PRIMARY KEY AUTOINCREMENT,
                        item_id    INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                        quantity   INTEGER NOT NULL,
                        note       TEXT,
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                    );
                """)
                old_rows = conn.execute(
                    "SELECT id, packages FROM items WHERE packages > 0"
                ).fetchall()
                for r in old_rows:
                    conn.execute(
                        "INSERT INTO entries (item_id, quantity, note) VALUES (?,?,?)",
                        (r["id"], r["packages"], "migrated from initial count"),
                    )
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
                    INSERT INTO items_new
                        SELECT id, category_id, name, qty_per_package, notes, created_at, updated_at
                        FROM items;
                    DROP TABLE items;
                    ALTER TABLE items_new RENAME TO items;
                    PRAGMA foreign_keys = ON;
                """)

        # ── Generation 2 → 3: entries table → packages table ──
        if "entries" in tables:
            # Only migrate items that have no packages rows yet
            unmigrated = conn.execute("""
                SELECT i.id, COALESCE(SUM(e.quantity), 0) AS net,
                       i.created_at
                FROM   items i
                JOIN   entries e ON e.item_id = i.id
                LEFT   JOIN packages p ON p.item_id = i.id
                GROUP  BY i.id
                HAVING COUNT(p.id) = 0 AND COALESCE(SUM(e.quantity), 0) > 0
            """).fetchall()
            for row in unmigrated:
                date_str = (row["created_at"] or today)[:7]  # YYYY-MM
                for _ in range(row["net"]):
                    conn.execute(
                        "INSERT INTO packages (item_id, date) VALUES (?, ?)",
                        (row["id"], date_str),
                    )

        # Truncate any existing YYYY-MM-DD values to YYYY-MM
        conn.execute(
            "UPDATE packages SET date = substr(date, 1, 7) WHERE length(date) = 10"
        )

    # ── Add category_id to bricks if missing ──
    with get_db() as conn:
        brick_cols = {r[1] for r in conn.execute("PRAGMA table_info(bricks)").fetchall()}
        if "bricks" in {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()} \
                and "category_id" not in brick_cols:
            conn.execute("ALTER TABLE bricks ADD COLUMN category_id INTEGER REFERENCES brick_categories(id)")
            # Assign any existing bricks to a default category
            if conn.execute("SELECT COUNT(*) FROM bricks").fetchone()[0] > 0:
                conn.execute("INSERT OR IGNORE INTO brick_categories (name) VALUES ('General')")
                cat_id = conn.execute(
                    "SELECT id FROM brick_categories WHERE name='General'"
                ).fetchone()["id"]
                conn.execute("UPDATE bricks SET category_id=? WHERE category_id IS NULL", (cat_id,))


init_db()


# ---------------------------------------------------------------------------
# Serve the SPA
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return send_from_directory("templates", "index.html")

@app.route("/print")
def print_view():
    return send_from_directory("templates", "print.html")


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
            row = conn.execute(
                "SELECT id, name FROM categories WHERE id=?", (cur.lastrowid,)
            ).fetchone()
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
            row = conn.execute(
                "SELECT id, name FROM categories WHERE id=?", (cat_id,)
            ).fetchone()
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

@app.route("/api/items", methods=["POST"])
def create_item():
    data            = request.get_json()
    name            = (data.get("name") or "").strip()
    cat_id          = data.get("category_id")
    qty_per_package = (data.get("qty_per_package") or "").strip() or None
    notes           = (data.get("notes") or "").strip() or None
    if not name or not cat_id:
        return jsonify({"error": "name and category_id are required"}), 400
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO items (category_id, name, qty_per_package, notes) VALUES (?,?,?,?)",
            (cat_id, name, qty_per_package, notes),
        )
        row = conn.execute(
            "SELECT id, category_id, name, qty_per_package, notes FROM items WHERE id=?",
            (cur.lastrowid,),
        ).fetchone()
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
            (cat_id, name, qty_per_package, notes, item_id),
        )
        row = conn.execute(
            "SELECT id, category_id, name, qty_per_package, notes FROM items WHERE id=?",
            (item_id,),
        ).fetchone()
    return jsonify(dict(row))


@app.route("/api/items/<int:item_id>", methods=["DELETE"])
def delete_item(item_id):
    with get_db() as conn:
        conn.execute("DELETE FROM items WHERE id=?", (item_id,))
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Packages API  (one row = one physical package in the freezer, with a date)
# ---------------------------------------------------------------------------

@app.route("/api/items/<int:item_id>/packages", methods=["GET"])
def list_packages(item_id):
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, item_id, date FROM packages "
            "WHERE item_id=? ORDER BY date ASC, id ASC",
            (item_id,),
        ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/items/<int:item_id>/packages", methods=["POST"])
def add_package(item_id):
    data  = request.get_json() or {}
    date  = (data.get("date") or "").strip() or datetime.date.today().strftime("%Y-%m")
    count = max(1, int(data.get("count", 1)))
    with get_db() as conn:
        if conn.execute("SELECT id FROM items WHERE id=?", (item_id,)).fetchone() is None:
            return jsonify({"error": "Item not found"}), 404
        for _ in range(count):
            conn.execute(
                "INSERT INTO packages (item_id, date) VALUES (?, ?)", (item_id, date)
            )
        pkgs  = conn.execute(
            "SELECT id, item_id, date FROM packages "
            "WHERE item_id=? ORDER BY date ASC, id ASC",
            (item_id,),
        ).fetchall()
        stock = len(pkgs)
    return jsonify({"stock": stock, "packages_list": [dict(p) for p in pkgs]}), 201


@app.route("/api/packages/<int:pkg_id>", methods=["DELETE"])
def delete_package(pkg_id):
    with get_db() as conn:
        pkg = conn.execute(
            "SELECT item_id FROM packages WHERE id=?", (pkg_id,)
        ).fetchone()
        if pkg is None:
            return jsonify({"error": "Not found"}), 404
        item_id = pkg["item_id"]
        conn.execute("DELETE FROM packages WHERE id=?", (pkg_id,))
        pkgs  = conn.execute(
            "SELECT id, item_id, date FROM packages "
            "WHERE item_id=? ORDER BY date ASC, id ASC",
            (item_id,),
        ).fetchall()
        stock = len(pkgs)
    return jsonify({"ok": True, "item_id": item_id, "stock": stock,
                    "packages_list": [dict(p) for p in pkgs]})


@app.route("/api/packages/<int:pkg_id>", methods=["PUT"])
def update_package(pkg_id):
    """Update the date on a specific package."""
    data = request.get_json() or {}
    date = (data.get("date") or "").strip()
    if not date:
        return jsonify({"error": "date is required"}), 400
    with get_db() as conn:
        pkg = conn.execute("SELECT * FROM packages WHERE id=?", (pkg_id,)).fetchone()
        if pkg is None:
            return jsonify({"error": "Not found"}), 404
        conn.execute("UPDATE packages SET date=? WHERE id=?", (date, pkg_id))
        row = conn.execute(
            "SELECT id, item_id, date FROM packages WHERE id=?", (pkg_id,)
        ).fetchone()
    return jsonify(dict(row))


# ---------------------------------------------------------------------------
# Full inventory snapshot
# ---------------------------------------------------------------------------

@app.route("/api/inventory", methods=["GET"])
def inventory():
    with get_db() as conn:
        cats  = conn.execute(
            "SELECT id, name FROM categories ORDER BY name COLLATE NOCASE"
        ).fetchall()
        items = conn.execute(
            "SELECT id, category_id, name, qty_per_package, notes "
            "FROM items ORDER BY name COLLATE NOCASE"
        ).fetchall()
        pkgs  = conn.execute(
            "SELECT id, item_id, date FROM packages ORDER BY date ASC, id ASC"
        ).fetchall()

    pkgs_by_item = {}
    for p in pkgs:
        d = dict(p)
        pkgs_by_item.setdefault(d["item_id"], []).append(d)

    items_by_cat = {}
    for item in items:
        d                  = dict(item)
        d["packages_list"] = pkgs_by_item.get(d["id"], [])
        d["stock"]         = len(d["packages_list"])
        items_by_cat.setdefault(d["category_id"], []).append(d)

    result = []
    for cat in cats:
        c         = dict(cat)
        c["items"] = items_by_cat.get(c["id"], [])
        result.append(c)
    return jsonify(result)


# ---------------------------------------------------------------------------
# Soup Bricks pages
# ---------------------------------------------------------------------------

@app.route("/bricks")
def bricks_page():
    return send_from_directory("templates", "bricks.html")

@app.route("/bricks/print")
def bricks_print():
    return send_from_directory("templates", "bricks_print.html")


# ---------------------------------------------------------------------------
# Bricks API
# ---------------------------------------------------------------------------

def _brick_row(conn, brick_id):
    row   = conn.execute("SELECT id, category_id, name, notes FROM bricks WHERE id=?", (brick_id,)).fetchone()
    if row is None:
        return None
    d     = dict(row)
    units = conn.execute(
        "SELECT id, brick_id, date FROM brick_units WHERE brick_id=? ORDER BY date ASC, id ASC",
        (brick_id,)
    ).fetchall()
    d["units"] = [dict(u) for u in units]
    d["stock"]  = len(d["units"])
    return d


@app.route("/api/brick-inventory", methods=["GET"])
def brick_inventory():
    with get_db() as conn:
        cats  = conn.execute(
            "SELECT id, name FROM brick_categories ORDER BY name COLLATE NOCASE"
        ).fetchall()
        bricks = conn.execute(
            "SELECT id, category_id, name, notes FROM bricks ORDER BY name COLLATE NOCASE"
        ).fetchall()
        units  = conn.execute(
            "SELECT id, brick_id, date FROM brick_units ORDER BY date ASC, id ASC"
        ).fetchall()

    units_by_brick = {}
    for u in units:
        d = dict(u)
        units_by_brick.setdefault(d["brick_id"], []).append(d)

    bricks_by_cat = {}
    for b in bricks:
        d          = dict(b)
        d["units"] = units_by_brick.get(d["id"], [])
        d["stock"] = len(d["units"])
        bricks_by_cat.setdefault(d["category_id"], []).append(d)

    result = []
    for cat in cats:
        c          = dict(cat)
        c["bricks"] = bricks_by_cat.get(c["id"], [])
        result.append(c)
    return jsonify(result)


# Brick categories
@app.route("/api/brick-categories", methods=["POST"])
def create_brick_category():
    data = request.get_json()
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name is required"}), 400
    try:
        with get_db() as conn:
            cur = conn.execute("INSERT INTO brick_categories (name) VALUES (?)", (name,))
            row = conn.execute("SELECT id, name FROM brick_categories WHERE id=?", (cur.lastrowid,)).fetchone()
        return jsonify(dict(row)), 201
    except sqlite3.IntegrityError:
        return jsonify({"error": "Category already exists"}), 409


@app.route("/api/brick-categories/<int:cat_id>", methods=["PUT"])
def update_brick_category(cat_id):
    data = request.get_json()
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name is required"}), 400
    try:
        with get_db() as conn:
            conn.execute("UPDATE brick_categories SET name=? WHERE id=?", (name, cat_id))
            row = conn.execute("SELECT id, name FROM brick_categories WHERE id=?", (cat_id,)).fetchone()
        return jsonify(dict(row))
    except sqlite3.IntegrityError:
        return jsonify({"error": "Name already exists"}), 409


@app.route("/api/brick-categories/<int:cat_id>", methods=["DELETE"])
def delete_brick_category(cat_id):
    with get_db() as conn:
        conn.execute("DELETE FROM brick_categories WHERE id=?", (cat_id,))
    return jsonify({"ok": True})


# Bricks
@app.route("/api/bricks", methods=["POST"])
def create_brick():
    data     = request.get_json()
    name     = (data.get("name") or "").strip()
    cat_id   = data.get("category_id")
    notes    = (data.get("notes") or "").strip() or None
    if not name or not cat_id:
        return jsonify({"error": "name and category_id are required"}), 400
    with get_db() as conn:
        cur    = conn.execute(
            "INSERT INTO bricks (category_id, name, notes) VALUES (?,?,?)", (cat_id, name, notes)
        )
        result = _brick_row(conn, cur.lastrowid)
    return jsonify(result), 201


@app.route("/api/bricks/<int:brick_id>", methods=["PUT"])
def update_brick(brick_id):
    data   = request.get_json()
    name   = (data.get("name") or "").strip()
    cat_id = data.get("category_id")
    notes  = (data.get("notes") or "").strip() or None
    if not name:
        return jsonify({"error": "name is required"}), 400
    with get_db() as conn:
        existing = conn.execute("SELECT * FROM bricks WHERE id=?", (brick_id,)).fetchone()
        if existing is None:
            return jsonify({"error": "Not found"}), 404
        conn.execute(
            "UPDATE bricks SET name=?, category_id=?, notes=? WHERE id=?",
            (name, cat_id or existing["category_id"], notes, brick_id)
        )
        result = _brick_row(conn, brick_id)
    return jsonify(result)


@app.route("/api/bricks/<int:brick_id>", methods=["DELETE"])
def delete_brick(brick_id):
    with get_db() as conn:
        conn.execute("DELETE FROM bricks WHERE id=?", (brick_id,))
    return jsonify({"ok": True})


@app.route("/api/bricks/<int:brick_id>/units", methods=["POST"])
def add_brick_unit(brick_id):
    data  = request.get_json() or {}
    date  = (data.get("date") or "").strip() or datetime.date.today().strftime("%Y-%m")
    count = max(1, int(data.get("count", 1)))
    with get_db() as conn:
        if conn.execute("SELECT id FROM bricks WHERE id=?", (brick_id,)).fetchone() is None:
            return jsonify({"error": "Not found"}), 404
        for _ in range(count):
            conn.execute("INSERT INTO brick_units (brick_id, date) VALUES (?,?)", (brick_id, date))
        result = _brick_row(conn, brick_id)
    return jsonify(result), 201


@app.route("/api/brick-units/<int:unit_id>", methods=["DELETE"])
def delete_brick_unit(unit_id):
    with get_db() as conn:
        u = conn.execute("SELECT brick_id FROM brick_units WHERE id=?", (unit_id,)).fetchone()
        if u is None:
            return jsonify({"error": "Not found"}), 404
        conn.execute("DELETE FROM brick_units WHERE id=?", (unit_id,))
        result = _brick_row(conn, u["brick_id"])
    return jsonify(result)


@app.route("/api/brick-units/<int:unit_id>", methods=["PUT"])
def update_brick_unit(unit_id):
    data = request.get_json() or {}
    date = (data.get("date") or "").strip()
    if not date:
        return jsonify({"error": "date is required"}), 400
    with get_db() as conn:
        u = conn.execute("SELECT brick_id FROM brick_units WHERE id=?", (unit_id,)).fetchone()
        if u is None:
            return jsonify({"error": "Not found"}), 404
        conn.execute("UPDATE brick_units SET date=? WHERE id=?", (date, unit_id))
        result = _brick_row(conn, u["brick_id"])
    return jsonify(result)


if __name__ == "__main__":
    app.run(debug=True, port=5000)
